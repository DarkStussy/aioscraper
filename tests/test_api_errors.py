import json
from dataclasses import replace
from typing import Annotated, Any

import pytest

from recadero import Client, Request, api
from recadero.exceptions import HTTPException, ResponseTooLarge, TransportTimeout
from tests.mocks import make_response
from tests.test_api import Account, Codec, Seller, Shops, service
from tests.test_calls import API, MemorySession


class Bot(Account):
    def headers(self):
        return {"Authorization": "Bearer " + self.key, "X-Version": "v1"}

    def auth_segment(self) -> str:
        return "bot-segment"


class BotMethods(api.Api[Bot]):
    @api.post("items")
    async def items(
        self, cursor: Annotated[str, api.Query("cursor", secret=True)], data: api.Body[dict[str, str]]
    ) -> int:
        raise NotImplementedError


@service(API)
class Private(BotMethods):
    pass


async def test_error_retains_public_fields_and_sanitizes_cause(caplog):
    class Session(MemorySession):
        def _answer(self, request: Request):
            assert "bot-segment/items?cursor=abc%2Fdef" in request.url
            payload = {
                "code": "invalid_scope",
                "message": "cannot process access-123",
                "cursor": "abc/def",
                "details": [{"token": "returned-123", "field": "scope"}, "grant-123"],
                "version": "v1",
            }
            return make_response(
                json.dumps(payload).encode(),
                status=403,
                url=request.url,
                method="POST",
                headers={"ETag": "v1", "X-Link": request.url, "Authorization": "access-123"},
            )

    async with Client(sessionmaker_factory=lambda _: Session) as client:
        with pytest.raises(api.ApiError) as err:
            await Private(client, Bot("access-123")).items("abc/def", {"refresh_token": "grant-123"})
    failure = err.value
    assert failure.code == failure.problem.code == "invalid_scope"
    assert failure.headers["ETag"] == failure.body["version"] == "v1"
    assert failure.body["details"][0]["field"] == "scope"
    assert "cannot process" in str(failure)
    assert isinstance(failure.__cause__, HTTPException)
    diagnostic = repr(vars(failure)) + repr(vars(failure.__cause__)) + caplog.text
    for secret in ("access-123", "abc/def", "abc%2Fdef", "grant-123", "bot-segment", "returned-123"):
        assert secret not in diagnostic


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        (b'{"error":{"code":404}}', 404),
        (b'{"error_code":"missing"}', "missing"),
        (b'{"code":false}', None),
        (b"plain text", None),
    ],
)
async def test_http_code_fallback(payload, code):
    session = MemorySession(body=payload, statuses={"shops/x": [404]})
    async with Client(sessionmaker_factory=lambda _: lambda: session) as client:
        with pytest.raises(api.ApiError) as error:
            await Seller(client, Account("a")).get("x")
    assert error.value.code == code
    assert error.value.body == (json.loads(payload) if payload.startswith(b"{") else "plain text")


@pytest.mark.parametrize(
    ("delay", "expected"),
    [("2", "2.0"), ("NaN", "3"), ("bad", "3"), ("Fri, 02 Jan 2026 12:00:00 GMT", "Fri, 02 Jan 2026 12:00:00 +0000")],
)
async def test_error_hook_preserves_headers_and_retry_after(delay, expected):
    class Session(MemorySession):
        def _answer(self, request):
            return make_response(b'{"reason":"busy"}', status=409, headers={"Retry-After": delay})

    @service(API, error=lambda status, data: api.Problem(data["reason"], 3))
    class Service(Shops):
        pass

    async with Client(sessionmaker_factory=lambda _: Session) as client:
        with pytest.raises(api.ApiError) as error:
            await Service(client, Account("abc")).get("x")
    assert error.value.headers["Retry-After"] == expected
    assert error.value.code == "busy"


async def test_envelope_and_reply():
    def unwrap(data):
        if not data["ok"]:
            raise api.Problem("not_found", 1)
        return data["result"]

    @service(API, unwrap=unwrap)
    class Enveloped(Shops):
        @api.get("body")
        async def body(self) -> api.Reply[int | None]:
            raise NotImplementedError

        @api.get("raw")
        async def raw(self) -> bytes:
            raise NotImplementedError

    user = Account("auth")
    call = Enveloped.get(user, "item")
    assert await call.parse(make_response(b'{"ok":true,"result":7}')) == 7
    with pytest.raises(api.ApiError) as err:
        await call.parse(make_response(b'{"ok":false}'))
    assert err.value.status_code == 200
    assert err.value.body == {"ok": False}
    assert err.value.code == "not_found"
    assert isinstance(err.value.__cause__, api.Problem)
    reply = await Enveloped.body(user).parse(make_response(status=304, headers={"ETag": "v2"}))
    assert reply.value is None
    assert reply.headers["etag"] == "v2"
    assert await Enveloped.raw(user).parse(make_response(b"binary")) == b"binary"


class Invalid(ValueError):
    def errors(self):
        return [{"loc": ("items", 0, "id")}]


class FieldError(ValueError):
    field = "document.name"


class Unknown(ValueError):
    def errors(self):
        return []


@pytest.mark.parametrize(
    ("failure", "field"),
    [
        (Invalid("expected int"), "items.0.id"),
        (KeyError("title"), "title"),
        (Unknown(), "response"),
        (FieldError(), "document.name"),
    ],
)
async def test_decode_error_keeps_field_and_original_cause(failure, field):
    class Broken(Codec):
        def load(self, data: Any, tp: Any) -> Any:
            raise failure

    @api.ServiceBuilder(Broken())(API)
    class Shop(Shops):
        pass

    with pytest.raises(api.DecodeError) as err:
        await Shop.get(Account("test"), "x").parse(make_response(b"{}"))
    assert err.value.__cause__ is failure
    assert err.value.method == "Shop.get"
    assert err.value.field == field
    assert field in str(err.value)


async def test_read_limit_and_transport_keep_cause():
    with pytest.raises(ResponseTooLarge) as err:
        await Seller.get(Account("old"), "x").parse(make_response(b"123", max_body_size=1))
    assert err.value.limit == 1
    assert isinstance(err.value.__cause__, ResponseTooLarge)

    class Broken(MemorySession):
        def make_request(self, request):
            raise TransportTimeout(request.url, request.method, "timeout")

    async with Client(sessionmaker_factory=lambda _: Broken) as client:
        with pytest.raises(TransportTimeout) as timeout:
            await Seller(client, Account("old")).get.options(retryable=False)("x")
    assert isinstance(timeout.value.__cause__, TransportTimeout)


async def test_middleware_cannot_replace_auth():
    session = MemorySession()
    client = Client(sessionmaker_factory=lambda _: lambda: session)

    @client.middleware
    def inject():
        async def replace_header(call_next, request):
            return await call_next(replace(request, headers={"authorization": "other"}))

        return replace_header

    async with client:
        with pytest.raises(ValueError, match=r"Seller\.get: headers"):
            await Seller(client, Account("old")).get("x")
    assert not session.sent


def test_secret_query_dump_error_does_not_expose_input():
    class Failing(Codec):
        def dump(self, data: Any, tp: Any) -> Any:
            raise ValueError(f"unusable cursor {data}")

    @api.ServiceBuilder(Failing())(API)
    class Broken(BotMethods):
        pass

    with pytest.raises(ValueError, match=r"Broken\.items: cursor") as err:
        Broken.items(Bot("test"), "secret-cursor", {})
    assert "secret-cursor" not in repr(err.value.__cause__)


async def test_decode_cause_with_nested_secrets():
    class InvalidData(Codec):
        def load(self, data: Any, tp: Any) -> Any:
            try:
                int(str(data))
            except ValueError as exc:
                raise KeyError("user") from exc

    @api.ServiceBuilder(InvalidData())(API)
    class Broken(Shops):
        pass

    with pytest.raises(api.DecodeError) as err:
        await Broken.get(Account("test"), "x").parse(make_response(b'{"items":[{"access_token":"sensitive"}]}'))
    assert err.value.field == "user"
    assert err.value.__cause__ is not None
    assert err.value.__cause__.__cause__ is None


async def test_secret_csv_redacts_each_item_and_encoded_aliases():
    class Upper(Codec):
        def dump(self, data, tp):
            return data.upper()

    @api.ServiceBuilder(Upper())(API)
    class Keys(Shops):
        @api.get("items")
        async def items(self, ids: Annotated[list[str], api.Query(secret=True, csv=True)]) -> int:
            raise NotImplementedError

    class Session(MemorySession):
        def _answer(self, request):
            body = {"message": "invalid one-private", "TWO-PRIVATE": {"value": "two-private"}, "count": 2}
            return make_response(json.dumps(body).encode(), status=400, url=request.url)

    async with Client(sessionmaker_factory=lambda _: Session) as client:
        with pytest.raises(api.ApiError) as err:
            await Keys(client, Account("key")).items(["one-private", "two-private"])
    assert err.value.body["count"] == 2
    assert "private" not in repr(vars(err.value)).lower()
    assert "private" not in repr(err.value.__cause__).lower()


def test_body_and_form_dump_failures_redact_input_tokens():
    class Failing(Codec):
        def dump(self, data, tp):
            raise ValueError(f"validation failed for {data}")

    class Grant:
        refresh_token: str

        def __init__(self, value):
            self.refresh_token = value

        def __repr__(self):
            return self.refresh_token

    @api.ServiceBuilder(Failing())(API)
    class OAuth(Shops):
        @api.post("exchange")
        async def exchange(self, data: api.Form[Grant]) -> int:
            raise NotImplementedError

        @api.post("request")
        async def request(self, data: api.Body[dict[str, str]]) -> int:
            raise NotImplementedError

    user = Account("client")
    with pytest.raises(ValueError, match="exchange") as err:
        OAuth.exchange(user, Grant("private-grant"))
    assert "private-grant" not in repr(err.value.__cause__)
    with pytest.raises(ValueError, match="request") as err:
        OAuth.request(user, {"refresh_token": "private-grant"})
    assert "private-grant" not in repr(err.value.__cause__)


async def test_http_cause_redacts_normalized_secret_query():
    class Session(MemorySession):
        def _answer(self, request):
            return make_response(b"denied", status=401, url=request.url)

    async with Client(sessionmaker_factory=lambda _: Session) as client:
        with pytest.raises(api.ApiError) as err:
            await Private(client, Bot("key")).items("abc/def=", {})
    assert isinstance(err.value.__cause__, HTTPException)
    assert "abc" not in repr(err.value.__cause__)
    assert "denied" in repr(err.value.__cause__)


@pytest.mark.parametrize("missing", [False, True])
async def test_nested_exception_groups_locate_first_invalid_field(missing):
    class Missing(ValueError):
        fields = frozenset({"count"})

    class WrongType(ValueError):
        _adaptix_struct_trail = ("count",)

    class Row(ExceptionGroup):
        _adaptix_struct_trail = (1,)

    class Rows(ExceptionGroup):
        _adaptix_struct_trail = ("rows",)

    leaf = Missing() if missing else WrongType()
    group = ExceptionGroup("page", [ValueError(), Rows("list", [Row("row", [leaf, KeyError("other")])])])

    class Nested(Codec):
        def load(self, data, tp):
            raise ValueError("load failed") from group

    @api.ServiceBuilder(Nested())(API)
    class Shop(Shops):
        pass

    with pytest.raises(api.DecodeError, match=r"Shop\.get: rows\.1\.count") as err:
        await Shop.get(Account("test"), "x").parse(make_response(b"{}"))
    assert err.value.field == "rows.1.count"
    assert err.value.__cause__ is not None
    assert err.value.__cause__.__cause__ is group


async def test_body_is_scanned_only_on_failure_and_once_for_diagnostics():
    scans = []

    class Payload(dict):
        def items(self):
            scans.append(1)
            return super().items()

    class Shop(Seller):
        @api.put("items")
        async def update(self, body: api.Body[list[dict[str, str]]]) -> int:
            raise NotImplementedError

    payload: list[dict[str, str]] = [Payload({"access_token": "sensitive"}) for _ in range(1000)]
    call = Shop.update(Account("auth"), payload)
    assert not scans
    assert await call.parse(make_response(b"7")) == 7
    assert not scans
    with pytest.raises(api.DecodeError) as err:
        await call.parse(make_response(b'"bad"'))
    assert err.value.field == "response"
    assert len(scans) == len(payload)


def test_credential_error_before_auth_headers_are_available():
    class Broken(Account):
        def headers(self) -> dict[str, str]:
            raise ValueError(f"invalid key {self.key}")

    with pytest.raises(ValueError, match=r"Seller.get: headers: credential hook failed") as err:
        Seller.get(Broken("private-key"), "shop")
    assert err.value.__cause__ is not None
    assert "private-key" not in repr(err.value.__cause__)
