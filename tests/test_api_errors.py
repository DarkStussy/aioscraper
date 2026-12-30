import json
import traceback
from dataclasses import replace
from typing import Annotated, Any

import pytest

from recadero import Client, LimitError, Request, Response, RetryAfterTooLong, api
from recadero.exceptions import ClientException, HTTPException, RecaderoError, ResponseTooLarge, TransportTimeout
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
    diagnostic = _diagnostic(failure) + caplog.text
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


@pytest.mark.parametrize("failure", [RecaderoError, ClientException, LimitError])
async def test_custom_transport_error_hides_credentials(failure):
    class Broken(MemorySession):
        def _answer(self, request):
            assert request.headers is not None
            raise failure(f"failed: {request.url} {request.headers['Authorization']}")

    session = Broken()
    bot = Bot("private-key")
    cursor = "private/cursor"
    async with Client(sessionmaker_factory=lambda _: lambda: session) as client:
        with pytest.raises(failure) as err:
            await Private(client, bot).items(cursor, {})

    assert session.paths == ["bot-segment/items?cursor=private%2Fcursor"]
    diagnostic = "".join(traceback.format_exception(err.value))
    for secret in ("bot-segment", "private-key", "private%2Fcursor"):
        assert secret not in diagnostic
    assert "Private.items" in str(err.value)
    assert err.value.__cause__ is not None
    assert err.value.__context__ is None


@pytest.mark.parametrize("sensitive", [True, False])
async def test_stream_error_keeps_only_safe_diagnostics(sensitive):
    account = Account("private-key")
    failure = RecaderoError(account.key if sensitive else "connection closed")

    async def stream(chunk_size):
        yield b"{"
        raise failure

    raw = make_response()
    response = Response(raw.url, raw.method, raw.status, raw.headers, raw.cookies, stream)
    with pytest.raises(RecaderoError) as err:
        await Seller.get(account, "shop").parse(response)
    if sensitive:
        assert "Seller.get" in str(err.value)
        assert account.key not in "".join(traceback.format_exception(err.value))
    else:
        assert err.value is failure


async def test_clean_limit_error_keeps_retry_metadata():
    failure = RetryAfterTooLong(15, 12345)

    class Blocked(MemorySession):
        def _answer(self, request):
            raise failure

    async with Client(sessionmaker_factory=lambda _: Blocked) as client:
        with pytest.raises(RetryAfterTooLong) as err:
            await Private(client, Bot("token")).items("private", {})
    assert err.value is failure


@pytest.mark.parametrize("sensitive", [True, False])
async def test_cyclic_payload_and_exception_chain(sensitive):
    outer = ValueError("invalid response")
    inner = ValueError("private-token" if sensitive else "public")
    outer.__cause__ = inner
    inner.__cause__ = outer

    class Failing(Codec):
        def load(self, data, tp):
            raise outer

    @api.ServiceBuilder(Failing())(API)
    class Shop(api.PublicApi):
        @api.post("items")
        async def submit(self, body: api.Body[dict[str, Any]]) -> int:
            raise NotImplementedError

    body: dict[str, Any] = {"nested": {"access_token": "private-token"}}
    body["loop"] = body
    call = Shop.submit(None, body)
    with pytest.raises(api.DecodeError) as err:
        await call.parse(make_response(b"{}"))
    cause = err.value.__cause__
    if sensitive:
        assert cause is not None
        assert cause.__cause__ is None
        assert "private-token" not in "".join(traceback.format_exception(err.value))
    else:
        assert cause is outer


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


@pytest.mark.parametrize("stage", ["headers", "auth_segment"])
def test_wrapped_credentials_are_not_in_hook_errors(stage):
    class Wrapped(api.Auth):
        def __init__(self):
            self.value = {"access_token": "private-value"}

        def headers(self) -> dict[str, str]:
            if stage == "headers":
                raise ValueError(f"unusable {self.value['access_token']}")
            return {"Authorization": f"Bearer {self.value['access_token']}"}

        def auth_segment(self) -> str:
            raise ValueError(f"invalid {self.value['access_token']}")

    @service(API)
    class Shop(api.Api[Wrapped]):
        @api.get("x")
        async def read(self) -> int:
            raise NotImplementedError

    with pytest.raises(ValueError, match=f"Shop.read: {stage}") as err:
        Shop.read(Wrapped())
    assert isinstance(err.value.__cause__, ValueError)
    assert "private-value" not in repr(err.value.__cause__)


async def test_custom_credential_header_and_numeric_query_in_errors():
    class Session(MemorySession):
        def _answer(self, request):
            body = b'{"code":321400,"details":{"input":321400,"count":3},"message":"expired demo-credential"}'
            return make_response(body, status=409, url=request.url, headers={"X-Echo": "demo-credential"})

    class Token(Account):
        def headers(self):
            return {"X-Session": self.key}

    class Shop(Seller):
        @api.get("item")
        async def item(self, pin: Annotated[int, api.Query(secret=True)]) -> bytes:
            raise NotImplementedError

    async with Client(sessionmaker_factory=lambda _: Session) as client:
        with pytest.raises(api.ApiError) as err:
            await Shop(client, Token("demo-credential")).item(321400)
    assert err.value.body["details"] == {"input": "[redacted]", "count": 3}
    assert isinstance(err.value.__cause__, HTTPException)
    diagnostic = _diagnostic(err.value)
    for secret in ("demo-credential", "321400"):
        assert secret not in diagnostic


def _diagnostic(error: api.ApiError) -> str:
    cause = error.__cause__
    assert cause is not None
    return repr((error, vars(error), vars(error.problem), cause, vars(cause)))


@pytest.mark.parametrize("pop", [False, True])
async def test_envelope_redacts_problem_fields_and_cause(pop):
    def unwrap(data):
        code = data.pop("access_token") if pop else data["access_token"]
        raise api.Problem(code=code, retry_after=code)

    @service(API, unwrap=unwrap)
    class Shop(Shops):
        pass

    call = Shop.get(Account("test"), "item")
    with pytest.raises(api.ApiError) as err:
        await call.parse(make_response(b'{"access_token":321400,"title":"hello"}'))
    assert err.value.body == {"access_token": "[redacted]", "title": "hello"}
    assert "321400" not in _diagnostic(err.value)
    assert err.value.problem.retry_after is None
    assert "Retry-After" not in err.value.headers


async def test_falsey_error_hook_can_mutate_its_input_without_exposing_secrets():
    class Handler:
        def __bool__(self):
            return False

        def __call__(self, status, data):
            return api.Problem(code=data.pop("access_token"), retry_after=3)

    @service(API, error=Handler())
    class Shop(Shops):
        pass

    session = MemorySession(body=b'{"access_token":"sensitive"}', statuses={"shops/x": [409]})
    async with Client(sessionmaker_factory=lambda _: lambda: session) as client:
        with pytest.raises(api.ApiError) as err:
            await Shop(client, Account("key")).get("x")
    assert err.value.problem.retry_after == 3
    assert err.value.body == {"access_token": "[redacted]"}
    assert "sensitive" not in _diagnostic(err.value)


@pytest.mark.parametrize(
    ("payload", "limit"),
    [
        (b'{"access_token":"sensitive","message":"too long"}', 32),
        (b'{"token":"\\udc00","message":"expired demo-credential"}', 100),
        (b'{"message":"invalid header-value"}', 100),
        (b'\xef\xbb\xbf{"access_token":"sensitive"}', 100),
        (b"[" * 1040 + b'"private-cursor"' + b"]" * 1040, 3000),
    ],
)
async def test_untrusted_http_error_body(payload, limit):
    from recadero.config import Config, SessionConfig

    class Session(MemorySession):
        def _answer(self, request):
            return make_response(payload, status=409, url=request.url)

    class Shop(Seller):
        @api.get("shops")
        async def read(
            self,
            cursor: Annotated[str, api.Query(secret=True)],
            key: Annotated[str, api.Header("X-Api-Key")],
        ) -> bytes:
            raise NotImplementedError

    settings = Config(session=SessionConfig(max_error_body_size=limit))
    async with Client(config=settings, sessionmaker_factory=lambda _: Session) as client:
        with pytest.raises(api.ApiError) as err:
            await Shop(client, Account("demo-credential")).read("private-cursor", "header-value")
    assert err.value.status_code == 409
    assert err.value.__context__ is None
    diagnostic = _diagnostic(err.value)
    for value in ("sensitive", "demo-credential", "private-cursor", "header-value"):
        assert value not in diagnostic


async def test_metadata_headers_do_not_hide_public_values():
    class Metadata(Account):
        def headers(self):
            return {"Authorization": self.key, "User-Agent": "test-client 42", "Accept-Language": "en"}

    payload = b'{"code":42,"count":42,"lang":"en"}'
    session = MemorySession(body=payload, statuses={"shops/x": [409]})
    async with Client(sessionmaker_factory=lambda _: lambda: session) as client:
        with pytest.raises(api.ApiError) as err:
            await Seller(client, Metadata("demo-credential")).get("x")
    assert err.value.code == 42
    assert err.value.body == json.loads(payload)


async def test_decode_cause_never_keeps_a_malformed_document():
    call = Seller.get(Account("test"), "item")
    with pytest.raises(api.DecodeError) as err:
        await call.parse(make_response(b'{"token":"private-token",'))
    assert isinstance(err.value.__cause__, ValueError)
    assert not hasattr(err.value.__cause__, "doc")
    assert "private-token" not in repr(err.value.__cause__)


async def test_error_from_loader_sanitizes_credentials_in_exception_attributes():
    def unwrap(data):
        raise HTTPException(API, "GET", 409, {"Authorization": "private-token"}, "bad")

    @service(API, unwrap=unwrap)
    class Shop(Shops):
        pass

    with pytest.raises(api.DecodeError) as err:
        await Shop.get(Account("private-token"), "item").parse(make_response(b"{}"))
    cause = err.value.__cause__
    assert isinstance(cause, HTTPException)
    assert cause.headers["Authorization"] == "[redacted]"
    assert cause.message == "bad"


def test_dump_error_redacts_nested_dataclass_in_tuple():
    from dataclasses import dataclass

    @dataclass
    class Grant:
        access_token: str

    class Broken(Codec):
        def dump(self, data: Any, tp: Any) -> Any:
            raise ValueError(f"invalid grant {data}")

    @api.ServiceBuilder(Broken())(API)
    class Exchange(api.PublicApi):
        @api.post("exchange")
        async def submit(self, grants: api.Body[tuple[Grant]]) -> int:
            raise NotImplementedError

    with pytest.raises(ValueError, match=r"Exchange\.submit: grants") as err:
        Exchange.submit(None, (Grant("private-value"),))
    assert "private-value" not in repr(err.value.__cause__)
