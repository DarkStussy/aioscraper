import asyncio
import traceback
from collections import Counter
from dataclasses import dataclass
from inspect import signature
from typing import assert_type

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from recadero import Call, Client, Limit, LimitError, Recadero, Schedule, api, run
from tests.conftest import HTTP_BACKENDS
from tests.test_api import Account, Seller, service
from tests.test_api_declarations import unchecked
from tests.test_api_http import Public, config


@dataclass(repr=False)
class Credentials(api.Auth):
    value: str = "old"
    renewals: int = 0
    reads: int = 0

    def headers(self) -> dict[str, str]:
        self.reads += 1
        return {"Authorization": f"Bearer {self.value}", "X-Key": self.value}

    def auth_segment(self) -> str:
        self.reads += 1
        return f"key-{self.value}"

    def limit_key(self) -> str:
        self.reads += 1
        return "user:7"

    async def renew(self, client: Client) -> None:
        self.renewals += 1
        await asyncio.sleep(0)
        self.value = "new"


quota = Limit.concurrent("demo.total", max_in_flight=40)


@service("https://example.test", limit=quota, anonymous_key="ip:egress")
class Mixed(api.Api[Credentials | None]):
    @api.get("public/{name}", auth="none")
    async def public(self, name: str) -> bytes:
        raise NotImplementedError

    @api.get("read/{name}", auth="optional")
    async def read(self, name: str) -> bytes:
        raise NotImplementedError

    @api.post("write/{name}")
    async def write(self, name: str) -> bytes:
        raise NotImplementedError

    @api.get("private/{name}", auth="required")
    async def private(self, name: str) -> bytes:
        raise NotImplementedError


@pytest.fixture(params=HTTP_BACKENDS)
async def net(request):
    log = []
    ready = asyncio.Event()
    count = 0

    async def handle(req):
        nonlocal count
        log.append((req.path, req.headers.get("Authorization"), req.headers.get("X-Key")))
        if req.path.endswith("/deny"):
            return web.json_response({"message": "no"}, status=401)
        if req.path.startswith("/key-old/") and "/race" in req.path:
            count += 1
            if count == 20:
                ready.set()
            await asyncio.wait_for(ready.wait(), 12)
            return web.json_response({"message": "expired"}, status=401)
        if req.path.endswith("/redirect"):
            raise web.HTTPFound("/public/target")
        return web.Response(body=b"ok")

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    async with TestServer(app, access_log=None) as server:
        root = str(server.make_url("/")).rstrip("/")

        class Local(Mixed, base_url=root):
            pass

        yield Local, log, config(request.param)


def test_context_and_signatures():
    with pytest.raises(TypeError):
        unchecked(Mixed)(Client())
    with pytest.raises(TypeError, match="Credentials"):
        Mixed(Client(), unchecked(Account("foreign")))
    with pytest.raises(TypeError, match=r"Mixed\.write: auth"):
        unchecked(Mixed.write)(None, "missing")
    assert_type(Mixed.read(None, "name"), Call[bytes])
    assert_type(Mixed.write(Credentials(), "name"), Call[bytes])
    assert signature(Mixed.write).parameters["account"].annotation is Credentials
    assert signature(Mixed.read).parameters["account"].annotation == Credentials | None
    assert signature(Mixed.write).return_annotation == Call[bytes]
    assert signature(Mixed(Client(), None).read).return_annotation is bytes


def test_invalid_declarations():
    with pytest.raises(TypeError, match=r"Typo\.bad: auth"):

        class Typo(Mixed):
            @api.get("x", auth=unchecked("optionl"))
            async def bad(self) -> bytes:
                raise NotImplementedError

    with pytest.raises(TypeError, match=r"NoToken\.bad: auth"):

        class NoToken(Public):
            @api.get("x", auth="required")
            async def bad(self) -> bytes:
                raise NotImplementedError

    with pytest.raises(TypeError, match=r"NeverGuest\.bad: auth"):

        class NeverGuest(Seller):
            @api.get("x", auth="optional")
            async def bad(self) -> bytes:
                raise NotImplementedError

    with pytest.raises(TypeError, match=r"NoKey\.read: limit: declare anonymous_key"):

        @service("https://example.test", limit=quota)
        class NoKey(api.Api[Credentials | None]):
            @api.get("x", auth="optional")
            async def read(self) -> bytes:
                raise NotImplementedError


def test_limits():
    credentials = Credentials()
    assert Mixed.public(credentials, "a").request.limit == (quota.by("ip:egress"),)
    assert Mixed.read(None, "a").request.limit == (quota.by("ip:egress"),)
    assert credentials.reads == 0
    assert Mixed.read(credentials, "a").request.limit == (quota.by("user:7"),)
    assert Mixed.write(credentials, "a").request.limit == (quota.by("user:7"),)


async def test_guest(net):
    local, log, settings = net
    async with Client(config=settings) as client:
        guest = local(client, None)
        with pytest.raises(TypeError, match=r"Local\.write: auth"):
            await guest.write("denied")
        with pytest.raises(TypeError, match=r"Local\.private: auth"):
            await client.fetch(local.private, None, "denied")
        assert not log
        assert await guest.read("open") == b"ok"
        assert await guest.public("open") == b"ok"
    assert log == [("/read/open", None, None), ("/public/open", None, None)]


async def test_public_and_optional_401(net):
    local, log, settings = net
    credentials = Credentials()
    async with Client(config=settings) as client:
        member = local(client, credentials)
        with pytest.raises(api.ApiError):
            await member.public.options(timeout=2)("deny")
        with pytest.raises(api.ApiError):
            await local(client, None).read("deny")
        assert (credentials.reads, credentials.renewals) == (0, 0)
        assert log == [("/public/deny", None, None), ("/read/deny", None, None)]
        with pytest.raises(api.ApiError):
            await member.read("deny")
        assert credentials.renewals == 1
        assert log[2:] == [
            ("/key-old/read/deny", "Bearer old", "old"),
            ("/key-new/read/deny", "Bearer new", "new"),
        ]


async def test_refresh_and_isolation(net):
    local, log, settings = net
    credentials = Credentials()
    async with Client(config=settings) as client:
        member = local(client, credentials)
        other = local(client, Credentials("other"))
        guest = local(client, None)
        calls = [(member.read if i % 2 else member.write)(f"race{i}") for i in range(20)]
        results = await asyncio.wait_for(
            asyncio.gather(*calls, member.public("open"), guest.read("open"), other.read("open")), 20
        )
    assert results == [b"ok"] * 23
    assert credentials.renewals == 1
    assert Counter((auth, key) for _, auth, key in log) == {
        ("Bearer old", "old"): 20,
        ("Bearer new", "new"): 20,
        (None, None): 2,
        ("Bearer other", "other"): 1,
    }
    assert {path for path, auth, _ in log if not auth} == {"/public/open", "/read/open"}


async def test_callbacks(net):
    local, log, settings = net
    app = Recadero(config=settings)
    received = []

    @app.on(local.read)
    async def receive(value: bytes):
        received.append(value)

    @app.entrypoint
    async def go(schedule: Schedule):
        await schedule(local.read, None, "guest")
        await schedule(local.read, Credentials("x"), "member")

    assert (await run(app)).ok
    assert received == [b"ok", b"ok"]
    assert sorted(log) == [("/key-x/read/member", "Bearer x", "x"), ("/read/guest", None, None)]


async def test_public_redirect(net):
    local, log, settings = net
    async with Client(config=settings) as client:
        assert await local(client, Credentials()).public("redirect") == b"ok"
    assert log == [("/public/redirect", None, None), ("/public/target", None, None)]


def test_empty_headers_do_not_fall_back():
    class Empty(Account):
        def headers(self):
            return {}

    with pytest.raises(ValueError, match="credentials produced no headers"):
        Seller.get(Empty(""), "org")


@pytest.mark.parametrize("hook", ["headers", "auth_segment", "limit_key"])
def test_hook_failure_names_the_innermost_location_without_source_or_values(hook):
    def read_secret(self):
        raise TypeError("private-text", self.value)

    class Broken(Credentials):
        pass

    setattr(Broken, hook, read_secret)
    credentials = Broken("private-key")
    with pytest.raises(ValueError, match=rf"Mixed\.read: {hook}: credential hook failed") as err:
        Mixed.read(credentials, "item")

    cause = err.value.__cause__
    assert isinstance(cause, TypeError)
    assert f"test_api_auth.py:{read_secret.__code__.co_firstlineno + 1} in read_secret" in str(cause)
    assert cause.__traceback__ is None
    assert err.value.__context__ is None
    assert "private-" not in "".join(traceback.format_exception(err.value))


def test_duplicate_auth_header_names_are_case_insensitive():
    class Duplicate(Account):
        def headers(self):
            return {"Authorization": self.key, "authorization": self.key}

    with pytest.raises(ValueError, match=r"Seller\.get: headers: .*duplicate") as err:
        Seller.get(Duplicate("private-key"), "org")
    assert "private-key" not in repr((err.value, err.value.__cause__))


def test_missing_limit_key_does_not_use_anonymous_quota():
    class MissingKey(Credentials):
        def limit_key(self) -> str:
            return unchecked(None)

    with pytest.raises(LimitError, match=r"Mixed\.read: limit_key"):
        Mixed.read(MissingKey(), "item")


@pytest.mark.parametrize("segment", ["", ".", "..", "a/b", "a?key=private-key"])
def test_invalid_auth_segment_is_rejected_before_dispatch(segment):
    class Invalid(Credentials):
        def auth_segment(self) -> str:
            return segment

    with pytest.raises(ValueError, match=r"Mixed\.read: auth_segment: expected one nonempty") as err:
        Mixed.read(Invalid(), "item")
    assert "private-key" not in repr((err.value, err.value.__cause__))


async def test_redirect_is_part_of_authenticated_request(net):
    local, log, settings = net
    async with Client(config=settings) as client:
        await local(client, Credentials()).private("redirect")
    # Same origin. There is no second descriptor lookup on redirect.
    assert log == [
        ("/key-old/private/redirect", "Bearer old", "old"),
        ("/public/target", "Bearer old", "old"),
    ]
