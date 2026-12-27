import asyncio
import codecs
import heapq
from contextlib import AsyncExitStack, suppress
from functools import partial
from logging import getLogger
from math import isfinite
from time import monotonic
from typing import Any, Awaitable, Callable

from aiojobs import Scheduler

from recadero._helpers.asyncio import execute_coroutine, execute_coroutines
from recadero._helpers.deps import CALLBACK_ARGUMENTS, reject_reserved_cb_kwargs
from recadero._helpers.func import get_func_kwargs, get_handler_kwargs
from recadero._helpers.http import parse_retry_after, parse_url
from recadero.config import RateLimitConfig, RequestRetryConfig, SchedulerConfig
from recadero.exceptions import HTTPException, InvalidRequestData, InvalidURL, RecaderoError
from recadero.holders import HandlerHolder, MiddlewareHolder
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
from recadero.types.session import DEFAULT_MAX_ERROR_BODY_SIZE, Attempt, Request, ScheduleRequest

from .calls import CallScheduler, EnqueueCall, ScheduledCall, copy_request
from .errors import ErrorCollector
from .rate_limiter import RateLimitManager, RequestOutcome
from .retry import RetryPolicy
from .session import SessionMaker
from .stats import RunStats

logger = getLogger(__name__)


_RequestQueue = asyncio.PriorityQueue[Attempt]
_RequestHead = list[Attempt]


class _HeldBack(BaseException):
    "Unwinds an attempt that has to wait again, its group paused or left. No failure, so not an Exception."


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


async def _raise_for_status(request: Request, response: Response, max_error_body_size: int):
    "Raise :class:`HTTPException` when the response carries a non-ok status."
    if response.ok:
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


class _PendingSlots:
    "Counts requests accepted but not yet handed to the scheduler. A limit of 0 disables counting."

    def __init__(self, limit: int):
        self._limit = limit
        self._count = 0
        self._space = asyncio.Event()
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
        if not self._limit:
            return False

        while wait and self.accepts(wait=wait) and self._count >= self._limit:
            self._space.clear()
            await self._space.wait()

        if not self.accepts(wait=wait):
            return False

        self._count += 1
        return True

    def release(self, attempt: Attempt):
        if not attempt.holds_slot:
            return

        attempt.holds_slot = False
        self._count -= 1
        self._space.set()

    def reclaim(self, attempt: Attempt):
        "Count an attempt the scheduler gave back. Never waits: it was admitted once already."
        if self._limit and not attempt.holds_slot:
            attempt.holds_slot = True
            self._count += 1

    def close_entrypoint(self):
        "Admit nothing more from the entrypoint, and let go of everyone waiting for a slot."
        self._entrypoint_closed = True
        self._space.set()

    def close(self):
        "Admit nothing more from anyone."
        self._closed = True
        self.close_entrypoint()


async def _admit(
    queue: _RequestQueue,
    heap: _RequestHead,
    slots: _PendingSlots,
    request: Request,
    *,
    delay: float | None,
    wait_for_slot: bool,
    retries: int = 0,
    call: ScheduledCall | None = None,
    reroute: GroupPolicy | None = None,
) -> bool:
    "Queue one attempt of a request, on the delayed heap when it must wait first. A stopped run drops it."
    # Taken before the slot is acquired: waiting for admission must not extend the delay.
    now = monotonic()
    holds_slot = await slots.acquire(wait=wait_for_slot)

    if not slots.accepts(wait=wait_for_slot):
        logger.debug("Dropping request, the run is stopping: %s %s", request.method, request.url)
        # a producer looping over this call must still let the loop run
        await asyncio.sleep(0)
        return False

    attempt = Attempt(
        priority=now + delay if delay else request.priority,
        request=request,
        holds_slot=holds_slot,
        retries=retries,
        call=call,
        reroute=reroute,
    )
    if delay:
        heapq.heappush(heap, attempt)
    else:
        queue.put_nowait(attempt)

    return True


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


def _get_request_sender(
    queue: _RequestQueue,
    heap: _RequestHead,
    slots: _PendingSlots,
    *,
    wait_for_slot: bool,
) -> ScheduleRequest:
    "Creates a request sender. Only the entrypoint variant waits for a free slot."

    async def sender(request: Request) -> Request:
        _validate(request)
        await _admit(queue, heap, slots, request, delay=request.delay, wait_for_slot=wait_for_slot)
        return request

    return sender


def _get_call_sender(
    queue: _RequestQueue,
    heap: _RequestHead,
    slots: _PendingSlots,
    *,
    wait_for_slot: bool,
) -> EnqueueCall:
    "The same for a call, which the attempt keeps to build its request again."

    async def sender(request: Request, call: ScheduledCall):
        _validate(request)
        await _admit(queue, heap, slots, request, delay=request.delay, wait_for_slot=wait_for_slot, call=call)

    return sender


class RequestManager:
    """Carries a request from ``schedule_request`` to its callback, or a call from ``schedule`` to its handler.

    Accepted requests wait in a priority queue, or on a heap when they were given a delay. A
    listener task moves them through the rate limiter to the scheduler, which runs the middleware
    chain and the dispatch inside it. A failure the retry policy accepts is admitted again instead
    of reaching the errback.

    Args:
        scheduler_config (SchedulerConfig): Concurrency limits and the admission cap.
        rate_limit_config (RateLimitConfig): How requests are grouped and paced.
        retry_config (RequestRetryConfig): What is retried, how often and after how long.
        shutdown_check_interval (float): How long the listener may block before rechecking whether
            the run is over.
        sessionmaker (SessionMaker): Builds the HTTP session requests are sent through.
        dependencies (dict[str, Any]): Injected into middleware factories, callbacks and errbacks
            by parameter name.
        middleware_holder (MiddlewareHolder): The registered request middleware factories.
        error_collector (ErrorCollector | None): Records errors that are logged and dropped.
        max_error_body_size (int): Bytes of a failed response read into the ``HTTPException`` message.
        stats (RunStats | None): Counts attempts for the run's outcome.
        buffer_body (bool): Whether to read a body before the callback runs, unless the request says.
        group_by (GroupBy | None): Maps a request to its rate limit group, interval and ceiling.
        should_retry (ShouldRetry | None): Decides a failure the retry config cannot express.
        handler_holder (HandlerHolder | None): The registered handlers of endpoints.
    """

    def __init__(
        self,
        scheduler_config: SchedulerConfig,
        rate_limit_config: RateLimitConfig,
        retry_config: RequestRetryConfig,
        shutdown_check_interval: float,
        sessionmaker: SessionMaker,
        dependencies: dict[str, Any],
        middleware_holder: MiddlewareHolder,
        error_collector: ErrorCollector | None = None,
        max_error_body_size: int = DEFAULT_MAX_ERROR_BODY_SIZE,
        stats: RunStats | None = None,
        *,
        buffer_body: bool = True,
        group_by: GroupBy | None = None,
        should_retry: ShouldRetry | None = None,
        handler_holder: HandlerHolder | None = None,
    ):
        self._error_collector = ErrorCollector() if error_collector is None else error_collector
        self._stats = RunStats() if stats is None else stats
        self._max_error_body_size = max_error_body_size
        self._buffer_body = buffer_body
        logger.info(
            "Creating scheduler: concurrent_requests=%s, pending_requests=%s, close_timeout=%s",
            scheduler_config.concurrent_requests,
            scheduler_config.pending_requests,
            scheduler_config.close_timeout,
        )
        self._scheduler = Scheduler(
            limit=scheduler_config.concurrent_requests,
            pending_limit=scheduler_config.pending_requests,
            close_timeout=scheduler_config.close_timeout,
        )
        self._shutdown_check_interval = shutdown_check_interval
        # A maxsize would deadlock: _pop_due_delayed fills it from its only consumer.
        self._ready_queue: _RequestQueue = asyncio.PriorityQueue()
        self._delayed_heap: _RequestHead = []
        self._pending_slots = _PendingSlots(scheduler_config.ready_queue_max_size)
        self._request_sender = _get_request_sender(
            self._ready_queue,
            self._delayed_heap,
            self._pending_slots,
            wait_for_slot=True,
        )
        # A job holds a scheduler slot, and slots free up through the scheduler: waiting deadlocks.
        self._job_sender = _get_request_sender(
            self._ready_queue,
            self._delayed_heap,
            self._pending_slots,
            wait_for_slot=False,
        )
        handlers = HandlerHolder() if handler_holder is None else handler_holder
        self._call_sender, job_call_sender = (
            CallScheduler(
                handlers,
                _get_call_sender(
                    self._ready_queue,
                    self._delayed_heap,
                    self._pending_slots,
                    wait_for_slot=wait_for_slot,
                ),
            )
            for wait_for_slot in (True, False)
        )
        self._dependencies: dict[str, Any] = {
            "schedule_request": self._job_sender,
            "schedule": job_call_sender,
            **dependencies,
        }
        self._middleware_holder = middleware_holder
        self._rate_limiter_manager = RateLimitManager(
            rate_limit_config,
            retry_config=retry_config,
            schedule=self._schedule,
            error_collector=self._error_collector,
            group_by=group_by,
        )
        self._retry_policy = RetryPolicy(retry_config, should_retry=should_retry)
        self._middlewares: list[RequestMiddleware] = self._instantiate_middlewares()
        self._initialized = False
        self._stopped = False
        self._task: asyncio.Task[None] | None = None
        self._hand_off: asyncio.Task[None] | None = None
        # last: a failure after it would leave it unclosed
        self._session = sessionmaker()

    @property
    def sender(self) -> ScheduleRequest:
        return self._request_sender

    @property
    def call_sender(self) -> Schedule:
        "The ``schedule`` of the entrypoints, waiting for a free slot like :attr:`sender`."
        return self._call_sender

    async def _run_attempt(self, attempt: Attempt):
        """Run one attempt as a scheduler job.

        Wraps the call rather than passing ``self._send_request(attempt)`` to
        :func:`execute_coroutine` at the spawn: that builds the inner coroutine before the job is
        accepted, and a job the scheduler never runs leaves it unawaited.
        """
        # A closing scheduler starts the jobs it still holds before canceling them, and an eager
        # task runs up to its first suspension right there.
        if self._stopped:
            attempt.release_permit()
            return

        # the pause can start while the attempt waits for a scheduler slot
        if self._rate_limiter_manager.is_paused(attempt):
            self._take_back(attempt)
            return

        await execute_coroutine(
            self._send_request(attempt),
            on_error=partial(self._error_collector.record, "request"),
        )

    async def _schedule(self, attempt: Attempt):
        "Hand an attempt to the scheduler and free the slot it held while queued."
        job = self._run_attempt(attempt)
        try:
            await self._scheduler.spawn(job)
        except BaseException:
            # spawn rejects a closed scheduler before it wraps the coroutine in a job, so nothing
            # will ever run it; closing it here keeps it from being reported unawaited
            job.close()
            raise
        finally:
            self._pending_slots.release(attempt)

    def _take_back(self, attempt: Attempt):
        """Queue again an attempt that sent nothing. The job ends, and its slot goes to another.

        One whose group is paused returns to that group, one that left its group is routed again.
        """
        if attempt.reroute is not None:
            logger.debug("Request left rate limit group %r: %s", attempt.group_key, attempt.request.url)
            # queued first, as in a group: in neither place, it would let the run finish without it
            self._ready_queue.put_nowait(attempt)
            attempt.release_permit()
        else:
            logger.debug("Rate limit group %r is paused, holding %s", attempt.group_key, attempt.request.url)
            self._rate_limiter_manager.take_back(attempt)

        self._pending_slots.reclaim(attempt)

    def _build_call(self, attempt: Attempt) -> Call[Any] | None:
        """Give an attempt of a call its own request. One scheduled as a request keeps what it has.

        Raises:
            _HeldBack: The new request belongs to another rate limit group, so it waits for its turn there.
                Or ``group_by`` failed on it, which is raised when the attempt is routed again.
            RecaderoError: The endpoint built a request that cannot be sent.
        """
        if attempt.call is None:
            return None

        # held back by a pause after the middlewares ran: what they changed belongs to that run
        if attempt.built is not None:
            attempt.request, attempt.built = attempt.built, None

        # good for one build: what is sent goes through the middlewares, which can change it in place
        rerouted, attempt.rerouted = attempt.rerouted, None
        call = attempt.call.build()
        # Before group_by sees it, now or when a retry is routed: a request that cannot be sent fails on its
        # own, while a failing hook fails the run.
        _validate(call.request)
        attempt.request = call.request

        reroute = self._rate_limiter_manager.find_reroute(attempt)
        if reroute is not None:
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

    def _instantiate_middlewares(self) -> list[RequestMiddleware]:
        "Instantiate registered middleware factories once, injecting dependencies."
        middlewares: list[RequestMiddleware] = []
        for factory in self._middleware_holder:
            try:
                middlewares.append(factory(**get_func_kwargs(factory, **self._dependencies)))
            except Exception as exc:
                raise RecaderoError(
                    f"Failed to instantiate request middleware factory {factory!r}",
                ) from exc

        return middlewares

    def _build_handler(self, stack: AsyncExitStack, attempt: Attempt) -> RequestHandler:
        "Compose the middleware chain around the innermost dispatch."
        sent = False

        async def dispatch(request: Request) -> Response | None:
            # Revalidated: a middleware can change the request after it was queued. Outside the
            # try, like the build: a rejection is a contract error, not a transport outcome.
            _validate(request)

            # The pause can start while a middleware awaits too. An attempt already sent goes on,
            # with whatever its middlewares send again: running the chain anew would repeat it. One
            # held back sends nothing until the chain runs again, for the same reason.
            nonlocal sent
            if attempt.held or (not sent and self._rate_limiter_manager.is_paused(attempt)):
                attempt.held = True
                raise _HeldBack

            sent = True
            request_ctx = self._session.make_request(request)

            start_time = monotonic()
            status_code = exception_type = retry_after = None

            try:
                response = await stack.enter_async_context(request_ctx)
                status_code = response.status
                await _raise_for_status(request, response, self._max_error_body_size)

                if request.buffer_body is True or (request.buffer_body is None and self._buffer_body):
                    await response.read()
            except Exception as exc:
                exception_type = type(exc)

                if isinstance(exc, HTTPException):
                    status_code = exc.status_code
                    if self._rate_limiter_manager.adaptive_strategy:
                        retry_after = parse_retry_after(exc)

                raise
            else:
                return response
            finally:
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

    async def _retry(self, attempt: Attempt, exc: Exception) -> bool:
        "Admit the request again when the retry policy allows it, reporting whether it was."
        request = attempt.request
        delay = self._retry_policy.next_delay(request, exc, attempt.retries)
        if delay is None:
            return False

        retries = attempt.retries + 1
        logger.debug("Retrying %s %s in %0.10gs (retry %d)", request.method, request.url, delay, retries)
        # Never waits for a slot: this runs inside a request job, and slots free up through
        # the scheduler.
        admitted = await _admit(
            self._ready_queue,
            self._delayed_heap,
            self._pending_slots,
            # a call starts over from what its endpoint built, a request keeps what the middlewares changed
            request if attempt.built is None else attempt.built,
            delay=delay,
            wait_for_slot=False,
            retries=retries,
            call=attempt.call,
            # A middleware can have broken the request in place. group_by would fail on it, and the run
            # along with it, so the retry stays in its group: it fails on its own, or is repaired there.
            reroute=None if _is_valid(request) else attempt.policy,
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
        # not guarded on the key: adaptive needs per_group, which routes every attempt, and None
        # is a group key like any other
        if not self._rate_limiter_manager.adaptive_strategy:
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

    async def _send_request(self, attempt: Attempt):
        request = attempt.request
        start_time = monotonic()
        url = _log_url(request)
        # an attempt held back was counted when it was first handed to the chain
        if not attempt.held:
            self._stats.request_started()

        attempt.held = False
        take_back = False

        try:
            async with AsyncExitStack() as stack:
                handler = self._build_handler(stack, attempt)

                try:
                    # Every time the chain runs, a run after a pause included. When the endpoint fails
                    # or builds what cannot be sent, the retry decision and on_error get the last valid request.
                    call = self._build_call(attempt)
                    if call is not None:
                        request = call.request
                        url = _log_url(request)

                    logger.debug("Sending request: %s %s", request.method, url)
                    response = await handler(request)
                    result = None
                    # not in dispatch: a middleware can replace the response, or swallow the pause signal
                    if call is not None and response is not None and not attempt.held:
                        result = await call.parse(response)
                except (Exception, BaseExceptionGroup, _HeldBack) as exc:
                    failure = _get_failure(exc)
                    if failure is None:
                        take_back = True
                        return

                    # Wraps the chain rather than dispatch, so a middleware turning a 200 into a
                    # failure is retried too. So is a call's parse, which finds the errors an API puts
                    # into a 200. The callback below stays outside: failing to process a response is no
                    # reason to fetch it again.
                    if isinstance(failure, Exception) and await self._retry(attempt, failure):
                        return

                    raise failure  # noqa: B904, it is exc itself or a part of it

                # a middleware can swallow the signal, and nothing was sent all the same
                if attempt.held:
                    take_back = True
                    return

                if response is None:
                    logger.debug(
                        "Request handled without a response: %s %s",
                        request.method,
                        url,
                    )
                    return

                logger.debug(
                    "Response received: %s %s - status=%d, latency=%.3fs",
                    request.method,
                    url,
                    response.status,
                    monotonic() - start_time,
                )

                if attempt.call is None:
                    await self._callback(request, response)
                else:
                    await self._handle_result(attempt.call, request, response, result)

                self._stats.request_succeeded()
        except Exception as exc:
            self._stats.request_failed()
            logger.debug("Request exception: %s %s - %s: %s", request.method, url, type(exc).__name__, exc)
            await self._handle_exception(attempt.request, exc, attempt.call)
        finally:
            # Covers the same span as the scheduler slot, callback included, so that a group's
            # ceiling means the same thing as its share of concurrent_requests.
            if take_back and not self._stopped:
                self._take_back(attempt)
            else:
                attempt.release_permit()

    async def _callback(self, request: Request, response: Response):
        if request.callback is None:
            return

        # a middleware can have changed them since the request was sent, or answered without sending it
        reject_reserved_cb_kwargs(request.cb_kwargs)

        # built rather than unpacked at the call: duplicate keys across two ** is a TypeError,
        # and cb_kwargs is free-form
        kwargs = {**self._dependencies, **request.cb_kwargs, "request": request, "response": response}
        await request.callback(**get_func_kwargs(request.callback, **kwargs))

    async def _handle_result(self, call: ScheduledCall, request: Request, response: Response, result: Any):
        kwargs = {**self._dependencies, **call.values, "request": request, "response": response}
        await call.on(result, **get_handler_kwargs(call.on, **kwargs))

    def _get_errback(
        self,
        request: Request,
        exc: Exception,
        call: ScheduledCall | None,
    ) -> Callable[[], Awaitable[Any]] | None:
        "What handles the failure, with its arguments filled in when it is called, or ``None``."
        if call is not None:
            on_error = call.on_error
            if on_error is None:
                return None

            kwargs = {**self._dependencies, **call.values, "request": request}
            return lambda: on_error(exc, **get_handler_kwargs(on_error, **kwargs))

        errback = request.errback
        if errback is None:
            return None

        # dropped rather than rejected: raising here would hide the failure being handled
        cb_kwargs = {name: value for name, value in request.cb_kwargs.items() if name not in CALLBACK_ARGUMENTS}
        kwargs = {**self._dependencies, **cb_kwargs, "request": request, "exc": exc}
        return lambda: errback(**get_func_kwargs(errback, **kwargs))

    async def _handle_exception(self, request: Request, exc: Exception, call: ScheduledCall | None = None):
        errback = self._get_errback(request, exc, call)
        if errback is not None:
            try:
                await errback()
            except Exception as errback_exc:
                logger.exception(
                    "Errback failed for %s %s: original=%s, errback=%s",
                    request.method,
                    request.url,
                    type(exc).__name__,
                    type(errback_exc).__name__,
                )
                raise ExceptionGroup("Errback failed", [exc, errback_exc]) from None
        else:
            logger.error("%s: %s: %s", request.method, request.url, exc, exc_info=exc)
            self._error_collector.record("request", exc)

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
        self._task = asyncio.create_task(self._listen_queue())

    async def _listen_queue(self):
        "Feed queued attempts to the rate limiter until nothing is left anywhere to run."
        while (
            not self._initialized
            or len(self._scheduler) > 0
            or self._rate_limiter_manager.active
            or not self._ready_queue.empty()
            or len(self._delayed_heap) > 0
            or await self._rate_limiter_manager.shutdown()
        ):
            await self._pop_due_delayed()

            # Not wait_for: on Python <= 3.11 it cancels through a wrapper task and loses a
            # close() cancellation landing in the same iteration as the timeout.
            try:
                async with asyncio.timeout(self._next_timeout()):
                    attempt = await self._ready_queue.get()
            except asyncio.TimeoutError:
                continue

            if self._stopped:
                logger.debug("Queue listener stopped")
                return

            hand_off = asyncio.create_task(self._rate_limiter_manager(attempt))
            try:
                await asyncio.shield(hand_off)
            except asyncio.CancelledError:
                logger.debug("Queue listener canceled")
                # the shield leaves it running, and close() has to settle it
                self._hand_off = hand_off
                break

        logger.info("Queue listener completed: all requests processed")

    async def _pop_due_delayed(self):
        """Pop every due attempt from the delayed heap."""
        now = monotonic()
        while self._delayed_heap and self._delayed_heap[0].priority <= now:
            attempt = heapq.heappop(self._delayed_heap)
            # the heap orders by deadline
            attempt.priority = attempt.request.priority
            await self._ready_queue.put(attempt)

    def _next_timeout(self) -> float:
        "Capped at the shutdown check interval: the heap can change while the listener waits."
        if not self._delayed_heap:
            return self._shutdown_check_interval

        timeout = self._delayed_heap[0].priority - monotonic()
        return max(0.0, min(timeout, self._shutdown_check_interval))

    def stop_accepting(self):
        """Drop what the entrypoints schedule from here on.

        What was accepted before is still sent, along with its retries and what its callbacks schedule.
        """
        self._pending_slots.close_entrypoint()

    def stop(self):
        """Send nothing more. Requests in flight go on, every attempt not started yet is dropped.

        So is anything scheduled from here on, without waiting for a slot: what would free one may
        itself be waiting for the caller to clean up.
        """
        self._stopped = True
        self._pending_slots.close()

    async def _settle_hand_off(self):
        "Cancel the hand-off the canceled listener left running, so no coroutine is left unawaited."
        hand_off, self._hand_off = self._hand_off, None
        if hand_off is None:
            return

        hand_off.cancel()
        await asyncio.wait((hand_off,))
        if not hand_off.cancelled():
            hand_off.result()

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
            self._settle_hand_off(),
            self._rate_limiter_manager.close(),
            self._scheduler.close(),
            self._session.close(),
            on_error=partial(self._error_collector.record, "close"),
        )
        logger.debug("Request manager closed successfully")
