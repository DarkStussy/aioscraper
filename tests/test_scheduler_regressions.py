import asyncio
import gc
import weakref
from contextvars import Context
from dataclasses import replace
from itertools import pairwise

import pytest

from recadero import Call, Client, Fetch, Request, Response, Schedule, ScheduleRequest
from recadero.config import AdaptiveRateLimitConfig, Config, RateLimitConfig, SchedulerConfig, SessionConfig
from recadero.core.request_queue import AttemptHeap
from recadero.core.session import BaseRequestContextManager
from recadero.exceptions import HTTPException, InvalidRequestData, RecaderoError
from recadero.types import GroupPolicy, RequestHandler, RequestMiddleware
from recadero.types.session import Attempt
from tests.helpers import wait_for
from tests.mocks import make_response
from tests.test_calls import API, NO_RETRIES, RETRIES, MemorySession, _app, _run, parse_text
from tests.test_group_pause import PushbackSession
from tests.test_ticket import text

pytestmark = pytest.mark.timeout(5)


async def test_cancel_between_task_creation_and_dispatch_prevents_post():
    session = MemorySession()
    async with Client(sessionmaker_factory=lambda _: lambda: session) as client:
        caller = asyncio.create_task(client.fetch(lambda: Call(Request(API, method="POST"), parse_text)))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not session.paths
        assert caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert not session.paths


async def test_cancel_then_exit_allows_the_parser_to_finish_cleanup():
    cleaning = asyncio.Event()
    cleaned = asyncio.Event()
    started = asyncio.Event()

    async def parse(response: Response):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await asyncio.sleep(0.01)
            cleaned.set()

    async with Client(sessionmaker_factory=lambda _: MemorySession) as client:
        caller = asyncio.create_task(client.fetch(lambda: Call(Request(API), parse)))
        await started.wait()
        caller.cancel()
        await cleaning.wait()
        with pytest.raises(asyncio.CancelledError):
            await caller
    assert cleaned.is_set()


async def test_failed_response_cleanup_never_delivers_success():
    class Context(BaseRequestContextManager):
        async def __aenter__(self) -> Response:
            return make_response(b"ok")

        async def __aexit__(self, *args: object):
            raise OSError("close failed")

    class Session(MemorySession):
        def make_request(self, request: Request) -> BaseRequestContextManager:
            return Context(request)

    app = _app(Session(), scheduler=SchedulerConfig(concurrent_handlers=1))
    seen: list[str] = []

    @app.entrypoint
    async def start(schedule: Schedule):
        await schedule(text, "test")

    @app.on(text)
    async def handle(value: str):
        seen.append(value)

    result = await _run(app)
    assert not seen
    assert (result.requests_started, result.requests_failed, result.requests_succeeded) == (1, 1, 0)
    assert result.error_counts == {"request": 1}


@pytest.mark.parametrize("change", ["method", "group"])
async def test_retry_hook_cannot_override_a_changed_endpoint(change: str):
    session = MemorySession()
    requests = iter(
        (Request(API), Request(API, method="POST") if change == "method" else Request(API + "/other"), Request(API))
    )

    async with Client(
        config=Config(session=SessionConfig(retry=RETRIES)),
        group_by=lambda request: GroupPolicy(key=request.url, interval=0),
        should_retry=lambda *_: True,
        sessionmaker_factory=lambda _: lambda: session,
    ) as client:
        with pytest.raises(RecaderoError, match="changed"):
            await client.fetch(lambda: Call(next(requests), parse_text))
    assert not session.paths


async def test_retry_cannot_silently_change_group_after_503():
    session = MemorySession(statuses={"x": [503]})
    async with Client(
        config=Config(session=SessionConfig(retry=RETRIES)),
        group_by=lambda request: GroupPolicy(key=bool(session.paths), interval=0),
        sessionmaker_factory=lambda _: lambda: session,
    ) as client:
        with pytest.raises(RecaderoError, match="changed"):
            await client.fetch(text, "x")
    assert session.paths == ["x"]


async def test_failed_listener_interrupts_work_and_isolates_consumer_tracebacks():
    started = asyncio.Event()
    cleaned = asyncio.Event()

    async def parse(response: Response):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    def group(request: Request) -> GroupPolicy:
        if request.url.endswith("bad"):
            raise ValueError("invalid group")
        return GroupPolicy(key="ok", interval=0)

    async with Client(group_by=group, sessionmaker_factory=lambda _: MemorySession) as client:
        first = asyncio.create_task(client.fetch(lambda: Call(Request(API), parse)))
        await started.wait()
        errors = await asyncio.gather(first, client.fetch(text, "bad"), return_exceptions=True)
        assert all(isinstance(exc, RecaderoError) for exc in errors)
        assert errors[0] is not errors[1]
        await wait_for(cleaned.is_set, timeout=1)


@pytest.mark.parametrize("per_group", [True, False])
async def test_idle_group_releases_parsed_result(per_group: bool):
    class Payload:
        pass

    async def parse(response: Response) -> Payload:
        return Payload()

    async with Client(
        config=Config(session=SessionConfig(rate_limit=RateLimitConfig(per_group=per_group, default_interval=30))),
        sessionmaker_factory=lambda _: MemorySession,
    ) as client:
        result = weakref.ref(await client.fetch(lambda: Call(Request(API), parse)))
        await asyncio.sleep(0)
        gc.collect()
        assert result() is None


async def test_cancelled_transport_does_not_speed_up_group():
    session = PushbackSession(wait="60")
    limits = RateLimitConfig(
        per_group=True, default_interval=0.25, adaptive=AdaptiveRateLimitConfig(success_threshold=1)
    )
    async with Client(
        config=Config(session=SessionConfig(rate_limit=limits)), sessionmaker_factory=lambda _: lambda: session
    ) as client:
        task = asyncio.create_task(client.fetch(text, "wait"))
        await wait_for(lambda: bool(session.sent))
        manager = client._manager
        assert manager is not None
        (group,) = manager._rate_limiter_manager._groups.values()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await wait_for(lambda: not manager._running)
        assert group.interval == 0.25


@pytest.mark.parametrize("per_group", [True, False])
async def test_interval_starts_at_transport_after_network_backlog(per_group: bool):
    gate = asyncio.Event()
    session = PushbackSession()

    async def hold(response: Response):
        await gate.wait()

    cfg = Config(
        session=SessionConfig(rate_limit=RateLimitConfig(per_group=per_group, default_interval=0.05)),
        scheduler=SchedulerConfig(concurrent_requests=1),
    )
    async with Client(config=cfg, sessionmaker_factory=lambda _: lambda: session) as client:
        first = asyncio.create_task(client.fetch(lambda: Call(Request("https://other.test/hold"), hold)))
        await wait_for(lambda: bool(session.sent))
        rest = [asyncio.create_task(client.fetch(text, f"x{i}")) for i in range(2)]
        await asyncio.sleep(0.17)
        gate.set()
        await asyncio.gather(first, *rest)
        assert session.sent[-1][1] - session.sent[-2][1] >= 0.045


async def test_repeated_cancellation_waits_for_client_shutdown():
    closing = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()

    class Session(MemorySession):
        async def _close_client(self):
            closing.set()
            await release.wait()
            closed.set()

    async def run():
        async with Client(sessionmaker_factory=lambda _: Session):
            pass

    caller = asyncio.create_task(run())
    await closing.wait()
    for _ in range(2):
        caller.cancel()
        await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert closed.is_set()


async def test_shutdown_allows_handler_waiting_on_fetch_to_finish_cleanup():
    session = PushbackSession(child="60")
    app = _app(session, scheduler=SchedulerConfig(concurrent_requests=1, concurrent_handlers=1))
    cleaned = asyncio.Event()

    @app.entrypoint
    async def start(schedule: Schedule):
        await schedule(text, "parent")

    @app.on(text)
    async def handle(value: str, fetch: Fetch):
        try:
            await fetch(text, "child")
        finally:
            await asyncio.sleep(0.01)
            cleaned.set()

    async with app:
        await wait_for(lambda: session.paths == ["parent", "child"])
    assert cleaned.is_set()


@pytest.mark.parametrize("per_group", [False, True])
async def test_cached_parser_does_not_block_paced_peer(per_group: bool):
    session = MemorySession()
    config = Config(
        session=SessionConfig(rate_limit=RateLimitConfig(per_group=per_group, default_interval=0.01)),
        scheduler=SchedulerConfig(concurrent_requests=2),
    )
    client = Client(config=config, sessionmaker_factory=lambda _: lambda: session)
    parsing, release = asyncio.Event(), asyncio.Event()

    @client.middleware
    def cache() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            if request.url.endswith("cached"):
                return make_response(b"ok")
            return await call_next(request)

        return middleware

    async def parse(response: Response):
        parsing.set()
        await release.wait()

    async with client:
        caller = asyncio.create_task(client.fetch(lambda: Call(Request(API + "/cached"), parse)))
        await parsing.wait()
        try:
            async with asyncio.timeout(1):
                await client.fetch(text, "live")
        finally:
            release.set()
            await caller
        assert session.paths == ["live"]


@pytest.mark.parametrize("per_group", [False, True])
async def test_cancelling_a_started_request_still_consumes_its_interval(per_group: bool):
    session = PushbackSession(wait="60")
    cfg = Config(session=SessionConfig(rate_limit=RateLimitConfig(per_group=per_group, default_interval=0.05)))
    async with Client(config=cfg, sessionmaker_factory=lambda _: lambda: session) as client:
        first = asyncio.create_task(client.fetch(text, "wait"))
        second = asyncio.create_task(client.fetch(text, "next"))
        # Cancel immediately after dispatch, before the producer can resume.
        while not session.paths:  # noqa: ASYNC110
            await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await second
        assert session.sent[1][1] - session.sent[0][1] >= 0.045


@pytest.mark.parametrize("method", ["POST", "GET"])
async def test_middleware_cannot_bypass_fetch_method_or_retry_restrictions(method: str):
    session = MemorySession(statuses={"x": [503]})
    client = Client(config=Config(session=SessionConfig(retry=RETRIES)), sessionmaker_factory=lambda _: lambda: session)

    @client.middleware
    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            return await call_next(replace(request, method=method, retryable=False))

        return middleware

    async with client:
        if method == "POST":
            with pytest.raises(RecaderoError, match="method"):
                await client.fetch(text, "x")
            assert not session.sent
        else:
            with pytest.raises(HTTPException):
                await client.fetch(text, "x")
            assert session.paths == ["x"]


async def test_mutated_retry_input_does_not_change_admitted_method():
    session = MemorySession()
    builds = iter(["GET", "fail", "POST"])

    def endpoint() -> Call[str]:
        method = next(builds)
        if method == "fail":
            raise ValueError("failed rebuild")
        return Call(Request(API, method=method), parse_text)

    def retry(request: Request, exc: Exception, retries: int) -> bool:
        request.method = "POST"
        return True

    async with Client(
        config=Config(session=SessionConfig(retry=RETRIES)),
        sessionmaker_factory=lambda _: lambda: session,
        should_retry=retry,
    ) as client:
        with pytest.raises(RecaderoError, match="method"):
            await client.fetch(endpoint)
        assert not session.sent


async def test_swallowed_cancellation_does_not_count_as_failed_fetch():
    app = _app(MemorySession())
    entered = asyncio.Event()

    @app.middleware
    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> None:
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return

        return middleware

    @app.entrypoint
    async def start(fetch: Fetch):
        task = asyncio.create_task(fetch(text, "cancel"))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    result = await _run(app)
    assert result.ok
    assert (result.requests_started, result.requests_failed, result.requests_succeeded) == (1, 0, 0)


async def test_scheduled_request_cannot_replay_post_substituted_by_middleware():
    session = MemorySession(statuses={"write": [503]})
    app = _app(session, retry=RETRIES)

    @app.middleware
    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            return await call_next(replace(request, method="POST"))

        return middleware

    @app.entrypoint
    async def start(schedule_request: ScheduleRequest):
        await schedule_request(Request(API + "/write"))

    result = await _run(app)
    assert session.paths == ["write"]
    assert result.requests_retried == 0
    assert result.requests_failed == 1


def test_cancelled_tail_is_compacted_as_live_requests_leave():
    heap = AttemptHeap()
    request = Request(API)
    attempts = [Attempt(priority=i // 3, request=request) for i in range(1000)]
    for attempt in reversed(attempts):
        heap.put(attempt)
    for attempt in attempts[500:]:
        heap.discard(attempt)
    for expected in attempts[:500]:
        assert heap.pop() is expected
        assert len(heap._keys) <= 2 * len(heap)
    assert not heap


@pytest.mark.parametrize("change", ["rebuild", "in-place", "replacement"])
async def test_no_retry_after_admission_veto(change: str):
    session = MemorySession(statuses={"write": [503]})
    client = Client(config=Config(session=SessionConfig(retry=RETRIES)), sessionmaker_factory=lambda _: lambda: session)
    builds = 0

    def write() -> Call[str]:
        nonlocal builds
        builds += 1
        return Call(Request(API + "/write", method="POST", retryable=change == "rebuild" and builds > 1), parse_text)

    @client.middleware
    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            if change == "in-place":
                request.retryable = True
            if change == "replacement":
                request = replace(request, retryable=True)
            return await call_next(request)

        return middleware

    async with client:
        with pytest.raises(HTTPException):
            await client.fetch(write)
    assert session.paths == ["write"]


async def test_schedule_request_cannot_lose_retry_veto_in_place():
    session = MemorySession(statuses={"write": [503]})
    app = _app(session, retry=RETRIES)

    @app.middleware
    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            request.retryable = True
            return await call_next(request)

        return middleware

    @app.entrypoint
    async def start(schedule_request: ScheduleRequest):
        await schedule_request(Request(API + "/write", method="POST", retryable=False))

    result = await _run(app)
    assert session.paths == ["write"]
    assert result.requests_retried == 0


@pytest.mark.parametrize("replace_request", [False, True])
async def test_fetch_rejects_middleware_switching_accounts(replace_request: bool):
    session = MemorySession()
    client = Client(
        group_by=lambda request: GroupPolicy(key=request.state["account"], interval=0, concurrency=1),
        should_retry=lambda *_: True,
        sessionmaker_factory=lambda _: lambda: session,
    )

    @client.middleware
    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            if replace_request:
                request = replace(request, state={"account": "B"})
            else:
                request.state["account"] = "B"
            return await call_next(request)

        return middleware

    async with client:
        with pytest.raises(RecaderoError, match="group"):
            await client.fetch(lambda: Call(Request(API, state={"account": "A"}), parse_text))
        assert not session.paths
        await client.fetch(lambda: Call(Request(API + "/b", state={"account": "B"}), parse_text))
        assert session.paths == ["b"]


@pytest.mark.parametrize("pause", [True, False])
async def test_fixed_group_retry_after_is_optional_and_capped(pause: bool):
    session = PushbackSession(first="60")
    session.answer("first")
    limits = RateLimitConfig(per_group=True, respect_retry_after=pause, group_concurrency=1)
    cfg = Config(session=SessionConfig(rate_limit=limits, retry=replace(RETRIES, enabled=False, max_retry_after=0.1)))
    async with Client(config=cfg, sessionmaker_factory=lambda _: lambda: session) as client:
        with pytest.raises(HTTPException):
            await client.fetch(text, "first")
        manager = client._manager
        assert manager is not None
        assert manager._rate_limiter_manager._groups["api.test.com"].paused is pause
        await client.fetch(text, "next")
        if pause:
            assert session.sent[1][1] - session.pushed_back_at >= 0.095


async def test_rebuilt_post_can_revoke_permission_before_replay():
    session = MemorySession(statuses={"write": [503]})
    flags = iter([True, True, False])

    def write() -> Call[str]:
        return Call(Request(API + "/write", method="POST", retryable=next(flags)), parse_text)

    async with Client(
        config=Config(session=SessionConfig(retry=RETRIES)), sessionmaker_factory=lambda _: lambda: session
    ) as client:
        with pytest.raises(RecaderoError, match="replay"):
            await client.fetch(write)
    assert session.paths == ["write"]


async def test_group_violation_wrapped_by_task_group_cannot_retry():
    session = MemorySession()
    client = Client(
        group_by=lambda request: GroupPolicy(key=request.url, interval=0),
        should_retry=lambda *_: True,
        sessionmaker_factory=lambda _: lambda: session,
        config=Config(session=SessionConfig(retry=RETRIES)),
    )
    calls = 0

    @client.middleware
    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            nonlocal calls
            calls += 1
            if calls == 1:
                request.url = API + "/other"
            async with asyncio.TaskGroup() as group:
                task = group.create_task(call_next(request))
            return task.result()

        return middleware

    async with client:
        with pytest.raises(ExceptionGroup, match="TaskGroup") as exc:
            await client.fetch(text, "first")
        assert exc.value.subgroup(RecaderoError)
    assert calls == 1
    assert not session.paths


@pytest.mark.parametrize("adaptive", [False, True])
async def test_group_pauses_on_headers_before_a_broken_error_body(adaptive: bool):
    reading, finish = asyncio.Event(), asyncio.Event()

    async def broken(_: int):
        reading.set()
        await finish.wait()
        yield b"body"
        raise OSError("broken body")

    class Context(BaseRequestContextManager):
        async def __aenter__(self) -> Response:
            response = make_response(status=429, headers={"Retry-After": "60"})
            response._aiter_bytes = broken
            return response

    class Session(MemorySession):
        def make_request(self, request: Request):
            return Context(request)

    limits = RateLimitConfig(
        per_group=True,
        respect_retry_after=not adaptive,
        adaptive=AdaptiveRateLimitConfig(custom_trigger_statuses=(429,)) if adaptive else None,
    )
    cfg = Config(session=SessionConfig(rate_limit=limits, retry=replace(RETRIES, enabled=False)))
    async with Client(config=cfg, sessionmaker_factory=lambda _: Session) as client:
        task = asyncio.create_task(client.fetch(text, "first"))
        await reading.wait()
        manager = client._manager
        assert manager
        group = manager._rate_limiter_manager._groups["api.test.com"]
        paused = group.paused
        finish.set()
        with pytest.raises(OSError, match="broken body"):
            await task
        assert paused
        assert group.paused


@pytest.mark.parametrize("delay", [0, 0.01])
async def test_invalid_priority_rejects_post_before_admission(delay: float):
    session = MemorySession()
    config = Config(scheduler=SchedulerConfig(ready_queue_max_size=2))

    def pay() -> Call[str]:
        request = Request(f"{API}/pay", method="POST", retryable=False, delay=delay)
        request.priority = "2"  # type: ignore[assignment]
        return Call(request, parse_text)

    async with Client(config=config, sessionmaker_factory=lambda _: lambda: session) as client:
        results = await asyncio.gather(client.fetch(text, "one"), client.fetch(pay), return_exceptions=True)
        await client.fetch(text, "after")
        assert session.paths == ["one", "after"]
        assert isinstance(results[1], InvalidRequestData)
        assert client._manager is not None
        assert client._manager._admission_slots.count == 0


async def test_shutdown_interrupts_parser_after_handled_task_group_failure():
    ready, release = asyncio.Event(), asyncio.Event()

    async def fail():
        raise ValueError

    async def parse(response: Response):
        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(fail())
        except* ValueError:
            pass
        ready.set()
        await release.wait()

    async def run():
        config = Config(scheduler=SchedulerConfig(close_timeout=None))
        async with Client(config=config, sessionmaker_factory=lambda _: MemorySession) as client:
            caller = asyncio.create_task(client.fetch(lambda: Call(Request(API), parse)))
            await ready.wait()
        with pytest.raises(asyncio.CancelledError):
            await caller

    task = asyncio.create_task(run())
    try:
        await ready.wait()
        await asyncio.wait_for(asyncio.shield(task), 1)
    finally:
        release.set()
        await task


async def test_child_of_parser_can_fetch_once_the_parent_slot_is_free():
    release = asyncio.Event()

    async def follow_up():
        await release.wait()
        return await client.fetch(text, "child")

    async def parse(response: Response):
        return asyncio.create_task(follow_up())

    async with Client(sessionmaker_factory=lambda _: MemorySession) as client:
        child = await client.fetch(lambda: Call(Request(API), parse))
        release.set()
        assert await child == "{}"


@pytest.mark.parametrize("enter", [False, True])
@pytest.mark.parametrize("close", [False, True])
async def test_task_factory_failure_closes_session(enter: bool, close: bool):
    session = PushbackSession()
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()

    def reject(loop, coro, **kwargs):
        if close:
            coro.close()
        raise RuntimeError("no tasks")

    async def run():
        async with Client(sessionmaker_factory=lambda _: lambda: session):
            loop.set_task_factory(reject)

    try:
        if enter:
            loop.set_task_factory(reject)
        with pytest.raises(RuntimeError, match="no tasks"):
            await run()
    finally:
        loop.set_task_factory(previous)
    assert session.closed


@pytest.mark.parametrize("initial", [0.0, 0.02])
async def test_adaptive_increase_reaches_waiting_attempts(initial: float):
    session = PushbackSession(first="0")
    limits = RateLimitConfig(
        per_group=True,
        default_interval=initial,
        adaptive=AdaptiveRateLimitConfig(min_interval=0.08, increase_factor=4),
    )
    config = Config(
        scheduler=SchedulerConfig(concurrent_requests=1, pending_requests=4),
        session=SessionConfig(rate_limit=limits, retry=NO_RETRIES),
    )
    async with Client(config=config, sessionmaker_factory=lambda _: lambda: session) as client:
        tasks = [asyncio.create_task(client.fetch(text, path)) for path in ("first", "a", "b", "c")]
        await wait_for(lambda: bool(session.sent))
        await asyncio.sleep(0.03)
        session.answer("first")
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert isinstance(results[0], HTTPException)
        assert session.paths == ["first", "a", "b", "c"]
        times = [time for _, time in session.sent]
        assert all(end - start >= 0.075 for start, end in pairwise(times))


async def test_global_interval_only_delays_the_next_attempt():
    session = MemorySession()
    app = _app(session, rate_limit=RateLimitConfig(default_interval=30))

    @app.entrypoint
    async def start(fetch: Fetch):
        await fetch(text, "only")

    async with app:
        result = await app.wait(timeout=1)
    assert result.ok
    assert session.paths == ["only"]


async def test_falsy_group_by_is_used_and_conflicting_interval_is_reported(caplog):
    class Limits:
        def __bool__(self):
            return False

        def __call__(self, request: Request) -> GroupPolicy:
            return GroupPolicy(key="account", interval=0 if request.url.endswith("a") else 1)

    async with Client(group_by=Limits(), sessionmaker_factory=lambda _: MemorySession) as client:
        await client.fetch(text, "a")
        await client.fetch(text, "b")
        assert client._manager is not None
        group = client._manager._rate_limiter_manager._groups["account"]
        assert group.interval == 0
    assert "runs with interval=" in caplog.text


@pytest.mark.parametrize("fail_at", [2, 3])
async def test_group_by_failure_after_admission_cannot_be_retried(fail_at: int):
    session = MemorySession()
    calls = 0

    def group_by(request: Request) -> GroupPolicy:
        nonlocal calls
        calls += 1
        if calls == fail_at:
            raise ValueError("invalid key")
        return GroupPolicy(key="key", interval=0)

    client = Client(
        config=Config(session=SessionConfig(retry=RETRIES)),
        sessionmaker_factory=lambda _: lambda: session,
        should_retry=lambda *_: True,
        group_by=group_by,
    )

    @client.middleware
    def passthrough() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request):
            return await call_next(request)

        return middleware

    async with client:
        with pytest.raises(RecaderoError, match="group_by failed") as raised:
            await client.fetch(text, "bad")
        assert isinstance(raised.value.__cause__, ValueError)
        assert not session.paths
        await client.fetch(text, "ok")
        assert session.paths == ["ok"]


@pytest.mark.parametrize("scheduled", [False, True])
async def test_stopped_run_cannot_dispatch_post_from_waiting_middleware(scheduled: bool):
    session = MemorySession()
    app = _app(session)
    entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @app.middleware
    def hold() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request):
            entered.set()
            await release.wait()
            try:
                return await call_next(request)
            finally:
                finished.set()

        return middleware

    async def on(value: str):
        pass

    @app.entrypoint
    async def start(schedule: Schedule, schedule_request: ScheduleRequest):
        request = Request(API + "/pay", method="POST", retryable=False)
        try:
            if scheduled:
                await schedule.options(on=on)(lambda: Call(request, parse_text))
            else:
                await schedule_request(request)
            await asyncio.Event().wait()
        finally:
            release.set()
            await finished.wait()

    async with app:
        await entered.wait()
        result = await app.wait(timeout=0)
    assert result.canceled
    assert not session.paths


@pytest.mark.parametrize("in_middleware", [False, True])
async def test_string_retry_flag_cannot_enable_post_replay(in_middleware: bool):
    session = MemorySession(statuses={"pay": [503]})
    client = Client(config=Config(session=SessionConfig(retry=RETRIES)), sessionmaker_factory=lambda _: lambda: session)

    def pay() -> Call[str]:
        request = Request(API + "/pay", method="POST")
        if not in_middleware:
            request.retryable = "false"  # type: ignore[assignment]
        return Call(request, parse_text)

    @client.middleware
    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request):
            if in_middleware:
                request.retryable = "false"  # type: ignore[assignment]
            return await call_next(request)

        return middleware

    async with client:
        with pytest.raises(InvalidRequestData, match="retryable"):
            await client.fetch(pay)
    assert not session.paths


@pytest.mark.parametrize("per_group", [False, True])
async def test_retry_uses_the_original_priority_after_rebuild(per_group: bool):
    session = MemorySession(statuses={"target": [503]})
    priorities = iter((-1, 100, -1))
    limits = RateLimitConfig(per_group=per_group, default_interval=0.08)
    config = Config(session=SessionConfig(rate_limit=limits, retry=RETRIES))

    def target() -> Call[str]:
        return Call(Request(API + "/target", priority=next(priorities)), parse_text)

    async with Client(config=config, sessionmaker_factory=lambda _: lambda: session) as client:
        await asyncio.gather(client.fetch(target), client.fetch(text, "peer"))
    assert session.paths == ["target", "target", "peer"]


async def test_synchronous_success_does_not_shorten_current_deadline():
    session = PushbackSession()
    limits = RateLimitConfig(
        per_group=True,
        default_interval=0.1,
        adaptive=AdaptiveRateLimitConfig(success_threshold=1, decrease_step=0.09),
    )
    config = Config(session=SessionConfig(rate_limit=limits))
    async with Client(config=config, sessionmaker_factory=lambda _: lambda: session) as client:
        await asyncio.gather(client.fetch(text, "a"), client.fetch(text, "b"))
    assert session.sent[1][1] - session.sent[0][1] >= 0.095


@pytest.mark.parametrize("invalid", [False, True])
async def test_rebuilt_retry_veto_survives_rerouting_or_invalid_request(invalid: bool):
    session = MemorySession(statuses={"pay": [503]})
    app = _app(
        session,
        retry=RETRIES,
        rate_limit=RateLimitConfig(per_group=True),
        group_by=lambda request: GroupPolicy(key=request.state["account"], interval=0),
        should_retry=lambda *_: True,
    )
    builds = 0

    def pay() -> Call[str]:
        nonlocal builds
        builds += 1
        request = Request(
            API + "/pay",
            method="POST",
            state={"account": "a" if builds <= 2 else "b"},
            retryable=builds != 3,
            timeout=0 if invalid and builds == 3 else None,
        )
        return Call(request, parse_text)

    @app.on(pay)
    async def handled(value: str):
        pytest.fail("payment replayed")

    @app.entrypoint
    async def start(schedule: Schedule):
        await schedule(pay)

    result = await _run(app)
    assert session.paths == ["pay"]
    assert builds == 3
    assert result.requests_failed == 1


async def test_invalid_rebuild_cannot_hide_a_group_change_from_fetch():
    session = MemorySession(statuses={"pay": [503]})
    accounts = iter(("A", "A", "B", "A"))

    def pay() -> Call[str]:
        account = next(accounts)
        request = Request(
            API + "/pay",
            method="POST",
            retryable=True,
            state={"account": account},
            timeout=0 if account == "B" else None,
        )
        return Call(request, parse_text)

    async with Client(
        config=Config(session=SessionConfig(retry=RETRIES)),
        group_by=lambda request: GroupPolicy(key=request.state["account"], interval=0),
        should_retry=lambda *_: True,
        sessionmaker_factory=lambda _: lambda: session,
    ) as client:
        with pytest.raises(RecaderoError, match="changed rate limit group"):
            await client.fetch(pay)
    assert session.paths == ["pay"]


async def test_empty_task_context_does_not_hide_fetch_created_in_parser():
    session = MemorySession()

    async def parse(response: Response) -> str:
        return await asyncio.create_task(client.fetch(text, "child"), context=Context())

    config = Config(scheduler=SchedulerConfig(concurrent_requests=1))
    async with Client(config=config, sessionmaker_factory=lambda _: lambda: session) as client:
        with pytest.raises(RecaderoError, match="holding a request slot"):
            async with asyncio.timeout(1):
                await client.fetch(lambda: Call(Request(API + "/parent"), parse))
        assert await client.fetch(text, "after") == "{}"
    assert session.paths == ["parent", "after"]
