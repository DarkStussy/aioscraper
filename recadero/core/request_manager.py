import asyncio
import codecs
import inspect
import sys
import weakref
from collections import OrderedDict
from contextlib import AsyncExitStack, suppress
from contextvars import ContextVar, copy_context
from dataclasses import replace
from enum import Enum, auto
from functools import partial
from logging import DEBUG, getLogger
from math import isfinite
from operator import index
from time import monotonic
from typing import Any, Callable, Coroutine, ParamSpec, TypeVar

from recadero._helpers.asyncio import execute_coroutines
from recadero._helpers.deps import reject_reserved_cb_kwargs
from recadero._helpers.func import get_func_kwargs
from recadero._helpers.http import parse_retry_after, parse_url, retry_after_seconds
from recadero.config import Config, SchedulerConfig
from recadero.exceptions import ClientClosed, HTTPException, InvalidRequestData, InvalidURL, RecaderoError
from recadero.holders import HandlerHolder, MiddlewareHolder
from recadero.limits import DEFAULT_MAX_LIVE_KEYS, LimitError, RetryAfterTooLong, Rule, contains_limit_error
from recadero.types import (
    Call,
    GroupBy,
    GroupPolicy,
    RequestHandler,
    RequestMiddleware,
    Response,
    Schedule,
    ShouldRetry,
)
from recadero.types.session import Attempt, Request, ScheduleRequest

from .calls import CallScheduler, ScheduledCall, build_call, copy_request
from .delivery import Delivery, Received
from .errors import ErrorCollector
from .limits import Gate, Lease, resolve
from .rate_limiter import RateLimitManager, RequestOutcome
from .request_queue import PendingQueue, RequestQueue
from .retry import RetryPolicy
from .session import SessionMaker
from .stats import RunStats
from .ticket import Ticket, Tickets

P = ParamSpec("P")
T = TypeVar("T")

_WorkerRef = weakref.ReferenceType[asyncio.Task[Any]]

logger = getLogger(__name__)


class _Skipped(Enum):
    RETRIED = auto()
    DELIVERED = auto()
    HELD = auto()  # Still owes a send after a pause or a change of group.
    HANDLED = auto()  # A middleware finished the request without a response.


class _EndpointChanged(RecaderoError):
    """A rebuilt call violated its admission contract. Retry hooks cannot override it."""


class _HeldBack(BaseException):
    "Unwinds an attempt that has to wait again, its group paused or left. No failure, so not an Exception."


class _TransportGuard:
    """Track one dispatch across pool waits, trace callbacks and response hooks."""

    def __init__(self, owner: "RequestManager", attempt: Attempt, lease: Lease):
        self.owner = owner
        self.attempt = attempt
        self.lease = lease
        self.observed = False
        self.prevented = False
        self.rejection: LimitError | None = None

    def before_write(self, *, body_started=False):
        if self.lease.sent_at:
            return
        self.prevented = True
        if self.owner._stopped or self.attempt.cancelled:
            raise asyncio.CancelledError
        try:
            paused = self.lease.gate.check_pause(self.lease.contract, monotonic())
        except RetryAfterTooLong as exc:
            self.rejection = exc
            raise
        if paused:
            if body_started:
                # The writer has already consumed data from a possibly one-shot body.
                self.rejection = LimitError("server paused while reading the request body")
                raise self.rejection
            self.attempt.held = True
            raise _HeldBack
        self.prevented = False

    def feedback(self, status, headers):
        # Record early, before user response hooks or raise_for_status can fail.
        # Raising inside a trace here would leave a response without an owner.
        if not self.observed and status in (429, 503):
            self.observed = True
            try:
                self.lease.outcome(status, retry_after_seconds(status, headers))
            except RetryAfterTooLong as error:
                self.rejection = error

    def response(self, response):
        if self.rejection is not None:
            raise self.rejection
        if not self.observed:
            self.observed = True
            self.lease.outcome(response.status, retry_after_seconds(response.status, response.headers))

    def failed(self, exc):
        if self.rejection is not None and exc is not self.rejection:
            raise self.rejection from exc
        if self.observed or self.prevented:
            return
        # A custom httpx transport can skip trace extensions. aiohttp status
        # exceptions expose the same headers directly on the exception.
        source = getattr(exc, "response", exc)
        code = getattr(source, "status_code", getattr(source, "status", None))
        if code in (429, 503):
            self.feedback(code, getattr(source, "headers", None) or {})
            if self.rejection is not None:
                raise self.rejection from exc

    def finish(self):
        if not self.observed and not self.prevented:
            self.lease.outcome(None, None)


def _check_reservation(attempt: Attempt):
    if attempt.limit_error is not None:
        raise attempt.limit_error
    lease = attempt.lease
    if lease is not None and lease.gate.check_pause(lease.contract, monotonic()):
        attempt.held = True
        raise _HeldBack


def _get_failure(exc: BaseException) -> BaseException | None:
    "What a middleware chain failed with apart from the pause signal, or ``None`` if that was all."
    if isinstance(exc, _HeldBack):
        return None

    # a TaskGroup in a middleware wraps the signal, possibly next to a failure of its own
    if isinstance(exc, BaseExceptionGroup):
        signal, failure = exc.split(_HeldBack)
        if signal is not None:
            return failure

    return exc


async def _raise_for_status(request: Request, response: Response, max_error_body_size: int, *, blocked_redirect: bool):
    "Raise :class:`HTTPException` when the response carries a non-ok status."
    if response.ok and not (blocked_redirect and response.status in (301, 302, 303, 307, 308)):
        return

    message = ""
    if max_error_body_size > 0:
        # the body only feeds the exception message, so it is read bounded — and by this budget
        # rather than max_response_body_size, which bounds what a callback may receive
        body = await response._read_limited(max_error_body_size + 1)
        message = body[:max_error_body_size].decode(response.get_encoding(), errors="replace")
        if len(body) > max_error_body_size:
            message += " [truncated]"

    raise HTTPException(
        url=str(parse_url(request.url, request.params)),
        method=response.method,
        headers=response.headers,
        status_code=response.status,
        message=message,
    )


class _HandlerSlots:
    """Run buffered handlers outside the network slots, in the original dispatch context."""

    def __init__(self, config: SchedulerConfig):
        self.dispatch_context = copy_context()
        self.semaphore = asyncio.Semaphore(config.concurrent_handlers)
        self.tasks: set[asyncio.Task[Received | None]] = set()


class _AdmissionSlots:
    "Counts requests accepted but not yet handed to the scheduler. A limit of 0 disables counting."

    def __init__(self, limit: int):
        self._limit = limit
        self._count = 0
        self._waiters: OrderedDict[asyncio.Future[bool], None] = OrderedDict()
        self._entrypoint_closed = False
        self._closed = False

    @property
    def count(self) -> int:
        return self._count

    def accepts(self, *, wait: bool) -> bool:
        "Whether requests are still admitted from this sender. Only the entrypoint one waits."
        return not (self._closed or (wait and self._entrypoint_closed))

    async def acquire(self, *, wait: bool) -> bool:
        "Take a slot, reporting whether one was taken: none is without a limit, or once refused."
        if not self._limit or not self.accepts(wait=wait):
            return False

        if not wait or self._count < self._limit:
            self._count += 1
            return True

        ready = asyncio.get_running_loop().create_future()
        self._waiters[ready] = None
        try:
            granted = await ready
        except asyncio.CancelledError:
            self._waiters.pop(ready, None)
            # Cancellation can land after release handed us the slot but before we resumed.
            if not ready.cancelled() and ready.result():
                self._give_back()
            raise

        if granted and not self.accepts(wait=True):
            self._give_back()
            return False
        return granted

    def _give_back(self):
        # A retry or follow-up can have taken us above the limit. Once there is
        # room, transfer the reservation directly so a new caller cannot take it.
        while self._waiters and self._count <= self._limit:
            ready, _ = self._waiters.popitem(last=False)
            if not ready.cancelled():
                ready.set_result(True)
                return
        self._count -= 1

    def release(self, attempt: Attempt):
        if attempt.holds_slot:
            attempt.holds_slot = False
            self._give_back()

    def reclaim(self, attempt: Attempt):
        "Count an attempt the scheduler gave back. Never waits: it was admitted once already."
        if self._limit and not attempt.holds_slot:
            attempt.holds_slot = True
            self._count += 1

    def close_entrypoint(self):
        "Admit nothing more from the entrypoint, and let go of everyone waiting for a slot."
        self._entrypoint_closed = True
        for ready in self._waiters:
            if not ready.cancelled():
                ready.set_result(False)
        self._waiters.clear()

    def close(self):
        "Admit nothing more from anyone."
        self._closed = True
        self.close_entrypoint()


def _log_url(request: Request) -> str:
    "The URL as it will be sent, or the raw one when it does not parse: logging must not fail."
    try:
        return str(parse_url(request.url, request.params))
    except Exception:
        # params of an unsupported type or value fail with whatever converting them raises
        return request.url


def _validate(request: Request):
    """Reject a request no backend could send or no callback could take, whoever built it."""
    reject_reserved_cb_kwargs(request.cb_kwargs)

    try:
        # yarl decodes the host only when asked, and grouping by hostname would be the first to ask
        _ = parse_url(request.url, request.params).host
    except ValueError as exc:
        # otherwise it surfaces from yarl deeper in, where no errback and no counter reach it
        raise InvalidURL(request.url, request.method, str(exc)) from exc

    if request.retryable is not None and not isinstance(request.retryable, bool):
        raise InvalidRequestData("Request retryable must be a boolean or None")

    if request.json_data is not None and request.data is not None:
        raise InvalidRequestData("Cannot send both data and json_data")

    if request.json_data is not None and request.files is not None:
        raise InvalidRequestData("Cannot send both files and json_data")

    # backends disagree on what a non-positive timeout means; None is how a request asks for the session's
    if request.timeout is not None and not (isfinite(request.timeout) and request.timeout > 0):
        raise InvalidRequestData(f"Request timeout must be a positive number of seconds, got {request.timeout!r}")

    # a non-finite delay never comes due and keeps the run alive
    if request.delay is not None and not (isfinite(request.delay) and request.delay >= 0):
        raise InvalidRequestData(f"Request delay must be a non-negative number of seconds, got {request.delay!r}")

    # a codec that does not exist is a broken request, not a backend limitation
    for field in ("auth", "proxy_auth"):
        credentials = getattr(request, field)
        if credentials is None or (encoding := credentials.get("encoding")) is None:
            continue

        try:
            codecs.lookup(encoding)
        except LookupError:
            raise InvalidRequestData(f"Unknown {field} encoding: {encoding}") from None


def _is_valid(request: Request) -> bool:
    try:
        _validate(request)
    except Exception:
        # a value of a wrong type fails the checks with whatever it raises
        return False

    return True


class RequestManager:
    """Schedules HTTP attempts for ``fetch``, ``schedule`` and ``schedule_request``.

    Accepted requests wait in a priority queue, or on a heap when they were given a delay. A
    listener task moves them through the rate limiter to the scheduler, which runs the middleware
    chain and the dispatch inside it. A retry goes through admission again. The final result or
    error goes to the awaiting caller or to the scheduled handler.

    Args:
        config (Config): Scheduler, rate limits, retries, buffering and shutdown polling.
        sessionmaker (SessionMaker): Builds the HTTP session requests are sent through.
        dependencies (dict[str, Any]): Injected into middleware factories, callbacks and errbacks
            by parameter name.
        middleware_holder (MiddlewareHolder): The registered request middleware factories.
        error_collector (ErrorCollector | None): Records errors that are logged and dropped.
        stats (RunStats | None): Counts attempts for the run's outcome.
        group_by (GroupBy | None): Maps a request to its rate limit group, interval and ceiling.
        should_retry (ShouldRetry | None): Decides a failure the retry config cannot express.
        handler_holder (HandlerHolder | None): The registered handlers of endpoints.
    """

    _DISPATCH_BATCH = 16

    def __init__(
        self,
        config: Config,
        *,
        sessionmaker: SessionMaker,
        dependencies: dict[str, Any],
        middleware_holder: MiddlewareHolder,
        error_collector: ErrorCollector | None = None,
        stats: RunStats | None = None,
        rule: Rule | None = None,
        max_live_keys: int = DEFAULT_MAX_LIVE_KEYS,
        group_by: GroupBy | None = None,
        should_retry: ShouldRetry | None = None,
        handler_holder: HandlerHolder | None = None,
    ):
        self._error_collector = ErrorCollector() if error_collector is None else error_collector
        self._stats = RunStats() if stats is None else stats
        scheduler_config = config.scheduler
        self._max_error_body_size = config.session.max_error_body_size
        self._buffer_body = config.session.buffer_body
        logger.info(
            "Creating scheduler: concurrent_requests=%s, pending_requests=%s, close_timeout=%s",
            scheduler_config.concurrent_requests,
            scheduler_config.pending_requests,
            scheduler_config.close_timeout,
        )
        self._concurrent_requests = scheduler_config.concurrent_requests
        self._per_group = config.session.rate_limit.per_group
        self._close_timeout = scheduler_config.close_timeout
        self._running: set[asyncio.Task[Received | None]] = set()
        self._refusals: set[asyncio.Task[Received | None]] = set()
        self._cancelling: set[asyncio.Task[Any]] = set()
        self._worker: ContextVar[_WorkerRef | None] = ContextVar("request_worker", default=None)
        self._handlers = _HandlerSlots(scheduler_config) if scheduler_config.concurrent_handlers else None
        self._interruption: BaseException | None = None
        self._pending = PendingQueue(scheduler_config.pending_requests)
        self._queue = RequestQueue(scheduler_config, config.execution.shutdown_check_interval)
        self._gate = Gate(self._queue, max_live_keys, config.session.retry.max_retry_after)
        self._queue.on_capacity = self._gate.resume
        self._rule = rule
        self._legacy = self._per_group or group_by is not None or config.session.rate_limit.default_interval
        self._admission_slots = _AdmissionSlots(scheduler_config.ready_queue_max_size)
        self._tickets = Tickets(self._admission_slots.release)
        # Handlers hold slots that producers can be waiting for. They must never wait for admission.
        self._request_sender = partial(self._enqueue, wait_for_slot=True)
        self._job_sender = partial(self._enqueue, wait_for_slot=False)
        handlers = HandlerHolder() if handler_holder is None else handler_holder
        self._call_sender = CallScheduler(handlers, partial(self._enqueue_call, wait_for_slot=True))
        job_call_sender = CallScheduler(handlers, partial(self._enqueue_call, wait_for_slot=False))
        job_dependencies: dict[str, Any] = {
            "schedule_request": self._job_sender,
            "schedule": job_call_sender,
            **dependencies,
        }
        self._delivery = Delivery(
            {"fetch": self.fetch, **job_dependencies} if self._handlers is not None else job_dependencies,
            self._error_collector,
        )
        self._rate_limiter_manager = RateLimitManager(
            config.session.rate_limit,
            retry_config=config.session.retry,
            schedule=self._schedule,
            drop=self._admission_slots.release,
            # Paced attempts can wait for dispatch in HTTP and pending slots.
            # Allow one more producer to wait for the next vacancy.
            handoff_limit=scheduler_config.concurrent_requests + scheduler_config.pending_requests + 1,
            error_collector=self._error_collector,
            group_by=group_by,
        )
        self._retry_policy = RetryPolicy(config.session.retry, should_retry=should_retry)
        self._middlewares: list[RequestMiddleware] = self._instantiate_middlewares(middleware_holder, job_dependencies)
        self._initialized = False
        self._stopped = False
        self._task: asyncio.Task[None] | None = None
        # last: a failure after it would leave it unclosed
        self._session = sessionmaker()

    async def _admit(
        self,
        request: Request,
        *,
        delay: float | None,
        wait_for_slot: bool,
        retries: int = 0,
        priority: int | None = None,
        call: ScheduledCall | None = None,
        ticket: Ticket[Any] | None = None,
        contract=None,
        reroute: GroupPolicy | None = None,
    ) -> bool:
        "Queue one attempt of a request, on the delayed heap when it must wait first. A stopped run drops it."
        # heapq can retain an entry even when comparing its priority fails. Freeze
        # an ordinary integer before reserving space, including for delayed retries.
        if priority is None:
            if isinstance(request.priority, bool) or not isinstance(request.priority, int):
                raise InvalidRequestData(f"Request priority must be an integer, got {request.priority!r}")
            priority = index(request.priority)

        if contract is None and (self._rule is not None or type(request.limit) is not tuple or request.limit):
            contract = resolve(self._rule, request)
            if self._legacy:
                raise LimitError("do not mix legacy settings with limit or rule")
            self._gate.register(contract)
        if contract and ticket is not None and not delay:
            # Even a full admission queue cannot postpone a known refusal.
            self._gate.check_pause(contract, monotonic())
        # Taken before the slot is acquired: waiting for admission must not extend the delay.
        retry_blocked = not self._retry_policy.is_retryable(request)
        slots = self._admission_slots
        deadline = monotonic() + float(delay) if delay else None
        holds_slot = await slots.acquire(wait=wait_for_slot)

        if not slots.accepts(wait=wait_for_slot):
            logger.debug("Dropping request, the run is stopping: %s %s", request.method, request.url)
            # a producer looping over this call must still let the loop run
            await asyncio.sleep(0)
            return False

        attempt = Attempt(
            priority=priority,
            request=request,
            contract=contract,
            holds_slot=holds_slot,
            retries=retries,
            retry_blocked=retry_blocked,
            call=call,
            ticket=ticket,
            reroute=reroute,
        )
        self._queue.put(attempt, deadline=deadline)
        return True

    async def _enqueue(self, request: Request, *, wait_for_slot: bool) -> Request:
        _validate(request)
        await self._admit(request, delay=request.delay, wait_for_slot=wait_for_slot)
        return request

    async def _enqueue_call(self, request: Request, call: ScheduledCall, *, wait_for_slot: bool):
        _validate(request)
        await self._admit(request, delay=request.delay, wait_for_slot=wait_for_slot, call=call)

    @property
    def sender(self) -> ScheduleRequest:
        return self._request_sender

    @property
    def call_sender(self) -> Schedule:
        "The ``schedule`` of the entrypoints, waiting for a free slot like :attr:`sender`."
        return self._call_sender

    def fetch(self, endpoint: Callable[P, Call[T]], /, *args: P.args, **kwargs: P.kwargs) -> Coroutine[Any, Any, T]:
        # create_task(..., context=...) can replace the context before the first
        # coroutine step. Capture only the owner now and build the request on await.
        return self._fetch(self._worker.get(), partial(build_call, endpoint, args, kwargs))

    if sys.version_info >= (3, 12):
        inspect.markcoroutinefunction(fetch)

    async def _fetch(self, origin: _WorkerRef | None, build: Callable[[], Call[T]]) -> T:
        ticket = await self._submit(build, origin)
        return await ticket.result()

    async def submit(self, endpoint: Callable[P, Call[T]], /, *args: P.args, **kwargs: P.kwargs) -> Ticket[T]:
        "Admit a call whose result goes directly to its caller."
        return await self._submit(partial(build_call, endpoint, args, kwargs), None)

    def _in_handler(self, ref: _WorkerRef | None) -> bool:
        worker = ref() if ref is not None else None
        if worker is None or worker.done():
            return False
        if self._handlers is None or worker not in self._handlers.tasks:
            raise RecaderoError("Cannot await another call while holding a request slot")
        return True

    async def _submit(self, build: Callable[[], Call[T]], origin: _WorkerRef | None) -> Ticket[T]:
        current = self._worker.get()
        wait = not self._in_handler(current)
        if origin is not None and origin is not current and self._in_handler(origin):
            wait = False
        # Live handlers must bypass admission: they can be keeping the queue full.
        listener = self._require_listening()
        if listener.done() or not self._admission_slots.accepts(wait=wait):
            raise ClientClosed("Request manager is closed")
        if listener.get_loop() is not asyncio.get_running_loop():
            raise RecaderoError("Request manager belongs to another event loop")

        ticket = Ticket(build, self._tickets)
        request = ticket.build().request
        _validate(request)
        ticket.method = request.method
        if not await self._admit(
            request,
            delay=request.delay,
            wait_for_slot=wait,
            ticket=ticket,
        ):
            raise ClientClosed("Request manager is closed")

        self._tickets.live.add(ticket)
        return ticket

    async def _run_attempt(self, attempt: Attempt) -> Received | None:
        "Check again at task start: a stop or a pause can land after admission."
        if self._stopped or attempt.cancelled:
            attempt.release_permit()
            return None

        # the pause can start while the attempt waits for a scheduler slot
        if self._rate_limiter_manager.blocked(attempt):
            self._take_back(attempt)
            return None

        # Eager execution can reach user code before create_task returns.
        if (task := asyncio.current_task()) is not None:
            self._worker.set(weakref.ref(task))
            if attempt.ticket is not None:
                attempt.ticket.running(partial(self._cancel_once, task))

        return await self._send_request(attempt)

    async def _schedule(self, attempt: Attempt) -> bool:
        "Keep the admission slot until this attempt has a place in the bounded FIFO."
        ticket = attempt.ticket
        if not self._queue.reserve(attempt):
            # A full handler window must never hold a group permit. Keep
            # later scheduled peers behind this head until it can return.
            attempt.release_permit()
            attempt.reroute = attempt.policy
            self._queue.put(attempt)
            self._rate_limiter_manager.defer(attempt)
            return False

        try:
            if ticket is not None and self._pending.full():
                if not await ticket.wait_for(self._pending.put(attempt)):
                    attempt.release_permit()
                    return False
            else:
                await self._pending.put(attempt)
        except BaseException:
            attempt.release_permit()
            if ticket is None:
                # The FIFO never took ownership of the handler reservation.
                self._queue.release()
            raise
        else:
            if attempt.cancelled:
                # A put can win the race with cancellation of its timeout.
                attempt.release_permit()
                self._pending.discard(attempt)
            elif ticket is not None:
                ticket.queued(attempt, self._pending.discard)
        finally:
            self._admission_slots.release(attempt)

        # A paced producer starts its interval only when the transport actually starts.
        # The producer waits here, leaving the network slots available to other groups.
        dispatched: asyncio.Future[bool] | None = None
        if not self._stopped and not attempt.cancelled and self._rate_limiter_manager.paced(attempt):
            dispatched = asyncio.get_running_loop().create_future()
            attempt.dispatch_ready = dispatched
        self._start_next()
        if dispatched is not None:
            return await dispatched
        return not attempt.cancelled

    def _refuse(self, attempt: Attempt, error: LimitError):
        """Resolve a known rejection without competing for an HTTP connection."""
        self._admission_slots.release(attempt)
        self._stats.request_failed()
        if attempt.ticket is not None:
            attempt.ticket.fail(error)
            return
        # The listener selected this scheduled head while handler capacity
        # was available. No await can have consumed that capacity in between.
        if not self._queue.reserve(attempt):
            raise RuntimeError("handler capacity changed during admission")
        coro = self._deliver_refusal(attempt, error)
        try:
            task = asyncio.create_task(coro)
        except BaseException:
            coro.close()
            self._queue.release()
            raise
        self._refusals.add(task)
        if self._handlers is not None:
            self._handlers.tasks.add(task)
        task.add_done_callback(partial(self._attempt_done, attempt))

    async def _deliver_refusal(self, attempt: Attempt, error: LimitError) -> None:
        await asyncio.sleep(0)  # register the task even under an eager task factory
        if task := asyncio.current_task():
            self._worker.set(weakref.ref(task))
        if self._handlers is not None:
            async with self._handlers.semaphore:
                await self._delivery.failure(attempt.request, error, attempt.call)
        else:
            await self._delivery.failure(attempt.request, error, attempt.call)

    def _start_next(self):
        if self._stopped or len(self._running) >= self._concurrent_requests:
            return

        while not self._pending.empty():
            attempt = self._pending.get_nowait()
            if attempt.cancelled:
                attempt.release_permit()
                continue

            ticket = attempt.ticket
            context = ticket.context.copy() if ticket is not None else None
            coro = self._run_attempt(attempt)
            try:
                task = asyncio.create_task(coro, context=context)
            except BaseException as exc:
                # The producer may already be gone. Settle this FIFO entry here
                # and keep the slot available for the next one.
                coro.close()
                attempt.release_permit()
                if ticket is not None:
                    ticket.fail(exc)
                else:
                    self._queue.release()
                    logger.exception("Could not start request task")
                    self._error_collector.record("request", exc)
                if isinstance(exc, (KeyboardInterrupt, SystemExit, GeneratorExit)):
                    raise
            else:
                break
        else:
            return

        # An eager task may already have handed off to the next attempt.
        if ticket is not None and not task.done() and not attempt.cancelled:
            ticket.running(partial(self._cancel_once, task))
        self._running.add(task)
        task.add_done_callback(partial(self._attempt_done, attempt))

    def _cancel_once(self, task: asyncio.Task[Any]):
        # A handled TaskGroup failure can leave Task.cancelling() positive.
        # Only our own cancellation means we should leave cleanup alone.
        if task not in self._cancelling and task.cancel():
            self._cancelling.add(task)

    def _attempt_done(self, attempt: Attempt, task: asyncio.Task[Received | None]):
        ticket = attempt.ticket
        if self._handlers is not None and ticket is None:
            self._handlers.tasks.discard(task)
            self._queue.release()
        self._running.discard(task)
        self._refusals.discard(task)
        self._cancelling.discard(task)
        if task.cancelled():
            # A task canceled before its first step never reaches _send_request's finally.
            attempt.release_permit()
            if ticket is not None:
                ticket.cancel()
        elif (exc := task.exception()) is not None:
            if ticket is not None:
                if not ticket.done:
                    self._stats.request_failed()
                    ticket.fail(exc)
            elif isinstance(exc, Exception):
                logger.error("Request task failed", exc_info=None if contains_limit_error(exc) else exc)
                self._error_collector.record("request", exc)
            elif self._interruption is None:
                # A done callback cannot propagate an interruption to the caller. Raise it at close.
                self._interruption = exc
        elif ticket is not None and (received := task.result()) is not None and not ticket.done:
            self._stats.request_succeeded()
            ticket.finish(received.value)

        self._start_next()

    async def _close_attempts(self):
        "All producers have stopped. Drop pending attempts without ever creating their tasks."
        while not self._pending.empty():
            attempt = self._pending.get_nowait()
            if attempt.ticket is None:
                self._queue.release()
            attempt.release_permit()

        self._queue.clear(self._admission_slots.release)
        tasks = self._running | self._refusals
        if self._handlers is not None:
            tasks.update(self._handlers.tasks)
        for task in tasks:
            self._cancel_once(task)

        try:
            async with asyncio.timeout(self._close_timeout):
                await asyncio.gather(*tasks, return_exceptions=True)
        except TimeoutError:
            logger.warning("Request cleanup exceeded close_timeout (%s seconds)", self._close_timeout)

        if self._interruption is not None:
            interruption, self._interruption = self._interruption, None
            raise interruption

    def _take_back(self, attempt: Attempt):
        """Queue again an attempt that sent nothing. The job ends, and its slot goes to another.

        One whose group is paused returns to that group, one that left its group is routed again.
        """
        if attempt.contract:
            attempt.release_permit()
            self._queue.put(attempt)
        elif attempt.reroute is not None:
            logger.debug("Request left rate limit group %r: %s", attempt.group_key, attempt.request.url)
            # queued first, as in a group: in neither place, it would let the run finish without it
            self._queue.put(attempt)
            attempt.release_permit()
        else:
            logger.debug("Rate limit group %r is paused, holding %s", attempt.group_key, attempt.request.url)
            self._rate_limiter_manager.take_back(attempt)

        self._admission_slots.reclaim(attempt)

    def _check_attempt_request(self, attempt: Attempt, request: Request, source: str):
        """Check each rebuild and middleware dispatch before it can change group or send."""
        check_limits = attempt.contract is not None or type(request.limit) is not tuple or request.limit
        if check_limits and resolve(self._rule, request) != attempt.contract:
            raise LimitError("limits changed after admission")
        ticket = attempt.ticket
        if ticket is not None and ticket.method != request.method:
            attempt.retry_blocked = True
            raise _EndpointChanged(f"{source} changed HTTP method after admission")

        # A veto applies even if validation fails or a reroute forces another rebuild.
        if not self._retry_policy.is_retryable(request):
            attempt.retry_blocked = True
        if attempt.retries and attempt.retry_blocked:
            raise _EndpointChanged("The request no longer allows automatic replay")
        # A retry hook may accept validation errors. Establish the routing veto
        # first, even when the new request also has an invalid timeout or body.
        if ticket is not None:
            reroute = self._rate_limiter_manager.find_reroute(attempt, request)
            if reroute is not None:
                attempt.retry_blocked = True
                if isinstance(reroute, RecaderoError):
                    raise reroute
                raise _EndpointChanged(f"{source} changed rate limit group after admission")
        _validate(request)

    def _build_call(self, attempt: Attempt) -> Call[Any] | None:
        """Give an attempt of a call its own request. One scheduled as a request keeps what it has.

        Raises:
            _HeldBack: The new request belongs to another rate limit group, so it waits for its turn there.
                Or ``group_by`` failed on it, which is raised when the attempt is routed again.
            RecaderoError: The endpoint built a request that cannot be sent.
        """
        builder = attempt.ticket or attempt.call
        if builder is None:
            return None

        # held back by a pause after the middlewares ran: what they changed belongs to that run
        if attempt.built is not None:
            attempt.request, attempt.built = attempt.built, None

        # good for one build: what is sent goes through the middlewares, which can change it in place
        rerouted, attempt.rerouted = attempt.rerouted, None
        call = builder.build()
        self._check_attempt_request(attempt, call.request, "Endpoint")
        attempt.request = call.request
        if (
            attempt.ticket is None
            and (reroute := self._rate_limiter_manager.find_reroute(attempt, call.request)) is not None
        ):
            if rerouted is None or isinstance(reroute, RecaderoError):
                attempt.rerouted = call
                attempt.reroute = reroute
                attempt.held = True
                raise _HeldBack

            # An endpoint rotating through groups would be passed around forever. The call that brought
            # the attempt to this group is sent instead.
            call = rerouted
            attempt.request = call.request

        attempt.built = copy_request(call.request)
        return call

    @property
    def error_collector(self) -> ErrorCollector:
        return self._error_collector

    @staticmethod
    def _instantiate_middlewares(holder: MiddlewareHolder, dependencies: dict[str, Any]) -> list[RequestMiddleware]:
        "Instantiate registered middleware factories once, injecting dependencies."
        middlewares: list[RequestMiddleware] = []
        for factory in holder:
            try:
                middlewares.append(factory(**get_func_kwargs(factory, **dependencies)))
            except Exception as exc:
                raise RecaderoError(
                    f"Failed to instantiate request middleware factory {factory!r}",
                ) from exc

        return middlewares

    def _check_dispatch(self, attempt: Attempt, request: Request) -> bool:
        """Check the final target and report whether automatic redirects must be blocked."""
        if self._middlewares or (attempt.ticket is None and attempt.call is None):
            self._check_attempt_request(attempt, request, "Middleware")
        # A backend following a 307/308 can replay a write behind the retry policy's back.
        return (
            attempt.retry_blocked
            and request.allow_redirects
            and request.method.upper() not in ("GET", "HEAD", "OPTIONS", "TRACE")
        )

    def _build_handler(self, stack: AsyncExitStack, attempt: Attempt) -> RequestHandler:
        "Compose the middleware chain around the innermost dispatch."
        sent = False

        async def dispatch(request: Request) -> Response | None:
            # The pause can start while a middleware awaits too. An attempt already sent goes on,
            # with whatever its middlewares send again: running the chain anew would repeat it. One
            # held back sends nothing until the chain runs again, for the same reason.
            nonlocal sent
            if self._stopped or attempt.cancelled:
                raise asyncio.CancelledError
            if attempt.held or (not sent and self._rate_limiter_manager.blocked(attempt)):
                attempt.held = True
                raise _HeldBack

            blocked_redirect = self._check_dispatch(attempt, request)
            lease = attempt.lease
            if lease is not None:
                if sent:
                    raise LimitError("middleware dispatched a limited attempt twice")
                _check_reservation(attempt)
            if blocked_redirect:
                request = replace(request, allow_redirects=False)
            request_ctx = self._session.make_request(request)
            guard = None
            if lease is not None:
                guard = _TransportGuard(self, attempt, lease)
                if watch := getattr(self._session, "watch", None):
                    watch(request_ctx, guard.before_write, lease.sent, guard.feedback)
                stack.callback(lease.release)
            sent = True
            attempt.notify_dispatch(sent=True)
            return await self._transport(stack, attempt, request, request_ctx, guard, blocked_redirect=blocked_redirect)

        handler: RequestHandler = dispatch
        for middleware in reversed(self._middlewares):
            next_handler = handler

            async def wrapped(
                request: Request,
                _mw: RequestMiddleware = middleware,
                _next: RequestHandler = next_handler,
            ) -> Response | None:
                return await _mw(_next, request)

            handler = wrapped

        return handler

    @staticmethod
    def _reject_delay(delay):
        raise RetryAfterTooLong(delay, monotonic() + delay)

    async def _transport(self, stack, attempt, request, request_ctx, guard, *, blocked_redirect) -> Response:
        start_time = monotonic()
        status_code = exception_type = retry_after = None
        try:
            response = await stack.enter_async_context(request_ctx)
            status_code = response.status
            if guard:
                guard.response(response)
            # A peer must not slip through while the error body is still streaming.
            if status_code in (429, 503) and (delay := retry_after_seconds(status_code, response.headers)):
                if not guard and not self._legacy and not attempt.retry_blocked and delay > self._gate.max_retry_after:
                    self._reject_delay(delay)
                self._rate_limiter_manager.pause_group(
                    RequestOutcome(
                        group_key=attempt.group_key,
                        started_at=start_time,
                        latency=monotonic() - start_time,
                        status_code=status_code,
                        exception_type=HTTPException,
                        retry_after=delay,
                    )
                )
            await _raise_for_status(request, response, self._max_error_body_size, blocked_redirect=blocked_redirect)

            if request.buffer_body is True or (request.buffer_body is None and self._buffer_body):
                await response.read()
        except Exception as exc:
            exception_type = type(exc)
            if guard:
                guard.failed(exc)
            if status_code is None and isinstance(exc, HTTPException):
                status_code = exc.status_code
                retry_after = parse_retry_after(exc)

            raise
        else:
            return response
        finally:
            if guard:
                guard.finish()
            # Recorded here, not around the chain: a middleware or the retry decision above
            # can swallow the failure before it gets there.
            self._record_outcome(
                attempt,
                started_at=start_time,
                latency=monotonic() - start_time,
                status_code=status_code,
                exception_type=exception_type,
                retry_after=retry_after,
            )

    async def _retry(self, attempt: Attempt, exc: Exception) -> bool:
        "Admit the request again when the retry policy allows it, reporting whether it was."
        request = attempt.request
        if attempt.cancelled or attempt.retry_blocked or isinstance(exc, _EndpointChanged) or contains_limit_error(exc):
            return False
        delay = self._retry_policy.next_delay(request, exc, attempt.retries)
        if delay is None or attempt.cancelled:
            return False

        retries = attempt.retries + 1
        logger.debug("Retrying %s %s in %0.10gs (retry %d)", request.method, request.url, delay, retries)
        # Never waits for a slot: this runs inside a request job, and slots free up through
        # the scheduler.
        admitted = await self._admit(
            # a call starts over from what its endpoint built, a request keeps what the middlewares changed
            request if attempt.built is None else attempt.built,
            delay=delay,
            wait_for_slot=False,
            retries=retries,
            contract=attempt.contract,
            priority=attempt.priority,
            call=attempt.call,
            ticket=attempt.ticket,
            # A middleware can have broken the request in place. group_by would fail on it, and the run
            # along with it, so the retry stays in its group: it fails on its own, or is repaired there.
            reroute=attempt.policy if attempt.ticket is not None or not _is_valid(request) else None,
        )
        if not admitted:
            return False

        # counted once the attempt is queued: a canceled admission is not a retry
        self._stats.request_retried()
        return True

    def _record_outcome(
        self,
        attempt: Attempt,
        *,
        started_at: float,
        latency: float,
        status_code: int | None,
        exception_type: type[BaseException] | None,
        retry_after: float | None,
    ):
        "Feed a transport outcome to the adaptive rate limiter, under the key it was routed with."
        # A cancelled transport with no response is not evidence that the server can speed up.
        if status_code is None and exception_type is None:
            return
        # not guarded on the key: adaptive needs per_group, which routes every attempt, and None
        # is a group key like any other
        if not self._rate_limiter_manager.adaptive_strategy and not retry_after:
            return

        self._rate_limiter_manager.on_request_outcome(
            RequestOutcome(
                group_key=attempt.group_key,
                started_at=started_at,
                latency=latency,
                retry_after=retry_after,
                status_code=status_code,
                exception_type=exception_type,
            ),
        )

    async def _execute_attempt(self, attempt: Attempt, stack: AsyncExitStack) -> Received | _Skipped:
        """Build, dispatch and parse once. The caller owns the response lifetime and any retry."""
        start_time = monotonic()
        handler = self._build_handler(stack, attempt)
        try:
            _check_reservation(attempt)
            # Even after a pause, build again. If that fails, attempt.request is the last valid request.
            call = self._build_call(attempt)
            request = attempt.request
            url = _log_url(request) if logger.isEnabledFor(DEBUG) else None
            logger.debug("Sending request: %s %s", request.method, url)
            try:
                response = await handler(request)
            finally:
                # A cached response consumes no interval. Release the producer before
                # parsing or handling a result which can depend on another request.
                attempt.notify_dispatch(sent=False)
                if attempt.lease is not None and not attempt.lease.sent_at:
                    attempt.release_permit()

            # A middleware can swallow the pause signal and even return a replacement response.
            if attempt.held:
                return _Skipped.HELD

            if response is None:
                if logger.isEnabledFor(DEBUG):
                    logger.debug("Request handled without a response: %s %s", request.method, url or _log_url(request))
                return _Skipped.HANDLED

            # Parse the response the chain returned, which can differ from the transport's.
            value = await call.parse(response) if call is not None else None
        except (BaseExceptionGroup, _HeldBack) as exc:
            failure = _get_failure(exc)
            if failure is None:
                return _Skipped.HELD

            raise failure  # noqa: B904, it is exc itself or a part of it

        if logger.isEnabledFor(DEBUG):
            logger.debug(
                "Response received: %s %s - status=%d, latency=%.3fs",
                request.method,
                url or _log_url(request),
                response.status,
                monotonic() - start_time,
            )
        return Received(response, value)

    async def _execute_once(self, attempt: Attempt) -> Received | _Skipped:
        """Only retry an execution failure that survived response cleanup unchanged."""
        failure = None
        outcome: Received | _Skipped = _Skipped.HANDLED
        try:
            async with AsyncExitStack() as stack:
                try:
                    outcome = await self._execute_attempt(attempt, stack)
                except Exception as exc:
                    failure = exc
                    raise

                if isinstance(outcome, Received) and attempt.ticket is None:
                    # Streaming responses must be consumed inside the HTTP context.
                    has_handler = attempt.call is not None or attempt.request.callback is not None
                    if self._handlers is None or not has_handler or outcome.response._content is None:
                        await self._delivery.success(attempt, outcome)
                        outcome = _Skipped.DELIVERED
        except Exception as exc:
            attempt.notify_dispatch(sent=False)
            if exc is failure and await self._retry(attempt, exc):
                return _Skipped.RETRIED
            raise
        if outcome is _Skipped.HANDLED and attempt.ticket is not None and not attempt.cancelled:
            raise RecaderoError("Middleware finished the call without a response")
        return outcome

    async def _send_request(self, attempt: Attempt) -> Received | None:
        """Complete the HTTP context before publishing a result or running a separate handler."""
        if not attempt.held:
            self._stats.request_started()
        attempt.held = False
        delivery = None
        try:
            outcome = await self._execute_once(attempt)
            if attempt.cancelled:
                return None
            if outcome is _Skipped.HELD:
                if not self._stopped:
                    self._take_back(attempt)
            elif outcome is _Skipped.DELIVERED:
                self._stats.request_succeeded()
            elif isinstance(outcome, Received):
                if attempt.ticket is not None:
                    return outcome
                delivery = outcome
        except Exception as exc:
            if attempt.ticket is not None:
                raise
            self._stats.request_failed()
            request, call = attempt.request, attempt.call
            logger.debug(
                "Request exception: %s %s - %s: %s", request.method, _log_url(request), type(exc).__name__, exc
            )
            on_error = request.errback if call is None else call.on_error
            if self._handlers is None or on_error is None:
                await self._delivery.failure(request, exc, call)
            else:
                delivery = exc
        finally:
            attempt.release_permit()

        if delivery is not None and self._handlers is not None:
            await self._run_handler(self._handlers, attempt, delivery)
        return None

    async def _run_handler(self, handlers: _HandlerSlots, attempt: Attempt, delivery: Received | Exception):
        "Transfer the current task from HTTP to delivery before waiting for a handler slot."
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("Handler requires a running request task")
        if task not in self._running:
            # Eager execution can get here before create_task returns to _start_next.
            await asyncio.sleep(0)

        self._running.remove(task)
        handlers.tasks.add(task)
        # Keep parser context for its handler, without leaking it to the next HTTP task.
        handlers.dispatch_context.run(self._start_next)

        async with handlers.semaphore:
            if self._stopped:
                return
            if isinstance(delivery, Exception):
                await self._delivery.failure(attempt.request, delivery, attempt.call)
                return

            try:
                await self._delivery.success(attempt, delivery)
            except Exception as exc:
                self._stats.request_failed()
                await self._delivery.failure(attempt.request, exc, attempt.call)
            else:
                self._stats.request_succeeded()

    async def wait(self):
        """Wait until every queued request has run."""
        logger.debug("Request manager waiting for completion")
        self._initialized = True
        # a canceled wait must not cancel the listener
        await asyncio.shield(self._require_listening())
        logger.debug("Request manager wait completed")

    async def shutdown(self):
        logger.debug("Request manager shutting down")

        self._initialized = True
        if self._task is not None:
            await self._task

        logger.debug("Request manager shutdown completed")

    @property
    def listener(self) -> asyncio.Task[None]:
        "The queue listener task."
        return self._require_listening()

    def _require_listening(self) -> asyncio.Task[None]:
        if self._task is None:
            raise RuntimeError("Request manager is not listening: call start_listening() first")

        return self._task

    def start_listening(self):
        logger.debug("Request manager starting queue listener")
        listener = self._listen_queue()
        try:
            self._task = asyncio.create_task(listener)
        except BaseException:
            listener.close()
            raise
        self._task.add_done_callback(self._listener_done)

    def _listener_done(self, listener: asyncio.Task[None]):
        if not listener.cancelled() and (exc := listener.exception()) is not None:
            self._admission_slots.close()
            self._tickets.close(exc)
        elif listener.cancelled():
            self.stop()

    async def _listen_queue(self):
        "Feed queued attempts to the rate limiter until nothing is left anywhere to run."
        batch_left = self._DISPATCH_BATCH
        while (
            not self._initialized
            or self._running
            or self._refusals
            or (self._handlers is not None and self._handlers.tasks)
            or not self._pending.empty()
            or self._queue
            or self._gate.waiters
            or self._rate_limiter_manager.active
            or await self._rate_limiter_manager.shutdown()
        ):
            if self._stopped:
                logger.debug("Queue listener stopped")
                return

            # Leave requests in priority order during a global interval. There
            # is no final sleep to sit through once all the work has finished.
            if delay := self._rate_limiter_manager.global_delay:
                await self._queue.wait(delay)
                continue
            admitted = self._gate.pop(self._queue.peek_ready()) if self._gate.dirty else None
            attempt = admitted or self._queue.pop_ready()
            if attempt is None:
                await self._queue.wait()
            elif not attempt.cancelled:
                if admitted is None and attempt.contract and self._gate.park(attempt):
                    del attempt
                    continue
                del admitted
                if attempt.limit_error is not None:
                    self._refuse(attempt, attempt.limit_error)
                    await asyncio.sleep(0)
                    continue
                routing = self._rate_limiter_manager(attempt)
                del attempt
                await routing
                # Groups already yield while routing. For direct dispatch fill free
                # HTTP slots in small batches. At capacity, give callbacks a turn
                # before taking more requests out of priority order into the FIFO.
                if not self._per_group:
                    batch_left -= 1
                    if not batch_left or len(self._running) >= self._concurrent_requests:
                        batch_left = self._DISPATCH_BATCH
                        await asyncio.sleep(0)

        logger.info("Queue listener completed: all requests processed")

    def stop_accepting(self):
        """Drop what the entrypoints schedule from here on.

        Previously scheduled requests, their retries and callback follow-ups can still run.
        """
        self._admission_slots.close_entrypoint()

    def stop(self):
        """Send nothing more. Requests in flight go on, every attempt not started yet is dropped.

        So is anything scheduled from here on, without waiting for a slot: what would free one may
        itself be waiting for the caller to clean up.
        """
        if self._stopped:
            return
        self._stopped = True
        self._admission_slots.close()
        # Cancel a handler once, before its nested future can wake it with CancelledError.
        for task in self._refusals:
            self._cancel_once(task)
        if self._handlers is not None:
            for task in self._handlers.tasks:
                self._cancel_once(task)
        self._tickets.close()

    async def close(self):
        """Stop the queue listener and close the underlying resources. Anything still queued is dropped."""
        self.stop()
        # Without this a listener left running after close() fails on closed resources,
        # and the exception surfaces later as an unretrieved task exception.
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task

        await execute_coroutines(
            self._rate_limiter_manager.close(),
            self._close_attempts(),
            self._session.close(),
            on_error=partial(self._error_collector.record, "close"),
        )
        self._gate.close()
        logger.debug("Request manager closed successfully")
