# pyright: reportUnnecessaryTypeIgnoreComment=error
import asyncio
import inspect
import sys
from typing import assert_type

import pytest

from recadero import Call, Client, Fetch, Pipeline, Request, Response, Schedule, ScheduleRequest, run
from recadero.config import AdaptiveRateLimitConfig, RateLimitConfig, SchedulerConfig
from recadero.exceptions import ClientClosed, HTTPException, RecaderoError
from recadero.types import RequestHandler, RequestMiddleware
from tests.helpers import wait_for
from tests.test_calls import API, RETRIES, Api, MemorySession, _app, _run, parse_text
from tests.test_group_pause import PushbackSession
from tests.test_run_stats import CollectPipeline, Item
from tests.test_ticket import text

pytestmark = pytest.mark.timeout(5)


async def test_fetch_coroutine_detection():
    expected = sys.version_info >= (3, 12)

    async def check(fetch: Fetch) -> None:
        assert inspect.iscoroutinefunction(fetch) is expected
        assert await asyncio.create_task(fetch(text, "item")) == "{}"

    async with Client(sessionmaker_factory=lambda _: MemorySession) as client:
        await check(client.fetch)

    app = _app(MemorySession())
    app.entrypoint(check)
    assert (await _run(app)).ok


async def test_fetch_and_schedule_share_priority_middleware_and_pipeline():
    session = MemorySession(body=b"ok")
    app = _app(session, scheduler=SchedulerConfig(concurrent_requests=1))
    seen: list[str] = []
    output = CollectPipeline()
    app.pipeline.add(Item, output)

    def read(name: str, *, priority: int) -> Call[str]:
        return Call(Request(f"{API}/{name}", priority=priority), parse_text)

    @app.middleware
    def track() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            seen.append(request.url)
            return await call_next(request)

        return middleware

    @app.on(read)
    async def on_read(value: str, name: str, pipeline: Pipeline[Item]):
        await pipeline(Item(f"{name}:{value}"))

    @app.entrypoint
    async def entrypoint(fetch: Fetch, schedule: Schedule, schedule_request: ScheduleRequest, pipeline: Pipeline[Item]):
        await schedule(read, "scheduled", priority=3)
        await schedule_request(Request(f"{API}/raw", priority=2))
        value = await fetch(read, "awaited", priority=1)
        assert_type(value, str)
        await pipeline(Item(f"direct:{value}"))

    result = await run(app, install_signal_handlers=False)
    assert session.paths == ["awaited", "raw", "scheduled"]
    assert seen == [f"{API}/{name}" for name in session.paths]
    assert output.items == [Item("direct:ok"), Item("scheduled:ok")]
    assert result.requests_started == result.requests_succeeded == 3
    assert result.items_processed == 2
    assert result.ok


@pytest.mark.parametrize("per_group", [False, True])
async def test_fetch_respects_a_slot_occupied_by_a_handler(per_group: bool):
    session = MemorySession()
    app = _app(
        session,
        scheduler=SchedulerConfig(concurrent_requests=2 if per_group else 1),
        rate_limit=RateLimitConfig(per_group=per_group, group_concurrency=int(per_group)),
    )
    entered = asyncio.Event()
    release = asyncio.Event()

    @app.on(Api.get_text)
    async def hold(value: str):
        entered.set()
        await release.wait()

    @app.entrypoint
    async def entrypoint(schedule: Schedule, fetch: Fetch):
        await schedule(Api().get_text, "held")
        await entered.wait()
        try:
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.05):
                    await fetch(text, "cancel")
            if per_group:
                await fetch(lambda: Call(Request("https://other.test.com/other"), parse_text))
        finally:
            release.set()
        await fetch(text, "after")

    result = await _run(app)
    assert session.paths == (["held", "https://other.test.com/other", "after"] if per_group else ["held", "after"])
    assert result.requests_started == result.requests_succeeded == len(session.paths)
    assert result.ok


async def test_fetch_and_schedule_share_admission_budget():
    session = MemorySession()
    app = _app(session, scheduler=SchedulerConfig(ready_queue_max_size=1))

    @app.entrypoint
    async def entrypoint(fetch: Fetch, schedule_request: ScheduleRequest):
        delayed = asyncio.create_task(fetch(text, "later", delay=60))
        await asyncio.sleep(0)
        try:
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.05):
                    await schedule_request(Request(f"{API}/blocked"))
        finally:
            delayed.cancel()
            with pytest.raises(asyncio.CancelledError):
                await delayed
        await schedule_request(Request(f"{API}/next"))

    assert (await _run(app)).ok
    assert session.paths == ["next"]


async def test_scheduled_429_pauses_fetch_in_the_same_group():
    session = PushbackSession(first="60")
    limits = RateLimitConfig(per_group=True, adaptive=AdaptiveRateLimitConfig(custom_trigger_statuses=(429,)))
    app = _app(session, rate_limit=limits)
    answered = asyncio.Event()

    async def failed(exc: HTTPException):
        assert exc.status_code == 429
        answered.set()

    @app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest, fetch: Fetch):
        await schedule_request(Request(f"{API}/first", errback=failed))
        session.answer("first")
        await answered.wait()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await fetch(text, "paused")
        await fetch(lambda: Call(Request("https://other.test.com/free"), parse_text))

    result = await _run(app)
    assert session.paths == ["first", "free"]
    assert (result.requests_failed, result.requests_succeeded) == (1, 1)
    assert result.ok


async def test_fetch_retries_and_final_failure_are_in_run_stats_without_handlers():
    session = MemorySession(statuses={"retry": [503], "auth": [401]})
    app = _app(session, retry=RETRIES)
    handled: list[Exception] = []

    @app.on_error(Api.get_text)
    async def on_error(exc: Exception):
        handled.append(exc)

    @app.entrypoint
    async def entrypoint(fetch: Fetch):
        api = Api()
        await fetch(api.get_text, path="retry")
        with pytest.raises(HTTPException) as error:
            await fetch(api.get_text, "auth")
        assert error.value.status_code == 401

    result = await _run(app)
    assert not handled
    assert session.tokens == ["token-2", "token-3", "token-5"]
    assert (result.requests_started, result.requests_retried) == (3, 1)
    assert (result.requests_succeeded, result.requests_failed) == (1, 1)
    assert result.ok
    assert not result.all_requests_succeeded


async def test_failed_fetch_cancels_sibling_fetch_but_drains_accepted_schedule():
    session = MemorySession(statuses={"auth": [401], "queued": [503]})
    app = _app(session, retry=RETRIES)
    ready = asyncio.Event()
    cancelled = asyncio.Event()
    handled: list[str] = []

    @app.entrypoint
    async def sibling(fetch: Fetch):
        ready.set()
        try:
            await fetch(text, "pending", delay=60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    @app.entrypoint
    async def entrypoint(fetch: Fetch, schedule: Schedule):
        await ready.wait()
        await schedule.options(delay=0.05, on=save)(text, "queued")
        await fetch(text, "auth")

    async def save(value: str, path: str):
        handled.append(path)

    with pytest.raises(HTTPException) as failure:
        await _run(app)
    assert failure.value.status_code == 401
    assert cancelled.is_set()
    assert session.paths == ["auth", "queued", "queued"]
    assert handled == ["queued"]
    assert app.result.requests_retried == 1
    assert app.result.total_errors == 0


async def test_captured_fetch_from_handler_fails_before_queueing_and_expires_after_run():
    app = _app(MemorySession(), scheduler=SchedulerConfig(concurrent_requests=1, ready_queue_max_size=1))
    saved: list[Fetch] = []

    @app.entrypoint
    async def entrypoint(fetch: Fetch, schedule: Schedule):
        saved.append(fetch)
        await schedule(text, "outer")

    @app.on(text)
    async def handle(value: str, fetch: object = None):
        assert fetch is None
        with pytest.raises(RecaderoError, match="holding a request slot"):
            await saved[0](text, "inner")

    result = await _run(app)
    assert result.requests_started == 1
    assert result.ok
    with pytest.raises(ClientClosed):
        await saved[0](text, "late")


async def test_existing_fetch_dependency_takes_precedence():
    app = _app(MemorySession())
    supplied = object()
    app.add_dependencies(fetch=supplied)

    @app.entrypoint
    async def entrypoint(fetch: object):
        assert fetch is supplied

    assert (await _run(app)).ok


async def test_run_timeout_interrupts_the_awaited_attempt_and_drops_the_backlog():
    session = PushbackSession(first="60")
    app = _app(session, scheduler=SchedulerConfig(concurrent_requests=1))
    stopped = asyncio.Event()

    @app.entrypoint
    async def entrypoint(fetch: Fetch, schedule_request: ScheduleRequest):
        await schedule_request(Request(f"{API}/later", delay=60))
        try:
            await fetch(text, "first")
        finally:
            stopped.set()

    async with app:
        await wait_for(lambda: bool(session.paths))
        result = await app.wait(timeout=0)
    assert result.timed_out
    assert result.canceled
    assert stopped.is_set()
    assert session.closed
    assert session.paths == ["first"]


async def _typing(fetch: Fetch, client: Client, api: Api):
    accepts_client: Fetch = client.fetch
    assert_type(await accepts_client(api.get_text, "item"), str)
    assert_type(await fetch(text, "item", delay=1), str)
    await fetch(api.get_text, 1)  # type: ignore[reportArgumentType]
    await fetch(api.get_text)  # type: ignore[reportCallIssue]
    await fetch(api.get_text, "item", extra=1)  # type: ignore[reportCallIssue]


async def test_entrypoint_default_named_fetch_is_preserved():
    app = _app(MemorySession())

    @app.entrypoint
    async def start(*, fetch: bool = False):
        assert fetch is False

    assert (await _run(app)).ok
