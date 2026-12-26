import asyncio
from contextlib import asynccontextmanager
from time import monotonic
from typing import Any, AsyncIterator, Awaitable, Callable

import pytest

from aioscraper.config import (
    AdaptiveRateLimitConfig,
    Config,
    RateLimitConfig,
    RequestRetryConfig,
    SchedulerConfig,
    SessionConfig,
)
from aioscraper.core.request_manager import RequestManager
from aioscraper.core.session import BaseRequestContextManager, BaseSession
from aioscraper.core.stats import RunStats
from aioscraper.exceptions import HTTPException
from aioscraper.holders import MiddlewareHolder
from aioscraper.types import Request, RequestHandler, Response, ScheduleRequest
from aioscraper.types.session import Attempt
from tests.helpers import wait_and_settle, wait_for
from tests.mocks import MockAIOScraper, MockResponse, make_response

# never over within a test: whatever is sent under it was let through
FOREVER = "60"
API = "https://api.test.com"
NO_RETRIES = RequestRetryConfig(enabled=False)

MiddlewareBody = Callable[[RequestHandler, Request], Awaitable[Response | None]]


class _PushbackContextManager(BaseRequestContextManager):
    def __init__(self, request: Request, session: "PushbackSession"):
        super().__init__(request)
        self._session = session

    async def __aenter__(self) -> Response:
        url = self._request.url
        self._session.sent.append((url, monotonic()))
        retry_after = self._session.pushback.pop(url, None)
        if retry_after is None:
            return make_response(url=url, method=self._request.method, headers={})

        await self._session.gates.setdefault(url, asyncio.Event()).wait()
        self._session.pushed_back_at = monotonic()
        return make_response(url=url, method=self._request.method, status=429, headers={"Retry-After": retry_after})


class PushbackSession(BaseSession):
    "Answers the URLs in ``pushback`` with one 429 each, once the test opens their gate, and the rest at once."

    def __init__(self, **pushback: str):
        self.pushback = {f"{API}/{path}": retry_after for path, retry_after in pushback.items()}
        self.gates: dict[str, asyncio.Event] = {}
        self.sent: list[tuple[str, float]] = []
        self.pushed_back_at = 0.0
        self.closed = False

    @property
    def paths(self) -> list[str]:
        return [url.rsplit("/", 1)[-1] for url, _ in self.sent]

    def make_request(self, request: Request) -> BaseRequestContextManager:
        return _PushbackContextManager(request, self)

    def answer(self, path: str):
        self.gates.setdefault(f"{API}/{path}", asyncio.Event()).set()

    async def _close_client(self):
        self.closed = True


def _manager(
    session: PushbackSession,
    *middlewares: Any,
    concurrent_requests: int = 1,
    group_concurrency: int = 0,
    stats: RunStats | None = None,
    retry: RequestRetryConfig = NO_RETRIES,
) -> RequestManager:
    holder = MiddlewareHolder()
    for middleware in middlewares:
        holder(lambda middleware=middleware: middleware)

    manager = RequestManager(
        scheduler_config=SchedulerConfig(
            concurrent_requests=concurrent_requests,
            pending_requests=1,
            ready_queue_max_size=100,
        ),
        rate_limit_config=RateLimitConfig(
            per_group=True,
            group_concurrency=group_concurrency,
            # whatever the retry policy of the test makes of it
            adaptive=AdaptiveRateLimitConfig(custom_trigger_statuses=(429,)),
        ),
        retry_config=retry,
        shutdown_check_interval=0.01,
        sessionmaker=lambda: session,
        dependencies={},
        middleware_holder=holder,
        stats=stats,
    )
    manager.start_listening()
    return manager


async def _send(manager: RequestManager, path: str, *, priority: int = 0):
    await manager.sender(Request(f"{API}/{path}", priority=priority))


async def test_a_pause_reaches_attempts_already_handed_to_the_scheduler():
    """One attempt waits in the scheduler for a slot and one for a place in it; neither may go out."""
    session = PushbackSession(first=FOREVER)
    entered: list[str] = []

    async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
        entered.append(request.url.rsplit("/", 1)[-1])
        return await call_next(request)

    manager = _manager(session, middleware)
    await _send(manager, "first")
    await wait_for(lambda: session.paths == ["first"])
    for i in range(4):
        await _send(manager, f"next-{i}")

    await wait_for(lambda: manager._scheduler.pending_count == 1)
    session.answer("first")

    group = manager._rate_limiter_manager._groups["api.test.com"]
    await wait_and_settle(lambda: len(manager._scheduler) == 0 and group._queue.qsize() == 4)

    assert session.paths == ["first"]
    # held before their middlewares, which have nothing to do for them yet
    assert entered == ["first"]
    assert group.in_flight == 0
    # held back, they count against the admission limit again
    assert manager._pending_slots.count == 4

    # the only scheduler slot is free for everyone else
    await manager.sender(Request("https://other.test.com/other"))
    await wait_for(lambda: session.paths == ["first", "other"])

    await asyncio.wait_for(manager.close(), timeout=2.0)
    assert session.paths == ["first", "other"]


@pytest.mark.parametrize("group_concurrency", [0, 2])
async def test_held_attempts_are_sent_once_and_in_order_after_the_pause(group_concurrency: int):
    session = PushbackSession(first="0.2")
    stats = RunStats()
    manager = _manager(session, group_concurrency=group_concurrency, stats=stats)
    await _send(manager, "first")
    await wait_for(lambda: session.paths == ["first"])

    # the least urgent one gets into the scheduler ahead of the others
    await _send(manager, "last", priority=3)
    await wait_for(lambda: manager._scheduler.pending_count == 1)
    for path, priority in (("urgent-1", 1), ("middle", 2), ("urgent-2", 1)):
        await _send(manager, path, priority=priority)

    group = manager._rate_limiter_manager._groups["api.test.com"]
    session.answer("first")
    await asyncio.wait_for(manager.wait(), timeout=5.0)

    assert session.paths == ["first", "urgent-1", "urgent-2", "middle", "last"]
    # the timers and the clock may disagree by a tick
    assert session.sent[1][1] - session.pushed_back_at >= 0.18
    assert (stats.requests_started, stats.requests_succeeded, stats.requests_failed) == (5, 4, 1)
    assert group.in_flight == 0
    assert group._permits is None or group._permits._value == group_concurrency
    assert manager._pending_slots.count == 0
    await manager.close()


async def _hold_inside_a_middleware(
    body: MiddlewareBody,
    retry_after: str,
    *,
    stats: RunStats | None = None,
    retry: RequestRetryConfig = NO_RETRIES,
    errback: Callable[..., Awaitable[Any]] | None = None,
):
    "Pause the group while the second attempt is inside a middleware, then let that middleware go on to ``body``."
    session = PushbackSession(first=retry_after)
    inside, resume = asyncio.Event(), asyncio.Event()

    async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
        if request.url.endswith("/first"):
            return await call_next(request)

        inside.set()
        await resume.wait()
        return await body(call_next, request)

    manager = _manager(session, middleware, concurrent_requests=2, group_concurrency=2, stats=stats, retry=retry)
    await _send(manager, "first")
    await manager.sender(Request(f"{API}/second", errback=errback))
    await asyncio.wait_for(inside.wait(), timeout=2.0)
    group = manager._rate_limiter_manager._groups["api.test.com"]
    session.answer("first")
    await wait_for(lambda: group.paused)
    resume.set()
    return session, manager, group


async def _close(manager: RequestManager, session: PushbackSession):
    "Close the manager, which has to get as far as the session, with nothing left in flight or counted."
    groups = tuple(manager._rate_limiter_manager._groups.values())
    await asyncio.wait_for(manager.close(), timeout=2.0)

    assert manager._scheduler.closed
    assert len(manager._scheduler) == 0
    assert session.closed
    for group in groups:
        assert group.in_flight == 0
        assert group._permits is None or group._permits._value == group.concurrency


async def _plain(call_next: RequestHandler, request: Request) -> Response | None:
    return await call_next(request)


async def _swallowing(call_next: RequestHandler, request: Request) -> Response | None:
    try:
        return await call_next(request)
    except BaseException:
        return make_response(b"fallback")


async def _in_a_task_group(call_next: RequestHandler, request: Request) -> Response | None:
    async with asyncio.TaskGroup():
        return await call_next(request)


async def _as_a_task(call_next: RequestHandler, request: Request) -> Response | None:
    async with asyncio.TaskGroup() as tasks:
        task = tasks.create_task(_plain(call_next, request))

    return task.result()


async def _in_nested_task_groups(call_next: RequestHandler, request: Request) -> Response | None:
    async with asyncio.TaskGroup() as tasks:
        task = tasks.create_task(_as_a_task(call_next, request))

    return task.result()


HOLDING = pytest.mark.parametrize("body", [_plain, _swallowing, _in_a_task_group, _as_a_task, _in_nested_task_groups])


@HOLDING
async def test_a_pause_reaches_an_attempt_inside_a_middleware(body: MiddlewareBody):
    session, manager, group = await _hold_inside_a_middleware(body, FOREVER)

    await wait_and_settle(lambda: len(manager._scheduler) == 0 and group._queue.qsize() == 1)

    assert session.paths == ["first"]
    assert group.in_flight == 0
    await _close(manager, session)


@HOLDING
async def test_an_attempt_held_inside_a_middleware_is_sent_and_counted_once(body: MiddlewareBody):
    stats = RunStats()
    session, manager, _ = await _hold_inside_a_middleware(body, "0.2", stats=stats)

    await asyncio.wait_for(manager.wait(), timeout=5.0)

    assert session.paths == ["first", "second"]
    assert (stats.requests_started, stats.requests_succeeded, stats.requests_failed) == (2, 1, 1)
    assert manager._pending_slots.count == 0
    await _close(manager, session)


class _CleanupError(Exception): ...


async def _failing_in_finally(call_next: RequestHandler, request: Request) -> Response | None:
    try:
        return await call_next(request)
    finally:
        raise _CleanupError


async def _failing_in_aexit(call_next: RequestHandler, request: Request) -> Response | None:
    @asynccontextmanager
    async def resource() -> AsyncIterator[None]:
        try:
            yield
        finally:
            raise _CleanupError

    async with resource():
        return await call_next(request)


async def _failing_beside_the_signal(call_next: RequestHandler, request: Request) -> Response | None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(_plain(call_next, request))
        try:
            await asyncio.Event().wait()
        finally:
            raise _CleanupError


async def _failing_beside_the_signal_nested(call_next: RequestHandler, request: Request) -> Response | None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(_plain(call_next, request))
        tasks.create_task(_failing_beside_the_signal(call_next, request))

    return None


def _leaves(exc: BaseException) -> list[type[BaseException]]:
    if isinstance(exc, BaseExceptionGroup):
        return [leaf for inner in exc.exceptions for leaf in _leaves(inner)]

    return [type(exc)]


@pytest.mark.parametrize(
    ("body", "grouped"),
    [
        (_failing_in_finally, False),
        (_failing_in_aexit, False),
        (_failing_beside_the_signal, True),
        (_failing_beside_the_signal_nested, True),
    ],
)
async def test_a_middleware_failing_as_it_unwinds_ends_the_attempt(body: MiddlewareBody, grouped: bool):
    """The failure is the outcome: it reaches the errback, and the attempt does not come back after the pause."""
    failures: list[Exception] = []

    async def errback(exc: Exception):
        failures.append(exc)

    stats = RunStats()
    session, manager, group = await _hold_inside_a_middleware(body, FOREVER, stats=stats, errback=errback)

    # with nothing taken back there is nothing to wait out the pause for
    await asyncio.wait_for(manager.wait(), timeout=2.0)

    (failure,) = failures
    assert isinstance(failure, ExceptionGroup) is grouped
    assert _leaves(failure) == [_CleanupError]
    assert session.paths == ["first"]
    assert (stats.requests_started, stats.requests_succeeded, stats.requests_failed) == (2, 0, 2)
    assert not group.active
    assert manager._pending_slots.count == 0
    await _close(manager, session)


async def test_a_middleware_failing_as_it_unwinds_is_up_to_the_retry_policy():
    runs = 0

    async def body(call_next: RequestHandler, request: Request) -> Response | None:
        nonlocal runs
        runs += 1
        return await (_failing_in_finally if runs == 1 else _plain)(call_next, request)

    stats = RunStats()
    retry = RequestRetryConfig(attempts=1, base_delay=0.01, statuses=(), exceptions=(_CleanupError,))
    session, manager, _ = await _hold_inside_a_middleware(body, "0.2", stats=stats, retry=retry)

    await asyncio.wait_for(manager.wait(), timeout=5.0)

    # once: the retry is the only thing that brought it back
    assert session.paths == ["first", "second"]
    assert (stats.requests_started, stats.requests_succeeded) == (3, 1)
    assert (stats.requests_failed, stats.requests_retried) == (1, 1)
    await _close(manager, session)


@pytest.mark.parametrize("by", ["close", "job"])
async def test_a_cancellation_as_the_middlewares_unwind_is_not_taken_for_the_pause(by: str):
    unwinding = asyncio.Event()
    canceled: list[bool] = []

    async def body(call_next: RequestHandler, request: Request) -> Response | None:
        try:
            return await call_next(request)
        finally:
            unwinding.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                canceled.append(True)
                raise

    session, manager, group = await _hold_inside_a_middleware(body, FOREVER)
    await asyncio.wait_for(unwinding.wait(), timeout=2.0)

    if by == "job":
        (job,) = manager._scheduler
        assert job._task is not None
        job._task.cancel()
        await asyncio.wait_for(manager.wait(), timeout=2.0)

    await _close(manager, session)

    assert canceled == [True]
    assert group._queue.qsize() <= group._stopping
    assert session.paths == ["first"]


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, SystemExit, asyncio.CancelledError])
async def test_an_interruption_as_the_middlewares_unwind_is_raised(interruption: type[BaseException]):
    async def body(call_next: RequestHandler, request: Request) -> Response | None:
        if not request.url.endswith("/third"):
            return await call_next(request)

        try:
            return await call_next(request)
        finally:
            raise interruption

    session, manager, group = await _hold_inside_a_middleware(body, FOREVER)
    await wait_for(lambda: group._queue.qsize() == 1)

    # called directly: raised from a task, the first two would stop the event loop of the tests
    attempt = Attempt(priority=0, request=Request(f"{API}/third"), group_key="api.test.com")
    with pytest.raises(interruption):
        await manager._send_request(attempt)

    assert group._queue.qsize() == 1
    await _close(manager, session)


class _Interruption(BaseException): ...


async def test_a_base_exception_beside_the_signal_is_raised_without_it_once_everything_is_closed():
    async def body(call_next: RequestHandler, request: Request) -> Response | None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(_plain(call_next, request))
            try:
                await asyncio.Event().wait()
            finally:
                raise _Interruption

    asyncio.get_running_loop().set_exception_handler(lambda loop, context: None)
    session, manager, group = await _hold_inside_a_middleware(body, FOREVER)
    await asyncio.wait_for(manager.wait(), timeout=2.0)

    with pytest.raises(BaseExceptionGroup) as raised:
        await asyncio.wait_for(manager.close(), timeout=2.0)

    assert _leaves(raised.value) == [_Interruption]
    assert session.closed
    assert group.in_flight == 0


async def test_a_group_without_the_signal_is_passed_on_as_it_is():
    """Its class included, which splitting a group does not keep."""

    class CustomGroup(ExceptionGroup): ...

    failures: list[Exception] = []
    raised = CustomGroup("custom", [_CleanupError()])

    async def body(call_next: RequestHandler, request: Request) -> Response | None:
        raise raised

    async def errback(exc: Exception):
        failures.append(exc)

    session, manager, _ = await _hold_inside_a_middleware(body, FOREVER, errback=errback)
    await asyncio.wait_for(manager.wait(), timeout=2.0)

    assert failures == [raised]
    await _close(manager, session)


async def test_a_held_attempt_sends_nothing_even_if_its_middleware_asks_again():
    """Once the pause is over as well: the chain is about to run again, and would send it twice."""

    async def body(call_next: RequestHandler, request: Request) -> Response | None:
        try:
            return await call_next(request)
        except BaseException:
            await wait_for(lambda: not group.paused)
            return await call_next(request)

    session, manager, group = await _hold_inside_a_middleware(body, "0.2")
    await asyncio.wait_for(manager.wait(), timeout=5.0)

    assert session.paths == ["first", "second"]
    await _close(manager, session)


async def test_an_attempt_already_sent_is_not_run_through_the_middlewares_again():
    """A middleware sending again after its own 429 would otherwise start over after every pause."""
    session = PushbackSession(first=FOREVER)
    session.answer("first")
    entered = 0

    async def resend(call_next: RequestHandler, request: Request) -> Response | None:
        nonlocal entered
        entered += 1
        try:
            return await call_next(request)
        except HTTPException:
            return await call_next(request)

    manager = _manager(session, resend)
    await _send(manager, "first")
    await asyncio.wait_for(manager.wait(), timeout=2.0)

    assert session.paths == ["first", "first"]
    assert entered == 1
    await manager.close()


async def test_a_later_retry_after_extends_the_pause():
    session = PushbackSession(first="0.1", second="0.4")
    manager = _manager(session, concurrent_requests=2)
    await _send(manager, "first")
    await _send(manager, "second")
    await wait_for(lambda: len(session.sent) == 2)
    await _send(manager, "third")

    session.answer("first")
    await wait_for(lambda: manager._rate_limiter_manager._groups["api.test.com"].paused)
    # in flight already, so the pause leaves it alone
    session.answer("second")
    await asyncio.wait_for(manager.wait(), timeout=5.0)

    assert session.paths == ["first", "second", "third"]
    assert session.sent[2][1] - session.pushed_back_at >= 0.38
    await manager.close()


def _configure(scraper: MockAIOScraper, *, retry: RequestRetryConfig):
    # the interval has the worker asleep when the 429 lands, so that the pause comes before the sentinel
    rate_limit = RateLimitConfig(per_group=True, default_interval=0.05, adaptive=AdaptiveRateLimitConfig())
    scraper.config = Config(
        session=SessionConfig(retry=retry, rate_limit=rate_limit),
        scheduler=SchedulerConfig(concurrent_requests=1),
    )


async def test_wait_does_not_sit_out_a_pause_with_nothing_left_to_send(mock_aioscraper: MockAIOScraper):
    mock_aioscraper.server.add(
        f"{API}/only",
        handler=lambda _: MockResponse(status=429, headers={"Retry-After": FOREVER}),
    )

    @mock_aioscraper
    async def scrape(schedule_request: ScheduleRequest):
        await schedule_request(Request(f"{API}/only"))

    _configure(mock_aioscraper, retry=RequestRetryConfig(enabled=False))
    # not wait_for: on Python 3.11 it starts wait() a tick late, and that is what picks the mocked backend
    async with mock_aioscraper, asyncio.timeout(3.0):
        result = await mock_aioscraper.wait()

    assert result.canceled is False
    # the pause was asked for, rather than the request failing some other way
    (error,) = result.errors
    assert isinstance(error.exception, HTTPException)
    assert error.exception.status_code == 429


async def test_wait_sits_out_a_pause_while_a_retry_is_due(mock_aioscraper: MockAIOScraper):
    responses = iter((MockResponse(status=429, headers={"Retry-After": "0.4"}), MockResponse(text="ok")))
    mock_aioscraper.server.add(f"{API}/only", handler=lambda _: next(responses), repeat=2)

    @mock_aioscraper
    async def scrape(schedule_request: ScheduleRequest):
        await schedule_request(Request(f"{API}/only"))

    _configure(mock_aioscraper, retry=RequestRetryConfig(attempts=1))
    async with mock_aioscraper, asyncio.timeout(5.0):
        result = await mock_aioscraper.wait()

    assert (result.requests_retried, result.requests_succeeded) == (1, 1)


async def test_a_timeout_cuts_a_pause_short(mock_aioscraper: MockAIOScraper):
    """Work is left here, so the run has to wait for it, up to its own deadline."""
    mock_aioscraper.server.add(
        f"{API}/item",
        handler=lambda _: MockResponse(status=429, headers={"Retry-After": FOREVER}),
        repeat=1,
    )

    @mock_aioscraper
    async def scrape(schedule_request: ScheduleRequest):
        for _ in range(3):
            await schedule_request(Request(f"{API}/item"))

    _configure(mock_aioscraper, retry=RequestRetryConfig(enabled=False))
    async with mock_aioscraper, asyncio.timeout(5.0):
        result = await mock_aioscraper.wait(timeout=0.5)

    assert result.timed_out is True
    assert result.canceled is True
    assert result.requests_started == 1
