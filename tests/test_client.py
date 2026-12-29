# pyright: reportUnnecessaryTypeIgnoreComment=error
import asyncio
from contextvars import ContextVar
from typing import assert_type

import httpx
import httpx2
import pytest
from aiohttp import ClientHandlerType, ClientRequest, ClientResponse, ClientSession, web
from aiohttp.test_utils import TestServer

from recadero import Call, Client, Request, Response
from recadero.config import (
    AdaptiveRateLimitConfig,
    Config,
    HttpBackend,
    RateLimitConfig,
    SchedulerConfig,
    SessionConfig,
)
from recadero.exceptions import ClientClosed, ConnectionFailed, HTTPException, RecaderoError
from recadero.types import GroupPolicy, RequestHandler, RequestMiddleware
from tests.helpers import wait_for
from tests.test_calls import API, NO_RETRIES, RETRIES, Api, MemorySession, parse_text
from tests.test_group_pause import PushbackSession
from tests.test_ticket import text

pytestmark = pytest.mark.timeout(5)

ONE_SLOT = Config(
    scheduler=SchedulerConfig(concurrent_requests=1, ready_queue_max_size=1, pending_requests=1),
    session=SessionConfig(rate_limit=RateLimitConfig(per_group=True, group_concurrency=1)),
)


async def test_typed_chain_with_one_slot_and_no_reserved_endpoint_arguments():
    session = MemorySession(body=b"42")

    def get(endpoint: str, *, timeout: int, priority: int) -> Call[int]:
        async def parse(response: Response) -> int:
            return int(await response.text())

        return Call(Request(f"{API}/{endpoint}", timeout=timeout, priority=priority), parse)

    async with Client(config=ONE_SLOT, sessionmaker_factory=lambda _: lambda: session) as client:
        value = await client.fetch(get, endpoint="first", timeout=5, priority=1)
        assert assert_type(value, int) == 42
        assert await client.fetch(Api().get_text, str(value)) == "42"
    assert session.paths == ["first", "42"]


async def test_group_by_shares_one_account_limit_across_instances_and_methods():
    session = PushbackSession(first="60")

    def group(request: Request) -> GroupPolicy:
        return GroupPolicy(key=request.state["account"], interval=0, concurrency=1)

    class Account:
        def __init__(self, account: int):
            self.account = account

        def page(self, name: str) -> Call[str]:
            return Call(Request(f"{API}/{name}", state={"account": self.account}), parse_text)

        def stats(self) -> Call[str]:
            return self.page("stats")

    async with Client(group_by=group, sessionmaker_factory=lambda _: lambda: session) as client:
        first = asyncio.create_task(client.fetch(Account(1).page, "first"))
        await wait_for(lambda: bool(session.paths))
        other = asyncio.create_task(client.fetch(Account(1).stats))
        await client.fetch(Account(2).page, "independent")
        assert session.paths == ["first", "independent"]
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await other
        assert session.paths == ["first", "independent", "stats"]


async def test_concurrent_fetches_run_in_the_callers_context_even_on_retry():
    account = ContextVar("account", default="service")
    session = MemorySession(statuses={"alice": [503]})
    config = Config(session=SessionConfig(retry=RETRIES))

    def group(request: Request) -> GroupPolicy:
        return GroupPolicy(key=account.get(), interval=0)

    def profile() -> Call[str]:
        async def parse(response: Response) -> str:
            return account.get()

        name = account.get()
        return Call(Request(f"{API}/{name}", headers={"Authorization": name}), parse)

    async def handler(name: str) -> str:
        account.set(name)
        return await client.fetch(profile)

    async with Client(config=config, group_by=group, sessionmaker_factory=lambda _: lambda: session) as client:
        assert await asyncio.gather(handler("alice"), handler("bob")) == ["alice", "bob"]
    assert sorted(session.tokens) == ["alice", "alice", "bob"]
    assert account.get() == "service"


async def test_timeout_covers_admission_and_leaves_the_client_usable():
    session = MemorySession()
    async with Client(config=ONE_SLOT, sessionmaker_factory=lambda _: lambda: session) as client:
        delayed = asyncio.create_task(client.fetch(text, "later", delay=60))
        await asyncio.sleep(0)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await client.fetch(text, "blocked")
        delayed.cancel()
        with pytest.raises(asyncio.CancelledError):
            await delayed
        await client.fetch(text, "last")
    assert session.paths == ["last"]


async def test_cancelling_a_retry_preserves_the_shared_adaptive_pause():
    session = PushbackSession(first="60")
    retrying = asyncio.Event()
    config = Config(
        session=SessionConfig(rate_limit=RateLimitConfig(per_group=True, adaptive=AdaptiveRateLimitConfig()))
    )

    def should_retry(request: Request, exc: Exception, retries: int) -> None:
        assert isinstance(exc, HTTPException)
        assert exc.status_code == 429
        retrying.set()

    async with Client(
        config=config, should_retry=should_retry, sessionmaker_factory=lambda _: lambda: session
    ) as client:
        first = asyncio.create_task(client.fetch(text, "first"))
        session.answer("first")
        await retrying.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await client.fetch(text, "paused")
        await client.fetch(lambda: Call(Request("https://other.test.com/other"), parse_text))
    assert session.paths == ["first", "other"]


async def test_context_exit_rejects_blocked_and_cancels_queued_and_running_fetches():
    session = PushbackSession(first="60")
    client = Client(config=ONE_SLOT, sessionmaker_factory=lambda _: lambda: session)
    with pytest.raises(ClientClosed):
        await client.fetch(text, "early")
    async with client:
        with pytest.raises(RecaderoError, match="only be entered once"):
            async with client:
                pytest.fail("entered twice")
        first = asyncio.create_task(client.fetch(text, "first"))
        await wait_for(lambda: bool(session.paths))
        queued = asyncio.create_task(client.fetch(text, "queued", delay=60))
        blocked = asyncio.create_task(client.fetch(text, "blocked"))
        await asyncio.sleep(0)

    assert session.closed
    assert session.paths == ["first"]
    with pytest.raises(ClientClosed):
        await blocked
    for task in first, queued:
        with pytest.raises(asyncio.CancelledError):
            await task
    with pytest.raises(ClientClosed):
        await client.fetch(text, "late")
    with pytest.raises(RecaderoError, match="only be entered once"):
        async with client:
            pytest.fail("reopened")


async def test_nested_middleware_fetch_fails_immediately_and_does_not_break_later_calls():
    client = Client(config=ONE_SLOT, sessionmaker_factory=lambda _: MemorySession)

    @client.middleware
    def guard(config: Config) -> RequestMiddleware:
        assert config is ONE_SLOT

        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            if request.url.endswith("outer"):
                await client.fetch(text, "inner")
            return await call_next(request)

        return middleware

    async with client:
        with pytest.raises(RecaderoError, match="holding a request slot"):
            await client.fetch(text, "outer")
        assert await client.fetch(text, "ok") == "{}"


async def test_close_waits_for_cleanup_before_closing_session():
    session = PushbackSession()
    started = asyncio.Event()
    cleaned = asyncio.Event()

    async def parse(response: Response) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            assert not session.closed
            cleaned.set()

    async with Client(sessionmaker_factory=lambda _: lambda: session) as client:
        task = asyncio.create_task(client.fetch(lambda: Call(Request(API), parse)))
        await started.wait()
    assert session.closed
    assert cleaned.is_set()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_cancellation_during_context_exit_waits_for_the_session():
    closing = asyncio.Event()
    release = asyncio.Event()

    class SlowClose(PushbackSession):
        async def _close_client(self):
            closing.set()
            await release.wait()
            await super()._close_client()

    session = SlowClose()

    async def run():
        async with Client(sessionmaker_factory=lambda _: lambda: session):
            pass

    task = asyncio.create_task(run())
    await closing.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert session.closed


async def test_error_on_close_does_not_hide_a_body_failure():
    class BadClose(MemorySession):
        async def _close_client(self):
            raise OSError("close failed")

    with pytest.raises(OSError, match="close failed"):
        async with Client(sessionmaker_factory=lambda _: BadClose):
            pass
    with pytest.raises(ValueError, match="body failed"):
        async with Client(sessionmaker_factory=lambda _: BadClose):
            raise ValueError("body failed")


async def test_borrowed_http_client_stays_open():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, text="ok"))) as http:
        with pytest.raises(ValueError, match="mutually exclusive"):
            Client(http_client=http, sessionmaker_factory=lambda _: MemorySession)
        async with Client(http_client=http) as client:
            assert await client.fetch(text, "item") == "ok"
        assert not http.is_closed


@pytest.mark.parametrize("backend", list(HttpBackend))
async def test_http_retry_auth_failure_and_post(backend: HttpBackend):
    sent: list[tuple[str, str]] = []

    async def handle(request: web.Request) -> web.Response:
        sent.append((request.path, request.headers["Authorization"]))
        if request.path == "/auth":
            raise web.HTTPUnauthorized
        if request.method == "POST" or len(sent) == 1:
            raise web.HTTPServiceUnavailable
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_route("*", "/{name}", handle)
    config = Config(session=SessionConfig(http_backend=backend, retry=RETRIES))
    token = 0

    def endpoint(path: str, method: str = "GET") -> Call[str]:
        nonlocal token
        token += 1
        return Call(
            Request(str(server.make_url(path)), method=method, headers={"Authorization": str(token)}), parse_text
        )

    async with TestServer(app) as server, Client(config=config) as client:
        assert await client.fetch(endpoint, "/retry") == "ok"
        with pytest.raises(HTTPException) as auth:
            await client.fetch(endpoint, "/auth")
        assert auth.value.status_code == 401
        with pytest.raises(HTTPException) as write:
            await client.fetch(endpoint, "/write", "POST")
        assert write.value.status_code == 503
        assert await client.fetch(endpoint, "/ok") == "ok"
    assert sent == [("/retry", "2"), ("/retry", "3"), ("/auth", "5"), ("/write", "7"), ("/ok", "9")]


async def _typing(client: Client, api: Api):
    assert_type(await client.fetch(api.get_text, path="x"), str)
    await client.fetch(api.get_text, 1)  # type: ignore[reportArgumentType]
    await client.fetch(api.get_text)  # type: ignore[reportCallIssue]
    await client.fetch(api.get_text, "x", extra=True)  # type: ignore[reportCallIssue]
    await client.fetch(parse_text)  # type: ignore[reportArgumentType]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("replay", [False, True])
async def test_post_redirect_requires_replay_permission(status: int, replay: bool):
    sent: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request.method)
        if len(sent) == 1:
            return httpx.Response(status, headers={"Location": "/fund"})
        return httpx.Response(200, text="done")

    def fund() -> Call[str]:
        return Call(Request(API + "/fund", method="POST", retryable=replay), parse_text)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http, Client(http_client=http) as client:
        if replay:
            assert await client.fetch(fund) == "done"
            assert sent == ["POST", "POST" if status in (307, 308) else "GET"]
        else:
            with pytest.raises(HTTPException) as exc_info:
                await client.fetch(fund)
            assert exc_info.value.status_code == status
            assert sent == ["POST"]


@pytest.mark.parametrize("backend", list(HttpBackend))
async def test_default_post_does_not_follow_redirects_on_any_backend(backend: HttpBackend):
    paths: list[str] = []

    async def handle(request: web.Request) -> web.Response:
        paths.append(request.path)
        if request.path == "/write":
            raise web.HTTPTemporaryRedirect(location="/again")
        return web.Response(text="duplicate")

    app = web.Application()
    app.router.add_route("*", "/{name}", handle)
    config = Config(session=SessionConfig(http_backend=backend))

    async with TestServer(app) as server, Client(config=config) as client:

        def write(redirects: bool) -> Call[str]:
            return Call(Request(str(server.make_url("/write")), method="POST", allow_redirects=redirects), parse_text)

        with pytest.raises(HTTPException) as exc_info:
            await client.fetch(write, redirects=True)
        assert exc_info.value.status_code == 307
        await client.fetch(write, redirects=False)

    assert paths == ["/write", "/write"]


def _typing_borrowed_clients(aio: ClientSession, hx: httpx.AsyncClient, hx2: httpx2.AsyncClient):
    Client(http_client=aio)
    Client(http_client=hx)
    Client(http_client=hx2)


@pytest.mark.parametrize("method", ["PUT", "DELETE", "POST", "GET"])
@pytest.mark.parametrize("borrowed", [False, True])
async def test_disconnect_after_receiving_body_does_not_replay(method: str, borrowed: bool):
    sent: list[tuple[str, bytes]] = []
    observed: list[str] = []

    async def disconnect(request: web.Request) -> web.Response:
        sent.append((request.method, await request.read()))
        if len(sent) == 1:
            assert request.transport is not None
            request.transport.close()
        return web.Response(text="duplicate")

    async def observe(request: ClientRequest, handler: ClientHandlerType) -> ClientResponse:
        observed.append(request.method)
        return await handler(request)

    app = web.Application()
    app.router.add_route("*", "/item", disconnect)
    config = Config(session=SessionConfig(http_backend=HttpBackend.AIOHTTP, retry=NO_RETRIES))
    async with TestServer(app) as server, ClientSession(middlewares=(observe,)) as http:
        url = str(server.make_url("/item"))

        def endpoint() -> Call[str]:
            return Call(Request(url, method=method, data=b"body", retryable=False), parse_text)

        async with Client(config=config, http_client=http if borrowed else None) as client:
            with pytest.raises(ConnectionFailed):
                await client.fetch(endpoint)
        assert sent == [(method, b"body")]
        assert observed == ([method] if borrowed else [])
        assert not http.closed


async def test_aiohttp_disconnect_retries_through_the_endpoint():
    tokens: list[str] = []

    async def disconnect(request: web.Request) -> web.Response:
        tokens.append(request.headers["Authorization"])
        if len(tokens) == 1:
            assert request.transport is not None
            request.transport.close()
        return web.Response(text="done")

    app = web.Application()
    app.router.add_put("/item", disconnect)
    config = Config(session=SessionConfig(http_backend=HttpBackend.AIOHTTP, retry=RETRIES))
    async with TestServer(app) as server, Client(config=config) as client:
        url = str(server.make_url("/item"))

        def update() -> Call[str]:
            headers = {"Authorization": f"token-{len(tokens)}"}
            return Call(Request(url, method="PUT", headers=headers, retryable=True), parse_text)

        assert await client.fetch(update) == "done"
    assert tokens == ["token-0", "token-1"]


async def test_fetch_on_another_event_loop_fails_before_building_the_request():
    session = MemorySession()
    built = []

    def endpoint() -> Call[str]:
        built.append(True)
        return text("wrong-loop")

    async with Client(sessionmaker_factory=lambda _: lambda: session) as client:
        with pytest.raises(RecaderoError, match="another event loop"):
            await asyncio.to_thread(asyncio.run, client.fetch(endpoint))
        assert not built
        assert await client.fetch(text, "local") == "{}"
    assert session.paths == ["local"]


async def test_repeated_exit_does_not_close_the_transport_twice():
    class Session(MemorySession):
        closes = 0

        async def _close_client(self):
            self.closes += 1
            await super()._close_client()

    session = Session()
    async with Client(sessionmaker_factory=lambda _: lambda: session) as client:
        await client.fetch(text, "first")
    await client.__aexit__(None, None, None)
    assert session.closes == 1
