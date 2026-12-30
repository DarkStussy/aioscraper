import asyncio
import gc
import traceback
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated

import pytest
from aiohttp import ClientSession, DummyCookieJar, web
from aiohttp.test_utils import TestServer

from recadero import Client, api
from recadero.config import Config, HttpBackend, SchedulerConfig, SessionConfig
from recadero.exceptions import ClientException, ConnectionFailed, DNSError, ProxyError, TransportTimeout
from tests.conftest import HTTP_BACKENDS
from tests.helpers import wait_for
from tests.mocks import make_response
from tests.test_api import Account, Seller, service
from tests.test_calls import API, NO_RETRIES, MemorySession


def config(backend, *, trust_env=False):
    return Config(
        session=SessionConfig(http_backend=HttpBackend(backend), trust_env=trust_env, retry=NO_RETRIES),
        scheduler=SchedulerConfig(concurrent_requests=24),
    )


@dataclass(repr=False)
class Refreshable(Account):
    exchange: Callable[[Client, Account], Awaitable[None]]

    async def renew(self, client: Client) -> None:
        await self.exchange(client, self)


@service(API)
class OAuth(api.Api[Refreshable]):
    @api.get("shops/{shop}")
    async def get(self, shop: str) -> int:
        raise NotImplementedError

    @api.post("shops")
    async def create(self) -> int:
        raise NotImplementedError

    @api.put("shops")
    async def put(self) -> int:
        raise NotImplementedError

    @api.patch("shops")
    async def patch(self) -> int:
        raise NotImplementedError

    @api.delete("shops")
    async def delete(self) -> int:
        raise NotImplementedError


@pytest.mark.parametrize("backend", HTTP_BACKENDS)
async def test_twenty_concurrent_401_share_one_renewal_across_instances_and_verbs(backend):
    requests = Counter()
    renewals = []
    ready = asyncio.Event()

    async def serve(request):
        token = request.headers["Authorization"]
        requests[token, request.method] += 1
        if token == account.key and not renewals:
            if sum(requests.values()) == 20:
                ready.set()
            await ready.wait()
            return web.json_response({}, status=401)
        return web.json_response(7)

    async def renew(client: Client, user: Account):
        renewals.append(user)
        user.key = "fresh"

    account = Refreshable("expired", renew)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", serve)
    async with TestServer(app) as server, Client(config=config(backend)) as client:
        calls = []
        for _ in range(4):
            seller = OAuth(client, account, base_url=str(server.make_url("/")))
            calls.extend([seller.get("x"), seller.create(), seller.put(), seller.patch(), seller.delete()])
        assert await asyncio.wait_for(asyncio.gather(*calls), 15) == [7] * 20
    assert renewals == [account]
    assert requests == Counter(
        {(t, v): 4 for t in ("fresh", "expired") for v in ("GET", "POST", "PUT", "PATCH", "DELETE")}
    )


async def test_cancelled_waiter_does_not_cancel_refresh():
    started = asyncio.Event()
    resume = asyncio.Event()
    users = []

    async def renew(client: Client, user: Account):
        users.append(user)
        started.set()
        await resume.wait()
        user.key = "fresh"

    session = MemorySession(body=b"7", statuses={"shops": [401, 401]})
    account = Refreshable("stale", renew)
    async with Client(sessionmaker_factory=lambda _: lambda: session) as client:
        store = OAuth(client, account)
        task = asyncio.create_task(store.put())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        del task
        await asyncio.sleep(0)
        gc.collect()  # No waiter retains the in-progress refresh now.
        other = asyncio.create_task(store.delete())
        await wait_for(lambda: len(session.sent) == 2)
        resume.set()
        assert await other == 7
    assert users == [account]
    assert session.tokens == ["stale", "stale", "fresh"]


@pytest.mark.parametrize("fail", [True, False])
async def test_refresh_failure_and_second_401_stop(fail):
    async def renew(client: Client, user: Account):
        if fail:
            raise OSError("exchange failed")
        user.key = "fresh"

    session = MemorySession(body=b"7", statuses={"shops": [401, 401]})
    async with Client(sessionmaker_factory=lambda _: lambda: session) as client:
        if fail:
            with pytest.raises(RuntimeError, match=r"OAuth\.patch") as error:
                await OAuth(client, Refreshable("old", renew)).patch()
            assert isinstance(error.value.__cause__, OSError)
            assert session.tokens == ["old"]
        else:
            with pytest.raises(api.ApiError) as err:
                await OAuth(client, Refreshable("old", renew)).patch()
            assert err.value.status_code == 401
            assert session.tokens == ["old", "fresh"]


@service(API, error=lambda status, data: api.Problem(code=data["error"]))
class Tokens(api.PublicApi):
    @api.post("token")
    async def exchange(self, data: api.Body[dict[str, str]]) -> str:
        raise NotImplementedError


@pytest.mark.parametrize("failure", [api.ApiError, ConnectionFailed, DNSError, ProxyError, TransportTimeout])
async def test_renew_keeps_typed_exchange_failure(failure):
    class Session(MemorySession):
        def _answer(self, request):
            if request.url != f"{API}/token":
                return super()._answer(request)
            if failure is api.ApiError:
                return make_response(
                    b'{"error":"invalid_grant","refresh_token":"private-grant"}',
                    status=400,
                    url=request.url,
                    method=request.method,
                    headers={"X-Request-Id": "123", "Authorization": "private-grant"},
                )
            raise failure(request.url, request.method, "could not use private-grant")

    async def renew(client: Client, user: Account):
        try:
            await Tokens(client).exchange({"refresh_token": "private-grant"})
        except ClientException as exc:
            exc.add_note("private-note")
            if isinstance(exc, api.ApiError):
                exc.body["error"] = "private-edit"
            raise

    session = Session(statuses={"shops": [401]})
    async with Client(config=config("aiohttp"), sessionmaker_factory=lambda _: lambda: session) as client:
        with pytest.raises(RuntimeError, match="token refresh failed") as err:
            await OAuth(client, Refreshable("expired", renew)).create()

    assert session.paths == ["shops", "token"]
    cause = err.value.__cause__
    assert isinstance(cause, (api.ApiError, ConnectionFailed, TransportTimeout))
    assert type(cause) is failure
    assert cause.url == "Tokens.exchange"
    assert cause.method == "POST"
    if isinstance(cause, api.ApiError):
        assert cause.status_code == 400
        assert cause.code == cause.problem.code == "invalid_grant"
        assert cause.body == {"error": "invalid_grant", "refresh_token": "[redacted]"}
        assert cause.headers["Authorization"] == "[redacted]"
        assert cause.headers["X-Request-Id"] == "123"
    assert cause.__traceback__ is None
    assert cause.__cause__ is None
    assert cause.__context__ is None
    assert err.value.__context__ is None
    assert "private-" not in "".join(traceback.format_exception(err.value))


@pytest.mark.parametrize("failure", [api.ApiError, ConnectionFailed, TransportTimeout, ValueError])
async def test_renew_hides_untrusted_exceptions_even_with_the_same_type(failure):
    def exchange():
        if failure is api.ApiError:
            raise api.ApiError("private-url", "POST", 400, {}, "private-text")
        if failure is ValueError:
            raise ValueError("private-text")
        raise failure("private-url", "POST", "private-text")

    async def renew(client: Client, user: Account):
        exchange()

    session = MemorySession(statuses={"shops": [401]})
    async with Client(sessionmaker_factory=lambda _: lambda: session) as client:
        with pytest.raises(RuntimeError, match="token refresh failed") as err:
            await OAuth(client, Refreshable("expired", renew)).create()
    cause = err.value.__cause__
    assert cause is not None
    assert not isinstance(cause, ClientException)
    assert failure.__name__ in str(cause)
    assert "test_api_http.py:" in str(cause)
    assert "in exchange" in str(cause)
    assert cause.__traceback__ is None
    assert err.value.__context__ is None
    assert "private-" not in "".join(traceback.format_exception(err.value))


@pytest.mark.parametrize("backend", HTTP_BACKENDS)
async def test_get_follows_only_same_origin(backend):
    class Store(Seller):
        @api.post("shops")
        async def create(self) -> int:
            raise NotImplementedError

    seen = []

    async def foreign(request):
        seen.append("foreign")
        return web.json_response(0)

    async def serve(request):
        seen.append((request.path_qs, request.headers["Authorization"]))
        if request.path == "/final":
            return web.json_response(7)
        target = {
            "/shops/start": "../next?x=2",
            "/next": str(server.make_url("/final")),
            "/shops/cross": str(other.make_url("/")),
            "/shops/user": "http://name@" + request.host + "/final",
            "/shops/bad": "http://[",
            "/shops/loop": "/shops/loop",
            "/shops": "/final",
        }[request.path]
        return web.Response(status=307, headers={"Location": target})

    app, remote = web.Application(), web.Application()
    app.router.add_route("*", "/{tail:.*}", serve)
    remote.router.add_get("/", foreign)
    async with TestServer(remote) as other, TestServer(app) as server, Client(config=config(backend)) as client:
        store = Store(client, Account("session-key"), base_url=str(server.make_url("/")))
        assert await store.get("start") == 7
        assert seen == [(p, "session-key") for p in ("/shops/start?page=1", "/next?x=2", "/final")]
        for item in ("cross", "user", "bad"):
            with pytest.raises(api.ApiError) as blocked:
                await store.get(item)
            assert blocked.value.status_code == 307
        with pytest.raises(api.ApiError):
            await store.create()
        with pytest.raises(ClientException):
            await store.get("loop")
    assert "foreign" not in seen


@service("http://origin.invalid")
class Public(api.PublicApi):
    @api.get("public")
    async def read(self, token: Annotated[str, api.Query("key", secret=True)]) -> int:
        raise NotImplementedError


@pytest.mark.parametrize("backend", [*HTTP_BACKENDS, "borrowed"])
async def test_trust_env_uses_proxy_without_netrc(backend, monkeypatch, tmp_path):
    seen = []

    async def proxy(request):
        seen.append(
            (request.raw_path, request.headers.get("Authorization"), request.headers.get("Proxy-Authorization"))
        )
        return web.json_response(7)

    app = web.Application()
    app.router.add_get("/{tail:.*}", proxy)
    netrc = tmp_path / ".netrc"
    netrc.write_text("machine origin.invalid login alice password test\nmachine 127.0.0.1 login bob password test\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))
    for key in ("HTTP_PROXY", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
    async with TestServer(app) as server:
        monkeypatch.setenv("http_proxy", str(server.make_url("/")))
        if backend == "borrowed":
            async with ClientSession(trust_env=True, cookie_jar=DummyCookieJar()) as raw:
                async with Client(http_client=raw) as client:
                    assert await Public(client).read("abc") == 7
                assert not raw.closed
        else:
            async with Client(config=config(backend, trust_env=True)) as client:
                assert await Public(client).read("abc") == 7
    assert seen == [("http://origin.invalid/public?key=abc", None, None)]


async def test_aiohttp_trust_env_respects_no_proxy(monkeypatch):
    visits = []

    def app(name):
        async def handler(request):
            visits.append(name)
            return web.json_response(7)

        application = web.Application()
        application.router.add_get("/{tail:.*}", handler)
        return application

    async with TestServer(app("origin")) as origin, TestServer(app("proxy")) as proxy:
        monkeypatch.setenv("http_proxy", str(proxy.make_url("/")))
        monkeypatch.setenv("no_proxy", origin.host)
        monkeypatch.setenv("NO_PROXY", origin.host)
        async with Client(config=config("aiohttp", trust_env=True)) as client:
            assert await Public(client, base_url=str(origin.make_url("/"))).read("abc") == 7
    assert visits == ["origin"]


@pytest.mark.parametrize(
    ("target", "allowed"),
    [
        ("https://api.test.com:443/final", True),
        ("https://:pass@api.test.com/final", False),
        ("http://api.test.com/final", False),
        ("https://other.invalid/final", False),
    ],
)
async def test_redirect_origin_uses_effective_port_and_rejects_userinfo(target, allowed):
    from tests.mocks import make_response

    class Session(MemorySession):
        def _answer(self, request):
            if request.url.endswith("/final"):
                return make_response(b"7")
            return make_response(status=302, headers={"Location": target})

    session = Session()
    async with Client(sessionmaker_factory=lambda _: lambda: session) as client:
        op = Seller(client, Account("private")).get("go")
        if allowed:
            assert await op == 7
            assert session.paths == ["shops/go", "final"]
        else:
            with pytest.raises(api.ApiError):
                await op
            assert session.paths == ["shops/go"]
