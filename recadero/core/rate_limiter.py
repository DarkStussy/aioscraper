import asyncio
import heapq
import logging
from collections import OrderedDict
from contextvars import copy_context
from dataclasses import dataclass
from functools import partial
from math import isfinite
from time import monotonic
from typing import Any, Awaitable, Callable, Hashable, Self

from yarl import URL

from recadero.config import RateLimitConfig, RequestRetryConfig
from recadero.exceptions import ConnectionFailed, RecaderoError, TransportTimeout
from recadero.types import GroupBy, GroupPolicy
from recadero.types.session import Attempt, Request

from .errors import ErrorCollector
from .request_queue import ReadyQueue

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class AdaptiveMetrics:
    """What one group's recent history looks like to :class:`AdaptiveStrategy`.

    Attributes:
        ewma_latency (float): Smoothed request latency in seconds.
        ewma_alpha (float): Weight of the newest sample (0 < alpha <= 1).
        success_count (int): Successes since the last failure.
        failure_count (int): Failures since the last success.
        last_outcome_time (float | None): Monotonic clock reading when the last request finished.
        last_outcome_success (bool): How the last request ended.
        total_requests (int): Requests this group has completed.
        backed_off_at (float | None): Monotonic clock reading when the interval was last increased.
    """

    ewma_latency: float = 0.0
    ewma_alpha: float = 0.3
    success_count: int = 0
    failure_count: int = 0
    last_outcome_time: float | None = None
    last_outcome_success: bool = True
    total_requests: int = 0
    backed_off_at: float | None = None

    def update_latency(self, latency: float):
        "The first sample seeds the average: smoothed against 0.0 it would come out a fraction of itself."
        if self.total_requests == 0:
            self.ewma_latency = latency
        else:
            self.ewma_latency = (self.ewma_alpha * latency) + ((1 - self.ewma_alpha) * self.ewma_latency)

    def record_success(self, latency: float):
        "Extend the success streak and end the failure one."
        self.update_latency(latency)
        self.success_count += 1
        self.failure_count = 0
        self.last_outcome_success = True
        self.last_outcome_time = monotonic()
        self.total_requests += 1

    def record_failure(self, latency: float | None = None):
        "Extend the failure streak and end the success one. Latency is unknown when nothing came back."
        if latency is not None:
            self.update_latency(latency)

        self.failure_count += 1
        self.success_count = 0
        self.last_outcome_success = False
        self.last_outcome_time = monotonic()
        self.total_requests += 1

    def record_outdated(self, latency: float):
        "Count a request sent at a pace the group has since left. The streaks belong to the new one."
        self.update_latency(latency)
        self.total_requests += 1

    def is_outdated(self, started_at: float) -> bool:
        "Whether a request was sent before the interval was last increased."
        # a tie counts as before: the clock ticks every ~15.6ms on Windows with Python < 3.13, so
        # requests in flight can share a reading with the failure
        return self.backed_off_at is not None and started_at <= self.backed_off_at


@dataclass(slots=True)
class RequestOutcome:
    """How one request ended, as the rate limiter sees it.

    Attributes:
        group_key (Hashable): Group the request was paced by.
        started_at (float): Monotonic clock reading when the request was sent.
        latency (float): Seconds from dispatch to the response or the failure.
        retry_after (float | None): Seconds the server asked for, when it sent a ``Retry-After``.
        status_code (int | None): Status of the response, absent when none arrived.
        exception_type (type[BaseException] | None): What the request raised, if anything.
    """

    group_key: Hashable
    started_at: float
    latency: float
    retry_after: float | None = None
    status_code: int | None = None
    exception_type: type[BaseException] | None = None


class AdaptiveStrategy:
    """Picks a group's interval from how the last requests went, on the AIMD rule.

    Backing off is multiplicative and immediate, recovering is additive and slow: pushback costs
    one failure, capacity is probed a step at a time. Requests already in flight when the interval
    went up were sent at the old pace, so what they end with does not move it again: a burst of
    failures counts once. The EWMA latency is tracked alongside and does not enter the decision.

    Args:
        min_interval (float): Floor for the interval, in seconds.
        max_interval (float): Ceiling for the interval, in seconds.
        increase_factor (float): The interval is multiplied by this on a failure.
        decrease_step (float): Seconds taken off after a run of successes.
        success_threshold (int): How many successes in a row it takes to step down.
        ewma_alpha (float): Weight of the newest latency sample (0 < alpha <= 1).
        trigger_statuses (tuple[int, ...]): Statuses that count as pushback.
        trigger_exceptions (tuple[type[BaseException], ...]): Exceptions that count as pushback.
        respect_retry_after (bool): Let a ``Retry-After`` header pause the group.
        max_retry_after (float): Ceiling for that pause, in seconds.
    """

    def __init__(
        self,
        *,
        min_interval: float = 0.001,
        max_interval: float = 5.0,
        increase_factor: float = 2.0,
        decrease_step: float = 0.01,
        success_threshold: int = 5,
        ewma_alpha: float = 0.3,
        trigger_statuses: tuple[int, ...] = (429, 500, 502, 503, 504, 522, 524, 408),
        trigger_exceptions: tuple[type[BaseException], ...] = (TransportTimeout, ConnectionFailed),
        respect_retry_after: bool = True,
        max_retry_after: float = 600.0,
    ):
        self.min_interval = min_interval
        self.max_interval = max_interval
        self.increase_factor = increase_factor
        self.decrease_step = decrease_step
        self.success_threshold = success_threshold
        self.ewma_alpha = ewma_alpha
        self.trigger_statuses = set(trigger_statuses)
        self.trigger_exceptions = trigger_exceptions
        self.respect_retry_after = respect_retry_after
        self.max_retry_after = max_retry_after
        self._metrics: dict[Hashable, AdaptiveMetrics] = {}

    def get_or_create_metrics(self, group_key: Hashable) -> AdaptiveMetrics:
        if group_key not in self._metrics:
            self._metrics[group_key] = AdaptiveMetrics(ewma_alpha=self.ewma_alpha)

        return self._metrics[group_key]

    def calculate_interval(self, group_key: Hashable, current_interval: float, outcome: RequestOutcome) -> float:
        """Fold one outcome into the group's history and return the interval to use next.

        - a request sent before the last increase leaves the interval alone
        - a failure multiplies the interval by ``increase_factor``
        - ``success_threshold`` successes in a row take ``decrease_step`` off it

        Returns:
            float: The new interval in seconds, clamped between ``min_interval`` and ``max_interval``.
        """
        metrics = self.get_or_create_metrics(group_key)
        if metrics.is_outdated(outcome.started_at):
            metrics.record_outdated(outcome.latency)
            return current_interval

        success = not self._is_adaptive_failure(outcome.status_code, outcome.exception_type)

        if success:
            metrics.record_success(outcome.latency)
        else:
            metrics.record_failure(outcome.latency)

        if not success:
            new_interval = current_interval * self.increase_factor
            metrics.backed_off_at = outcome.started_at + outcome.latency
            logger.info(
                "Adaptive rate limit: failure for group %r, increasing interval %.4f -> %.4f "
                "(status=%s, latency=%.4f, failure_count=%d)",
                group_key,
                current_interval,
                new_interval,
                outcome.status_code or "exception",
                outcome.latency,
                metrics.failure_count,
            )
        elif metrics.success_count >= self.success_threshold:
            new_interval = current_interval - self.decrease_step
            logger.debug(
                "Adaptive rate limit: sustained success for group %r, decreasing interval %.4f -> %.4f "
                "(latency=%.4f, success_count=%d)",
                group_key,
                current_interval,
                new_interval,
                outcome.latency,
                metrics.success_count,
            )
        else:
            new_interval = current_interval

        return max(self.min_interval, min(self.max_interval, new_interval))

    def calculate_pause(self, outcome: RequestOutcome) -> float:
        "Seconds the server asked the group to stay silent for, capped at ``max_retry_after``; 0 for none."
        if not self.respect_retry_after or outcome.retry_after is None:
            return 0.0

        if not self._is_adaptive_failure(outcome.status_code, outcome.exception_type):
            return 0.0

        return min(self.max_retry_after, outcome.retry_after)

    def reset_metrics(self, group_key: Hashable):
        "Forget a group's history once the group itself is gone."
        self._metrics.pop(group_key, None)

    def _is_adaptive_failure(self, status_code: int | None, exception_type: type[BaseException] | None) -> bool:
        "Whether this outcome reads as the server pushing back rather than as an ordinary failure."
        if status_code and status_code in self.trigger_statuses:
            return True

        if exception_type and any(issubclass(exception_type, exc_type) for exc_type in self.trigger_exceptions):
            return True

        return False


def default_group_by_factory(default_interval: float) -> GroupBy:
    "Group requests by hostname, every group at the same interval and the configured ceiling."

    def _group_by(request: Request) -> GroupPolicy:
        return GroupPolicy(key=URL(request.url).host or "unknown", interval=default_interval)

    return _group_by


class Handoffs:
    """Bound the number of tasks passing attempts to the scheduler.

    A ready group waits in insertion order and has a priority key in the heap.
    Every eighth grant from this backlog goes to the oldest ready group.
    """

    _OLDEST_EVERY = 8

    def __init__(self, limit: int, drop: Callable[[Attempt], None] = Attempt.release_permit):
        self.drop = drop
        self.limit = limit
        self.busy = self.peak = 0
        self.waiting: OrderedDict[int, RequestGroup] = OrderedDict()
        self.grants = 0
        self.heap: list[tuple[float, int]] = []
        self.turn = 0
        self.closed = False

    def request(self, group: "RequestGroup", priority: float):
        if self.closed:
            return
        if self.busy < self.limit:
            self._start(group)
            return
        if group.position is None:
            self.turn += 1
            turn = self.turn
            self.waiting[turn] = group
        else:
            previous, turn = group.position
            if previous == priority:
                return
        # A new or cancelled head changes the priority, not the age of a waiting group.
        group.position = priority, turn
        heapq.heappush(self.heap, group.position)
        self._compact()

    def withdraw(self, group: "RequestGroup"):
        if group.position is not None:
            self.waiting.pop(group.position[1], None)
            group.position = None
            self._compact()

    def _compact(self):
        # Stale keys contain no group, request or result.
        if len(self.heap) > 2 * len(self.waiting):
            self.heap = [g.position for g in self.waiting.values() if g.position is not None]
            heapq.heapify(self.heap)

    def _start(self, group: "RequestGroup") -> bool:
        self.busy += 1
        self.peak = max(self.peak, self.busy)
        started = False
        try:
            started = group.launch()
            return started
        finally:
            if not started:
                self.busy -= 1

    def release(self):
        self.busy -= 1
        while self.waiting and self.busy < self.limit:
            if self.grants == self._OLDEST_EVERY - 1:
                _, group = self.waiting.popitem(last=False)
            else:
                entry = heapq.heappop(self.heap)
                group = self.waiting.get(entry[1])
                if group is None or group.position != entry:
                    continue
                del self.waiting[entry[1]]
            group.position = None
            if self._start(group):
                self.grants = (self.grants + 1) % self._OLDEST_EVERY
        self._compact()

    def close(self):
        self.closed = True
        self.waiting.clear()
        self.heap.clear()


class RequestGroup:
    """One rate-limited stream of requests, woken by a timer or a permit release.

    Waiting attempts stay in priority order until the group can send. At most
    one task per group can be handing an attempt to the scheduler or waiting
    for its dispatch. Idle groups keep a cleanup timer and no tasks.
    """

    __slots__ = (
        "_admitted",
        "_admitting",
        "_cleanup_timeout",
        "_context",
        "_deferred",
        "_error_collector",
        "_last_dispatch",
        "_loop",
        "_next",
        "_on_finished",
        "_paused_until",
        "_queue",
        "_schedule",
        "_stopping",
        "_timer",
        "_window",
        "concurrency",
        "initial_interval",
        "interval",
        "key",
        "listening",
        "position",
    )

    def __init__(
        self,
        key: Hashable,
        interval: float,
        cleanup_timeout: float,
        schedule: Callable[[Attempt], Awaitable[Any]],
        on_finished: Callable[[Hashable, "RequestGroup"], None],
        error_collector: ErrorCollector | None = None,
        concurrency: int = 0,
        window: Handoffs | None = None,
    ):
        self.position: tuple[float, int] | None = None
        self._window = window or Handoffs(1)
        self.key = key
        self.concurrency = concurrency
        self._schedule = schedule
        self._on_finished = on_finished
        self._error_collector = ErrorCollector() if error_collector is None else error_collector
        self._timer: asyncio.Handle | None = None
        self._admitting: asyncio.Task[bool] | None = None
        self._deferred: list[Attempt] = []
        self._queue = ReadyQueue()
        self._paused_until = self._next = self._last_dispatch = 0.0
        self._stopping = self.listening = False
        self._admitted: dict[int, Attempt] = {}
        self.initial_interval = self.interval = interval
        self._cleanup_timeout = cleanup_timeout

    def set_interval(self, interval: float):
        "Apply the new interval to future dispatches, preserving any outstanding deadline."
        self.interval = interval
        if self._last_dispatch and self._last_dispatch + interval > self._next:
            self._next = self._last_dispatch + interval
            if self._next > monotonic():
                self._window.withdraw(self)
                self._wake()

    @property
    def in_flight(self) -> int:
        return len(self._admitted)

    @property
    def active(self) -> bool:
        return bool(self._queue or self._admitted or self._admitting or self._deferred)

    @property
    def paused(self) -> bool:
        return monotonic() < self._paused_until

    @property
    def blocked(self) -> bool:
        # Feedback can move the next start even after admission to the HTTP FIFO.
        return monotonic() < max(self._paused_until, self._next)

    def pause(self, seconds: float):
        self._window.withdraw(self)
        self._paused_until = max(self._paused_until, monotonic() + seconds)
        self._wake()

    def defer(self, attempt: Attempt):
        # Only higher priority scheduled work can pass a deferred head. The
        # global queue consequently returns these attempts in reverse order.
        self._deferred.append(attempt)

    def put(self, attempt: Attempt):
        if self._deferred and self._deferred[-1] is attempt:
            self._deferred.pop()
        self._queue.put(attempt, self._discard)
        self._wake()

    def _discard(self, attempt: Attempt):
        self._queue.discard(attempt)
        self._wake()

    @property
    def _before(self) -> Attempt | None:
        return self._deferred[-1] if self._deferred else None

    def take_back(self, attempt: Attempt):
        self.put(attempt)
        attempt.release_permit()

    def start_listening(self):
        if not self.listening:
            self.listening = True
            self._loop = asyncio.get_running_loop()
            self._context = copy_context()
            self._wake()

    def _wake(self):
        if not self.listening or self._admitting is not None:
            return
        if self.position is not None:
            # A release can be queued ahead of the next tick. Refresh both
            # promotion and withdrawal synchronously, keeping the group's age.
            if (head := self._queue.peek(before=self._before)) is not None:
                self._window.request(self, head.priority)
                return
            self._window.withdraw(self)
        if self._timer is not None:
            self._timer.cancel()
        self._timer = self._loop.call_soon(self._tick, context=self._context)

    def _tick(self):
        self._timer = None
        if not self.listening or self._admitting is not None:
            return
        wait = max(self._next, self._paused_until) - monotonic()
        if not self.active:
            if self._stopping:
                self._retire()
            else:
                self._admitted.clear()
                self._queue = ReadyQueue()
                deadline = self._loop.time() + max(self._cleanup_timeout, self.interval * 2, wait)
                self._timer = self._loop.call_at(deadline, self._retire, deadline, context=self._context)
        elif self.concurrency and self.in_flight >= self.concurrency:
            # Leave every waiting attempt in the priority queue until release.
            return
        elif (head := self._queue.peek(before=self._before)) is not None:
            if wait > 0:
                self._timer = self._loop.call_later(wait, self._tick, context=self._context)
            else:
                self._window.request(self, head.priority)

    def launch(self) -> bool:
        attempt = self._queue.pop(before=self._before)
        if attempt is None:
            return False
        # A synchronous response can adjust the interval before the done
        # callback runs, even before create_task returns with eager execution.
        interval = self.interval
        coro = self._admit(attempt)
        try:
            self._admitting = self._context.copy().run(self._loop.create_task, coro)
        except BaseException as exc:
            coro.close()
            self._failed(attempt, exc)
            self._wake()
            if isinstance(exc, (KeyboardInterrupt, SystemExit, GeneratorExit)):
                raise
            return False
        self._admitting.add_done_callback(partial(self._done, attempt, interval), context=self._context)
        return True

    def _failed(self, attempt: Attempt, exc: BaseException):
        if attempt.ticket is not None:
            attempt.ticket.fail(exc)
        self._window.drop(attempt)
        attempt.release_permit()
        logger.error("Rate limiter scheduler failed for %r", self.key, exc_info=exc)
        self._error_collector.record("rate_limiter", exc)

    async def _admit(self, attempt: Attempt) -> bool:
        if attempt.cancelled or self._window.closed:
            self._window.drop(attempt)
            return False
        if self.blocked:
            self.put(attempt)
            return False
        self._admitted[attempt.seq] = attempt
        attempt.permit_release = partial(self._release_permit, attempt)
        return await self._schedule(attempt) is not False

    def _release_permit(self, attempt: Attempt):
        self._admitted.pop(attempt.seq, None)
        self._wake()

    def _done(self, attempt: Attempt, interval: float, task: asyncio.Task[bool]):
        self._admitting = None
        self._window.release()
        if task.cancelled():
            if attempt.ticket is not None:
                attempt.ticket.cancel()
            self._window.drop(attempt)
            attempt.release_permit()
        else:
            error = task.exception()
            if error is not None:
                self._failed(attempt, error)
            # Even a failed scheduler may already have sent the request.
            if error is not None or task.result():
                self._last_dispatch = monotonic()
                self._next = self._last_dispatch + max(interval, self.interval)
        self._wake()

    def _retire(self, deadline: float = 0.0):
        self._timer = None
        # asyncio can fire timers one clock tick early. Keep the original deadline
        # so a coarse clock cannot shorten the idle period or start it over.
        if not self._stopping and self._loop.time() < deadline:
            self._timer = self._loop.call_at(deadline, self._retire, deadline, context=self._context)
            return
        if self.active or (not self._stopping and monotonic() < max(self._next, self._paused_until)):
            self._wake()
            return
        self.listening = False
        self._on_finished(self.key, self)

    def stop(self):
        self._stopping = True
        self._wake()

    def cancel(self) -> asyncio.Task[bool] | None:
        self.listening = False
        self._window.withdraw(self)
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._queue.clear(self._window.drop)
        self._deferred.clear()
        if self._admitting is not None:
            self._admitting.cancel()
        for attempt in tuple(self._admitted.values()):
            attempt.release_permit()
        return self._admitting

    async def close(self):
        if (task := self.cancel()) is not None:
            await asyncio.wait((task,))


class RateLimitManager:
    """Paces requests by group, creating and retiring the groups as traffic comes and goes.

    A group is made the first time its key is seen and disappears once it has been idle for
    ``cleanup_timeout``. With rate limiting off, requests go straight to the scheduler, separated
    only by ``default_interval`` if one is set.

    Args:
        config (RateLimitConfig): Grouping function, intervals and the adaptive settings.
        retry_config (RequestRetryConfig): Read for its triggers when
            ``adaptive.inherit_retry_triggers`` is on, and for ``max_retry_after``.
        schedule (Callable[[Attempt], Awaitable[Any]]): Hands an attempt to the scheduler.
        error_collector (ErrorCollector | None): Records failed admissions.
        group_by (GroupBy | None): Maps a request to its group key, that group's interval and its
            concurrency ceiling; ``None`` groups by hostname at ``config.default_interval``.
        handoff_limit (int): Maximum concurrent admissions across all groups.
        drop (Callable[[Attempt], None]): Release the admission slot of a discarded attempt.
    """

    def __init__(
        self,
        config: RateLimitConfig,
        retry_config: RequestRetryConfig,
        schedule: Callable[[Attempt], Awaitable[Any]],
        error_collector: ErrorCollector | None = None,
        group_by: GroupBy | None = None,
        handoff_limit: int = 1,
        drop: Callable[[Attempt], None] = Attempt.release_permit,
    ):
        self._window = Handoffs(handoff_limit, drop)
        self._schedule = schedule
        self._error_collector = ErrorCollector() if error_collector is None else error_collector
        self._group_by = group_by if group_by is not None else default_group_by_factory(config.default_interval)
        self._default_interval = config.default_interval
        self._next_global = 0.0
        self._cleanup_timeout = config.cleanup_timeout
        self._group_concurrency = config.group_concurrency
        self._groups: dict[Hashable, RequestGroup] = {}
        self._enabled = config.per_group
        self._fixed_pause_cap = retry_config.max_retry_after if config.respect_retry_after else 0.0
        self._stopped = False

        self._adaptive_strategy: AdaptiveStrategy | None = None
        if config.per_group and config.adaptive:
            trigger_statuses = config.adaptive.custom_trigger_statuses
            trigger_exceptions = config.adaptive.custom_trigger_exceptions

            if config.adaptive.inherit_retry_triggers:
                trigger_statuses = tuple(set(trigger_statuses) | set(retry_config.statuses))
                trigger_exceptions = tuple(set(trigger_exceptions) | set(retry_config.exceptions))

            self._adaptive_strategy = AdaptiveStrategy(
                min_interval=config.adaptive.min_interval,
                max_interval=config.adaptive.max_interval,
                increase_factor=config.adaptive.increase_factor,
                decrease_step=config.adaptive.decrease_step,
                success_threshold=config.adaptive.success_threshold,
                ewma_alpha=config.adaptive.ewma_alpha,
                trigger_statuses=trigger_statuses,
                trigger_exceptions=trigger_exceptions,
                respect_retry_after=config.adaptive.respect_retry_after,
                max_retry_after=retry_config.max_retry_after,
            )

        if config.per_group:
            self._handle = self._handle_with_group
            logger.info(
                "Rate limiting per group: grouping=%s, default_interval=%0.10g, cleanup_timeout=%0.10g, "
                "group_concurrency=%s",
                "custom" if group_by is not None else "by hostname",
                self._default_interval,
                self._cleanup_timeout,
                self._group_concurrency or "unlimited",
            )
        else:
            self._handle = self._handle_without_group
            if self._default_interval > 0:
                logger.info(
                    "Rate limiting across the run: default_interval=%0.10g",
                    self._default_interval,
                )

        if config.adaptive and self._adaptive_strategy:
            logger.info(
                "Adaptive rate limiting enabled: min_interval=%.3f, max_interval=%.3f, "
                "increase_factor=%.2f, decrease_step=%.3f, success_threshold=%d, ewma_alpha=%.2f",
                config.adaptive.min_interval,
                config.adaptive.max_interval,
                config.adaptive.increase_factor,
                config.adaptive.decrease_step,
                config.adaptive.success_threshold,
                config.adaptive.ewma_alpha,
            )
            logger.info(
                "Adaptive rate limiting triggers (inherit_retry_triggers=%s): statuses=%s; exceptions=%s",
                config.adaptive.inherit_retry_triggers,
                ",".join(map(str, sorted(self._adaptive_strategy.trigger_statuses))),
                ",".join(exc.__module__ + "." + exc.__qualname__ for exc in self._adaptive_strategy.trigger_exceptions),
            )

    @property
    def adaptive_strategy(self) -> AdaptiveStrategy | None:
        return self._adaptive_strategy

    @property
    def active(self) -> bool:
        "Whether any group still has work queued."
        return any(group.active for group in self._groups.values())

    def __call__(self, attempt: Attempt) -> Awaitable[None]:
        "Route an attempt to its group, or straight to the scheduler when grouping is off."
        return self._handle(attempt)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        try:
            await self.shutdown()
        finally:
            await self.close()

    async def shutdown(self) -> bool:
        """Retire each group once its remaining work finishes.

        Returns:
            bool: ``True`` from the call that stopped it, ``False`` from every later one.
        """
        if not self._stopped:
            if groups := self._groups.values():
                logger.info(
                    "Rate limiter: shutting down %d active group(s): %s",
                    len(groups),
                    ",".join(str(group.key) for group in groups),
                )
                for group in groups:
                    group.stop()

            self._stopped = True
            return True

        return not self._stopped

    async def close(self):
        "Cancel outstanding admissions and drop all queued work."
        self._window.close()
        # Disarm every group before the first await. Even cancellation during
        # shutdown must leave no producer able to refill the pending FIFO.
        tasks = [task for group in self._groups.values() if (task := group.cancel()) is not None]
        self._groups.clear()
        if tasks:
            # Run the registered completion callbacks even for tasks that
            # finished eagerly. They return capacity and record errors.
            await asyncio.wait(tasks)

    def paced(self, attempt: Attempt) -> bool:
        if not self._enabled:
            return self._default_interval > 0
        return self._adaptive_strategy is not None or self._groups[attempt.group_key].interval > 0

    def blocked(self, attempt: Attempt) -> bool:
        "Whether a pause or increased interval now prevents dispatch."
        group = self._groups.get(attempt.group_key)
        return group is not None and group.blocked

    def find_reroute(self, attempt: Attempt, request: Request) -> GroupPolicy | RecaderoError | None:
        """Check the request built for an attempt against the group that let the attempt through.

        Returns:
            GroupPolicy | RecaderoError | None: The policy of the other group it belongs to, or what
                ``group_by`` failed with; ``None`` when the attempt can go on.
        """
        if not self._enabled:
            return None

        try:
            policy = self._resolve_policy(request)
        except RecaderoError as exc:
            return exc

        return None if policy.key == attempt.group_key else policy

    def defer(self, attempt: Attempt):
        if self._enabled:
            self._groups[attempt.group_key].defer(attempt)

    def take_back(self, attempt: Attempt):
        "Return an attempt to its group, which is not retired while it has one in flight."
        self._groups[attempt.group_key].take_back(attempt)

    def pause_group(self, outcome: RequestOutcome):
        """Apply the server's deadline independently of reading the response body."""
        group = self._groups.get(outcome.group_key)
        if group is None:
            return

        if self._adaptive_strategy is None:
            pause = min(self._fixed_pause_cap, outcome.retry_after or 0.0)
        else:
            pause = self._adaptive_strategy.calculate_pause(outcome)
        if pause > 0:
            if not group.paused:
                logger.info(
                    "Pausing group %r for %.4f seconds (status=%s)", outcome.group_key, pause, outcome.status_code
                )
            group.pause(pause)

    def on_request_outcome(self, outcome: RequestOutcome):
        "Retune the group this request belongs to. A group already retired is left alone."
        if outcome.retry_after:
            self.pause_group(outcome)
        if self._adaptive_strategy is None:
            return
        group = self._groups.get(outcome.group_key)
        if group is None:
            return

        new_interval = self._adaptive_strategy.calculate_interval(
            group_key=outcome.group_key,
            current_interval=group.interval,
            outcome=outcome,
        )
        if new_interval != group.interval:
            group.set_interval(new_interval)

    def _resolve_policy(self, request: Request) -> GroupPolicy:
        "Call group_by and validate its result."
        try:
            policy = self._group_by(request)
        except Exception as exc:
            raise RecaderoError(f"group_by failed for {request.method} {request.url}") from exc

        if not isinstance(policy, GroupPolicy):
            raise RecaderoError(f"group_by must return a GroupPolicy, got {policy!r}")

        try:
            hash(policy.key)
        except TypeError as exc:
            raise RecaderoError(f"group_by returned an unhashable key {policy.key!r}") from exc

        # bool is an int subclass
        interval = policy.interval
        if (
            isinstance(interval, bool)
            or not isinstance(interval, int | float)
            or not isfinite(interval)
            or interval < 0
        ):
            raise RecaderoError(f"group_by returned an invalid interval {interval!r} for group {policy.key!r}")

        concurrency = policy.concurrency
        if concurrency is not None and (
            isinstance(concurrency, bool) or not isinstance(concurrency, int) or concurrency < 0
        ):
            raise RecaderoError(
                f"group_by returned an invalid concurrency {concurrency!r} for group {policy.key!r}",
            )

        return policy

    def _policy_for(self, attempt: Attempt) -> GroupPolicy:
        # not resolved twice: a hook that failed once could answer the next time, and hide the failure
        policy, attempt.reroute = attempt.reroute, None
        if isinstance(policy, RecaderoError):
            raise policy
        if policy is not None:
            return policy
        if attempt.ticket is None:
            return self._resolve_policy(attempt.request)
        return attempt.ticket.context.copy().run(self._resolve_policy, attempt.request)

    async def _handle_with_group(self, attempt: Attempt):
        try:
            policy = self._policy_for(attempt)
        except BaseException:
            self._window.drop(attempt)
            raise

        group_key, interval = policy.key, policy.interval
        concurrency = self._group_concurrency if policy.concurrency is None else policy.concurrency

        group = self._groups.get(group_key)
        if group is None or not group.listening:
            group = self._groups[group_key] = self._create_group(group_key, interval, concurrency)
            logger.debug(
                "Created rate limit group %r: interval=%0.10g, cleanup_timeout=%0.10g, concurrency=%d",
                group_key,
                interval,
                self._cleanup_timeout,
                concurrency,
            )
        else:
            if interval != group.initial_interval:
                logger.warning(
                    "Rate limit group %r runs with interval=%s; the %s from group_by applies "
                    "only to a group created later",
                    group_key,
                    group.initial_interval,
                    interval,
                )
            if concurrency != group.concurrency:
                # resizing it under the requests already counted against it would let the group
                # exceed both the old ceiling and the new one
                logger.warning(
                    "Rate limit group %r runs with concurrency=%d; the %d from group_by applies "
                    "only to a group created later",
                    group_key,
                    group.concurrency,
                    concurrency,
                )

            logger.debug("Queueing request to existing group %r (interval=%0.3fs)", group_key, group.interval)

        attempt.group_key = group_key
        attempt.policy = policy
        group.put(attempt)
        # Neither queue blocks when a large ready backlog feeds an unbounded group queue.
        await asyncio.sleep(0)

    @property
    def global_delay(self) -> float:
        return max(0.0, self._next_global - monotonic()) if self._next_global else 0.0

    async def _handle_without_group(self, attempt: Attempt):
        if delay := self.global_delay:
            await asyncio.sleep(delay)
        admitted = await self._schedule(attempt)
        if admitted is not False and self._default_interval:
            self._next_global = monotonic() + self._default_interval

    def _create_group(self, key: Hashable, interval: float, concurrency: int) -> RequestGroup:
        group = RequestGroup(
            key=key,
            interval=interval,
            cleanup_timeout=self._cleanup_timeout,
            schedule=self._schedule,
            on_finished=self._on_group_finished,
            error_collector=self._error_collector,
            concurrency=concurrency,
            window=self._window,
        )
        group.start_listening()
        return group

    def _on_group_finished(self, key: Hashable, group: RequestGroup):
        current = self._groups.get(key)
        if current is group:
            self._groups.pop(key, None)

            if self._adaptive_strategy:
                self._adaptive_strategy.reset_metrics(key)

            logger.debug("Rate limit group %r finished and removed (idle timeout or shutdown)", key)
