import logging
from dataclasses import dataclass, replace
from typing import Any, assert_type

import httpx
import httpx2
import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from recadero import Call, Client, Limit, Recadero, Request, Response, Schedule, api, run
from recadero.config import Config, HttpBackend, SchedulerConfig, SessionConfig
from recadero.exceptions import ClientException
from tests.conftest import HTTP_BACKENDS
from tests.test_calls import API, RETRIES, MemorySession


class Codec:
    def load(self, data: Any, tp: Any) -> Any:
        if type(data) is not tp:
            raise ValueError
        return data

    def dump(self, data: Any, tp: Any) -> Any:
        return data


@dataclass(repr=False)
class Account(api.Auth):
    key: str

    def headers(self) -> dict[str, str]:
        return {"Authorization": self.key}

    def limit_key(self) -> str:
        return self.key


service = api.ServiceBuilder(Codec())


class Shops(api.Api[Account]):
    @api.get("shops/{shop}")
    async def get(self, shop: str, *, page: int = 1) -> int:
        raise NotImplementedError


@service(API)
class Seller(Shops):
    pass


async def test_endpoint_bodies_allow_ellipsis_and_pass() -> None:
    class Items(Seller):
        @api.get("items/{item_id}")
        async def item(self, item_id: int) -> int: ...  # type: ignore[empty-body]

        @api.delete("items/{item_id}")
        async def remove(self, item_id: int) -> None:
            pass

    session = MemorySession(body=b"7")
    async with Client(sessionmaker_factory=lambda _: lambda: session) as client:
        items = Items(client, Account("one"))
        assert assert_type(await items.item(7), int) == 7
        await items.remove(8)
    assert session.sent == [("items/7", "one"), ("items/8", "one")]


async def test_custom_transport_receives_authenticated_http_requests_without_setup():
    session = MemorySession(body=b"7")
    async with Client(sessionmaker_factory=lambda _: lambda: session) as client:
        seller = Seller(client, Account("one"))
        assert assert_type(await seller.get("a/b"), int) == 7
        assert assert_type(await client.fetch(Seller.get, Account("two"), "c"), int) == 7
    assert session.sent == [("shops/a%2Fb", "one"), ("shops/c", "two")]


@pytest.mark.parametrize("backend", HTTP_BACKENDS)
async def test_typed_requests_neither_send_nor_store_cookies(backend):
    cookies = []

    async def serve(request):
        cookies.append(request.headers.get("Cookie"))
        response = web.json_response(7)
        response.set_cookie("account", request.match_info["user"], path="/")
        return response

    app = web.Application()
    app.router.add_get("/shops/{user}", serve)
    async with TestServer(app) as server:
        root = str(server.make_url("/")).rstrip("/")

        class Local(Seller, base_url=root):
            pass

        def ordinary(user: str):
            return Call(Request(f"{root}/shops/{user}"), Response.read)

        config = Config(session=SessionConfig(http_backend=HttpBackend(backend)))
        async with Client(config=config) as client:
            await client.fetch(ordinary, "normal")
            await Local(client, Account("a")).get("a")
            await client.fetch(Local.get, Account("b"), "b")
            await client.fetch(ordinary, "after")
    assert cookies[:3] == [None, None, None]
    # aiohttp refuses cookies from IPs even for ordinary requests.
    assert cookies[3] == (None if backend == "aiohttp" else "account=normal")


async def test_borrowed_session_with_cookies_fails_before_network():
    async with ClientSession() as session:
        async with Client(http_client=session) as client:
            with pytest.raises(ClientException, match="cookie"):
                await Seller(client, Account("a")).get("one")
        assert not session.closed


def test_request_type_hints_resolve_for_dependency_injection():
    from typing import get_type_hints

    from recadero.types import RequestMiddleware

    assert get_type_hints(Request)["middleware"] == RequestMiddleware | None


@pytest.mark.parametrize("value", ["", ".", ".."])
def test_path_is_one_segment(value):
    with pytest.raises(ValueError, match=r"Seller\.get: shop"):
        Seller.get(Account("a"), value)


def test_checks_schemas_on_declaration():
    with pytest.raises(TypeError, match=r"Bad\.remove: missing"):

        class Bad(Seller):
            @api.delete("shops/{missing}")
            async def remove(self, shop: str) -> None:
                raise NotImplementedError

    with pytest.raises(TypeError, match=r"Open\.read: limit"):

        @service(API)
        class Open(api.PublicApi):
            @api.get("shops", limit=Limit.concurrent("shops.total", max_in_flight=2))
            async def read(self) -> int:
                raise NotImplementedError

    with pytest.raises(TypeError, match=r"Wrong\.update: body"):

        class Wrong(Seller):
            @api.post("shops")
            async def update(self, body: api.Form[str]) -> None:
                raise NotImplementedError


async def test_outer_middleware_cannot_replace_the_dispatch_guard():
    session = MemorySession(body=b"1")
    client = Client(sessionmaker_factory=lambda _: lambda: session)

    @client.middleware
    def move():
        async def change(call_next, request):
            return await call_next(replace(request, url="https://other.invalid", middleware=None))

        return change

    async with client:
        with pytest.raises(ValueError, match="changed request"):
            await client.fetch(Seller.get, Account("one"), "item")
    assert not session.sent


async def test_retry_rebuilds_headers_and_preserves_call_options():
    session = MemorySession(body=b"7", statuses={"shops/x": [503], "shops/y": [503]})
    user = Account("old")
    client = Client(config=Config(session=SessionConfig(retry=RETRIES)), sessionmaker_factory=lambda _: lambda: session)

    @client.middleware
    def rotate():
        async def watch(call_next, request):
            user.key = "fresh"
            return await call_next(request)

        return watch

    async with client:
        seller = Seller(client, user)
        assert await seller.get("x") == 7
        with pytest.raises(api.ApiError):
            await seller.get.options(retryable=False).options(priority=-1)("y")
    assert session.sent == [("shops/x", "old"), ("shops/x", "fresh"), ("shops/y", "fresh")]


async def test_scheduled_methods_use_account_and_hide_token_from_response(caplog):
    class Bot(api.Auth):
        def auth_segment(self) -> str:
            return "private"

    @service(API)
    class Bots(api.Api[Bot]):
        @api.get("shops/{shop}")
        async def get(self, shop: str) -> int:
            raise NotImplementedError

    session = MemorySession(body=b"7")
    app = Recadero(sessionmaker_factory=lambda _: lambda: session)
    received = []
    caplog.set_level(logging.DEBUG, logger="recadero")

    @app.on(Bots.get)
    async def save(value: int, response: Response, request: Request):
        received.append((value, response.url, repr(request), repr(response)))

    @app.entrypoint
    async def go(schedule: Schedule):
        await schedule(Bots.get, Bot(), "x")

    assert (await run(app)).ok
    assert session.paths == ["private/shops/x"]
    assert received[0][:2] == (7, API + "/shops/x")
    assert "private" not in repr(received) + caplog.text


async def test_decode_error_sanitizes_cause():
    session = MemorySession(body=b'"sensitive"')
    async with Client(sessionmaker_factory=lambda _: lambda: session) as client:
        with pytest.raises(api.DecodeError, match=r"Seller\.get") as err:
            await client.fetch(Seller.get, Account("a"), "item")
    assert err.value.__cause__ is not None
    assert "sensitive" not in repr(err.value)


async def test_refresh_releases_slot_and_shares_generation():
    count = 0

    class Refreshable(Account):
        async def renew(self, client: Client) -> None:
            nonlocal count
            count += 1
            await client.fetch(Seller.get, Account("public"), "exchange")
            self.key = "updated"

    @service(API)
    class OAuth(api.Api[Refreshable]):
        @api.get("shops/{shop}")
        async def get(self, shop: str) -> int:
            raise NotImplementedError

    session = MemorySession(body=b"7", statuses={"shops/x": [401]})
    client = Client(
        config=Config(scheduler=SchedulerConfig(concurrent_requests=1)),
        sessionmaker_factory=lambda _: lambda: session,
    )
    async with client:
        assert await OAuth(client, Refreshable("old")).get("x") == 7
    assert count == 1
    assert session.tokens == ["old", "public", "updated"]


@pytest.mark.parametrize("implementation", [httpx, httpx2])
async def test_borrowed_httpx_cookie_policy(implementation):
    async def reply(request):
        assert "Cookie" not in request.headers
        return implementation.Response(200, json=7, headers={"Set-Cookie": "id=private"})

    async with implementation.AsyncClient(
        transport=implementation.MockTransport(reply), cookies=api.NoCookies()
    ) as raw:
        async with Client(http_client=raw) as client:
            assert await Seller(client, Account("a")).get("item") == 7
        assert not raw.cookies
        assert not raw.is_closed


async def test_attempt_cannot_be_substituted_by_same_path_on_another_account():
    session = MemorySession(body=b"7")
    client = Client(sessionmaker_factory=lambda _: lambda: session)

    @client.middleware
    def swap():
        async def change(call_next, request):
            return await call_next(Seller.get(Account("other"), "x", page=3).request)

        return change

    async with client:
        with pytest.raises(ValueError, match="changed request"):
            await client.fetch(Seller.get, Account("original"), "x")
    assert not session.sent


async def test_custom_transport_exception_cannot_expose_wire_credentials():
    class Broken(MemorySession):
        def make_request(self, request):
            raise RuntimeError(str(request.headers))

    async with Client(sessionmaker_factory=lambda _: Broken) as client:
        with pytest.raises(ClientException, match=r"Seller\.get") as err:
            await client.fetch(Seller.get, Account("private"), "x")
    assert err.value.__cause__ is not None
    assert "private" not in repr(err.value)


async def test_documented_example_without_network():
    from examples.account_api import Account as Reader
    from examples.account_api import GitHub

    session = MemorySession(body=b'{"full_name":"python/cpython"}')
    async with Client(sessionmaker_factory=lambda _: lambda: session) as client:
        api_client = GitHub(client, Reader("reader", "private"))
        reply = await api_client.repo("python", "cpython")
    assert reply.value is not None
    assert reply.value.full_name == "python/cpython"
    assert session.tokens == ["Bearer private"]


@pytest.mark.parametrize("implementation", [httpx, httpx2])
async def test_borrowed_default_httpx_jar_is_rejected(implementation):
    async with implementation.AsyncClient() as raw, Client(http_client=raw) as client:
        with pytest.raises(ClientException, match="cookie"):
            await Seller(client, Account("key")).get("x")


@pytest.mark.parametrize("backend", HTTP_BACKENDS)
async def test_limited_api_on_borrowed_client(backend):
    from aiohttp import DummyCookieJar

    async def serve(request):
        return web.json_response(7)

    @service(API, limit=Limit.concurrent("seller.total", max_in_flight=1))
    class Limited(Shops):
        pass

    app = web.Application()
    app.router.add_get("/shops/x", serve)
    make_client = {"httpx": httpx.AsyncClient, "httpx2": httpx2.AsyncClient}
    raw = (
        ClientSession(cookie_jar=DummyCookieJar())
        if backend == "aiohttp"
        else make_client[backend](cookies=api.NoCookies())
    )
    async with raw, TestServer(app) as server, Client(http_client=raw) as client:
        bound = Limited(client, Account("key"), base_url=str(server.make_url("/")))
        assert await bound.get("x") == 7
