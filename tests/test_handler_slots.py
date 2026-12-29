import asyncio
import sys
from contextvars import Context, ContextVar

import pytest

from recadero import Call, Fetch, Pipeline, Request, Response, Schedule, ScheduleRequest
from recadero.config import RateLimitConfig, SchedulerConfig
from recadero.core.session import BaseRequestContextManager
from recadero.exceptions import HTTPException, RecaderoError
from tests.helpers import wait_and_settle, wait_for
from tests.mocks import make_response
from tests.test_calls import API, RETRIES, Api, MemorySession, _app, _run
from tests.test_group_pause import PushbackSession
from tests.test_run_stats import CollectPipeline, Item
from tests.test_ticket import text

pytestmark = pytest.mark.timeout(5)
ONE = SchedulerConfig(concurrent_requests=1, concurrent_handlers=1, pending_requests=1, ready_queue_max_size=1)
GROUP = RateLimitConfig(per_group=True, group_concurrency=1)


@pytest.mark.parametrize("per_group", [False, True])
@pytest.mark.parametrize("isolated", [False, True])
async def test_nested_fetch_with_a_full_backlog_and_one_slot(per_group: bool, isolated: bool):
    session = MemorySession(statuses={"child": [503]})
    app = _app(session, scheduler=ONE, rate_limit=GROUP if per_group else None, retry=RETRIES)
    items = CollectPipeline()
    app.pipeline.add(Item, items)
    handled: list[str] = []

    @app.entrypoint
    async def start(schedule: Schedule):
        await schedule(text, "parent")

    @app.on(text)
    async def handle(
        value: str, path: str, fetch: Fetch, schedule: Schedule, pipeline: Pipeline[Item], response: Response
    ):
        handled.append(path)
        if path != "parent":
            return

        for i in range(10):
            await schedule(text, str(i))
        await wait_and_settle(lambda: len(session.paths) == 2, settle=0.02)
        child = fetch(text, "child")
        data = await asyncio.create_task(child, context=Context()) if isolated else await child
        assert data == await response.text()
        await pipeline(Item(data))
        await schedule(text, "follow-up")

    result = await _run(app)
    assert result.ok
    assert (result.requests_started, result.requests_succeeded, result.requests_retried) == (14, 13, 1)
    assert session.paths[:4] == ["parent", "0", "child", "child"]
    assert handled == ["parent", *map(str, range(10)), "follow-up"]
    assert items.items == [Item("{}")]


async def test_raw_callback_releases_the_connection_and_can_fetch():
    closed = asyncio.Event()

    class Context(BaseRequestContextManager):
        async def __aenter__(self) -> Response:
            self._exit_stack.callback(closed.set)
            return make_response(b"ok")

    class Session(MemorySession):
        def make_request(self, request: Request) -> BaseRequestContextManager:
            if request.url == API:
                return Context(request)
            return super().make_request(request)

    app = _app(Session(), scheduler=ONE, rate_limit=GROUP)
    seen: list[str] = []

    async def callback(fetch: Fetch, response: Response):
        assert closed.is_set()
        seen.append(await response.text())
        seen.append(await fetch(text, "nested"))

    @app.entrypoint
    async def start(schedule_request: ScheduleRequest):
        await schedule_request(Request(API, callback=callback))

    assert (await _run(app)).ok
    assert seen == ["ok", "{}"]


@pytest.mark.parametrize("typed", [True, False])
async def test_streaming_handler_keeps_connection_and_rejects_fetch(typed: bool):
    closed = asyncio.Event()

    class Context(BaseRequestContextManager):
        async def __aenter__(self) -> Response:
            self._exit_stack.callback(closed.set)
            return make_response(b"stream")

    class Session(MemorySession):
        def make_request(self, request: Request) -> BaseRequestContextManager:
            return Context(request)

    app = _app(Session(), scheduler=ONE, rate_limit=GROUP)
    seen: list[bytes] = []

    async def consume(response: Response, fetch: Fetch):
        with pytest.raises(RecaderoError, match="holding a request slot"):
            await fetch(text, "would-block")
        assert not closed.is_set()
        seen.extend([chunk async for chunk in response.iter_bytes()])

    @app.entrypoint
    async def start(schedule: Schedule, schedule_request: ScheduleRequest):
        if typed:
            await schedule.options(on=consume)(Api().get_stream, "stream")
        else:
            await schedule_request(Request(API, callback=consume, buffer_body=False))

    assert (await _run(app)).ok
    assert closed.is_set()
    assert seen == [b"stream"]


async def test_handler_failure_after_fetch_goes_to_on_error_once_and_can_recover():
    session = MemorySession(statuses={"child": [503] * 3})
    app = _app(session, scheduler=ONE, rate_limit=GROUP, retry=RETRIES)
    errors: list[int] = []

    @app.entrypoint
    async def start(schedule: Schedule):
        await schedule(text, "parent")

    @app.on(text)
    async def handle(value: str, fetch: Fetch):
        await fetch(text, "child")

    @app.on_error(text)
    async def recover(exc: Exception, fetch: Fetch):
        assert isinstance(exc, HTTPException)
        errors.append(exc.status_code)
        await fetch(text, "recovery")

    result = await _run(app)
    assert result.ok
    assert errors == [503]
    assert session.paths == ["parent", "child", "child", "child", "recovery"]
    assert (result.requests_failed, result.requests_succeeded, result.requests_retried) == (2, 1, 2)


async def test_final_http_failure_releases_slots_before_errback_and_records_double_failure():
    session = MemorySession(statuses={"auth": [401]})
    app = _app(session, scheduler=ONE, rate_limit=GROUP)

    async def failed(exc: HTTPException, fetch: Fetch):
        await fetch(text, "report")
        raise ValueError("report failed")

    @app.entrypoint
    async def start(schedule_request: ScheduleRequest):
        await schedule_request(Request(f"{API}/auth", errback=failed))

    result = await _run(app)
    assert result.error_counts == {"request": 1}
    failure = result.errors[0].exception
    assert isinstance(failure, ExceptionGroup)
    assert [type(exc) for exc in failure.exceptions] == [HTTPException, ValueError]
    assert session.paths == ["auth", "report"]


async def test_awaiting_handlers_are_limited_and_stop_with_the_run():
    session = MemorySession()
    config = SchedulerConfig(concurrent_requests=3, concurrent_handlers=2)
    app = _app(session, scheduler=config)
    started: list[str] = []
    cancelled: list[str] = []

    @app.entrypoint
    async def start(schedule: Schedule):
        for i in range(100):
            await schedule(text, str(i))

    @app.on(text)
    async def hold(value: str, path: str):
        started.append(path)
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(path)

    before = asyncio.all_tasks()
    async with app:
        await wait_and_settle(lambda: len(started) == 2 and len(session.paths) == 5)
    assert app.result.canceled
    assert len(started) == 2
    assert sorted(cancelled) == sorted(started)
    assert asyncio.all_tasks() == before


async def test_active_nested_fetch_is_cancelled_with_the_run():
    session = PushbackSession(child="60")
    app = _app(session, scheduler=ONE, rate_limit=GROUP)
    finished = asyncio.Event()

    @app.entrypoint
    async def start(schedule: Schedule):
        await schedule(text, "parent")

    @app.on(text)
    async def handle(value: str, fetch: Fetch):
        try:
            await fetch(text, "child")
        finally:
            finished.set()

    async with app:
        await wait_for(lambda: session.paths == ["parent", "child"])
        result = await app.wait(timeout=0)
    assert result.canceled
    assert session.closed
    assert finished.is_set()


@pytest.mark.skipif(sys.version_info < (3, 12), reason="eager tasks require Python 3.12")
async def test_eager_handler_is_tracked_until_follow_ups_finish():
    session = MemorySession()
    app = _app(session, scheduler=ONE, rate_limit=GROUP)

    @app.entrypoint
    async def start(schedule: Schedule):
        await schedule(text, "one")

    @app.on(text)
    async def handle(value: str, fetch: Fetch, schedule: Schedule, path: str):
        if path == "one":
            await fetch(text, "child")
            await schedule(text, "two")

    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    loop.set_task_factory(getattr(asyncio, "eager_task_factory"))  # noqa: B009
    try:
        assert (await _run(app)).ok
    finally:
        loop.set_task_factory(previous)
    assert session.paths == ["one", "child", "two"]


async def test_entrypoint_failure_drains_accepted_handler_and_its_nested_fetch():
    session = MemorySession()
    app = _app(session, scheduler=ONE, rate_limit=GROUP)

    @app.entrypoint
    async def start(schedule: Schedule):
        await schedule.options(delay=0.05)(text, "parent")
        raise ValueError("entrypoint failed")

    @app.on(text)
    async def handle(value: str, fetch: Fetch):
        await fetch(text, "child")

    with pytest.raises(ValueError, match="entrypoint failed"):
        await _run(app)
    assert session.paths == ["parent", "child"]
    assert app.result.requests_succeeded == 2


async def test_nested_fetch_timeout_leaves_the_handler_usable():
    session = PushbackSession(stuck="60")
    app = _app(session, scheduler=ONE, rate_limit=GROUP)

    @app.entrypoint
    async def start(schedule: Schedule):
        await schedule(text, "parent")

    @app.on(text)
    async def handle(value: str, fetch: Fetch):
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.1):
                await fetch(text, "stuck")
        await fetch(text, "next")

    result = await _run(app)
    assert result.ok
    assert result.requests_succeeded == 2
    assert session.paths == ["parent", "stuck", "next"]


async def test_handoff_does_not_pass_parser_context_to_the_next_scheduled_request():
    account = ContextVar("account", default="service")
    app = _app(MemorySession(), scheduler=ONE)
    seen: list[tuple[str, str]] = []

    def endpoint(name: str) -> Call[str]:
        async def parse(response: Response) -> str:
            seen.append((name, account.get()))
            account.set(name)
            await asyncio.sleep(0.01)
            return name

        return Call(Request(f"{API}/{name}"), parse)

    @app.entrypoint
    async def start(schedule: Schedule):
        await schedule(endpoint, "alice")
        await schedule(endpoint, "bob")

    @app.on(endpoint)
    async def handle(value: str):
        assert account.get() == value

    assert (await _run(app)).ok
    assert seen == [("alice", "service"), ("bob", "service")]


async def test_group_keeps_fifo_when_handler_capacity_runs_out():
    session = MemorySession()
    app = _app(session, scheduler=SchedulerConfig(concurrent_requests=1, concurrent_handlers=1), rate_limit=GROUP)
    paths = [str(i) for i in range(14)]
    queued = asyncio.Event()

    @app.middleware
    def before():
        async def middleware(call_next, request: Request):
            if request.url.endswith("/0"):
                await queued.wait()
            return await call_next(request)

        return middleware

    async def hold(request: Request):
        if request.url.endswith("/0"):
            for _ in range(3):
                await asyncio.sleep(0)

    @app.entrypoint
    async def enqueue(schedule_request: ScheduleRequest):
        for path in paths:
            await schedule_request(Request(f"{API}/{path}", callback=hold))
        for _ in paths:
            await asyncio.sleep(0)
        queued.set()

    result = await _run(app)
    assert result.ok
    assert session.paths == paths


async def test_urgent_scheduled_work_can_pass_a_deferred_group_head():
    session = MemorySession()
    app = _app(session, scheduler=SchedulerConfig(concurrent_requests=1, concurrent_handlers=1), rate_limit=GROUP)
    hold, entered = asyncio.Event(), asyncio.Event()

    @app.middleware
    def before():
        async def middleware(call_next, request: Request):
            if request.url.endswith("/0"):
                await hold.wait()
            return await call_next(request)

        return middleware

    async def handle(request: Request, schedule_request: ScheduleRequest):
        if request.url.endswith("/0"):
            await wait_and_settle(lambda: len(session.paths) == 2, settle=0.01)
            await schedule_request(Request(f"{API}/high", priority=0))
            entered.set()

    @app.entrypoint
    async def start(schedule_request: ScheduleRequest, fetch: Fetch):
        for i in range(5):
            await schedule_request(Request(f"{API}/{i}", priority=10, callback=handle))
        for _ in range(15):
            await asyncio.sleep(0)
        hold.set()
        await entered.wait()
        await asyncio.sleep(0)
        await fetch(text, "direct")

    assert (await _run(app)).ok
    assert session.paths == ["0", "1", "high", "direct", "2", "3", "4"]
