import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import Enum
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypeVar
from uuid import UUID

import pytest

from recadero import Client, File, Limit, LimitError, api
from tests.test_api import Account, Codec, Seller, Shops, service
from tests.test_calls import API


@dataclass
class Fields:
    chat: int
    title: str | None = None


class Colour(Enum):
    BLUE = "blue"


class Upload(Codec):
    def dump(self, data: Any, tp: Any) -> Any:
        if tp is Fields:
            return vars(data)
        return data


@api.ServiceBuilder(Upload())(API)
class Files(Shops):
    @api.post("files")
    async def upload(self, file: File, data: api.Form[Fields]) -> bytes:
        raise NotImplementedError


def test_file_and_flat_form():
    file = File("item", b"data")
    request = Files.upload(Account("a"), file, Fields(7)).request
    assert request.files == {"file": file}
    assert request.data == {"chat": "7"}
    with pytest.raises(ValueError, match=r"Files\.upload: file"):
        Files.upload(Account("b"), File("item", "text"), Fields(7))
    with pytest.raises(ValueError, match=r"Files\.upload: data"):
        Files.upload(Account("b"), file, Fields(7, unchecked([])))


def unchecked(value: Any) -> Any:
    return value


def test_scalar_paths_lists_alias_and_header():
    class Paths(Seller):
        @api.get("{a}/{b}/{c}/{d}/{e}/{f}.json/")
        async def values(
            self,
            a: bool,
            b: float,
            c: date,
            d: datetime,
            e: Colour,
            f: UUID,
            page: Annotated[list[int], api.Query("page[size]")],
            tag: Annotated[str | None, api.Header("X-Tag")] = None,
            ids: list[int] | None = None,
        ) -> bytes:
            raise NotImplementedError

    args = (
        Account("private"),
        False,
        1.25,
        date(2025, 2, 1),
        datetime(2025, 2, 1, tzinfo=UTC),
        Colour.BLUE,
        UUID(int=0),
    )
    request = Paths.values(*args, [1, 2], "read").request
    assert (
        request.url == API + "/false/1.25/2025-02-01/2025-02-01T00%3A00%3A00%2B00%3A00/blue/" + str(args[-1]) + ".json/"
    )
    assert request.headers == {"X-Tag": "read"}
    assert request.params
    assert list(request.params.items()) == [("page[size]", 1), ("page[size]", 2)]
    assert not Paths.values(*args, []).request.params
    with pytest.raises(ValueError, match="page"):
        Paths.values(*args, unchecked([True]))
    with pytest.raises(ValueError, match=r"Paths\.values: tag: invalid header value"):
        Paths.values(*args, [], "value\r\nAuthorization: leak")


def test_dump_is_used_for_paths_and_each_query_item():
    calls = []

    class Custom(Codec):
        def dump(self, data, tp):
            calls.append((data, tp))
            if data == "unsafe":
                return ".."
            if data == "bad":
                return {}
            return f"converted-{data}"

    @api.ServiceBuilder(Custom())(API)
    class Shop(Shops):
        @api.get("shops/{shop}.json")
        async def read(self, shop: str, ids: list[int]) -> int:
            raise NotImplementedError

    req = Shop.read(Account("ak"), "a/b", [3, 5]).request
    assert calls == [("a/b", str), (3, int), (5, int)]
    assert req.url.endswith("/converted-a%2Fb.json")
    assert req.params
    assert list(req.params.items()) == [("ids", "converted-3"), ("ids", "converted-5")]
    for invalid in ("unsafe", "bad"):
        with pytest.raises(ValueError, match=r"Shop\.read: shop"):
            Shop.read(Account("ak"), invalid, [])


def test_account_subclasses_and_config_immutability():
    class Sub(Account):
        pass

    class Local(Seller, base_url="http://orders.example"):
        pass

    assert Local.get(Sub("ok"), "shop").request.url == "http://orders.example/shops/shop"
    with pytest.raises(TypeError, match="account"):
        Local(Client(), unchecked(None))
    with pytest.raises(TypeError, match="already configured"):
        service("https://other.invalid")(Local)
    assert Local.get(Sub("ok"), "shop").request.url == "http://orders.example/shops/shop"
    assert Seller.get(Sub("ok"), "shop").request.url == API + "/shops/shop"


@pytest.mark.parametrize(
    "base", ["//example", "http://user@example.com", "https://[", "https://foo:invalid", "http://a/../b"]
)
def test_invalid_base_override(base):
    with pytest.raises(TypeError, match="Seller: base_url"):
        Seller(Client(), Account("ok"), base_url=base)


def test_service_requires_a_string_url_at_decoration_time():
    decorator = unchecked(service)
    with pytest.raises(TypeError, match=r"base_url.*string.*@service\("):

        @decorator
        class MissingUrl(api.PublicApi):
            pass

    with pytest.raises(TypeError, match=r"base_url.*string"):
        service(unchecked(None))


def test_invalid_settings():
    class Missing(api.PublicApi):
        @api.get("a")
        async def read(self) -> int:
            raise NotImplementedError

    with pytest.raises(TypeError, match="Missing: missing ServiceBuilder"):
        Missing(Client())
    with pytest.raises(TypeError, match="Missing: missing ServiceBuilder"):
        Missing.read(None)

    with pytest.raises(TypeError, match="account"):

        @service(API)
        class Unknown(api.Api[Any]):
            pass

    with pytest.raises(TypeError, match=r"mapper\.load"):
        api.ServiceBuilder(unchecked(None))
    with pytest.raises(TypeError, match="unwrap"):
        api.ServiceBuilder(Codec(), unwrap=unchecked(lambda: None))

    class NoKey(api.Auth):
        def headers(self):
            return {"Authorization": "x"}

    with pytest.raises(TypeError, match=r"NoLimitKey\.read: limit"):

        @service(API, limit=Limit.concurrent("api.total", max_in_flight=1))
        class NoLimitKey(api.Api[NoKey]):
            @api.get("shops")
            async def read(self) -> int:
                raise NotImplementedError


def test_limits_validate_ownership_and_consistency():
    @service(API, limit=Limit.concurrent("api.total", max_in_flight=1))
    class Limited(Shops):
        pass

    with pytest.raises(LimitError, match="limit_key"):
        Limited.get(Account(""), "shop")
    with pytest.raises(TypeError, match=r"Conflict\.read: limit"):

        class Conflict(Limited):
            @api.get("shops", limit=Limit.concurrent("api.total", max_in_flight=2))
            async def read(self) -> int:
                raise NotImplementedError


T = TypeVar("T")


@pytest.mark.parametrize(
    ("path", "hints", "field"),
    [
        ("../a", {"x": str}, "path"),
        (None, {"x": str}, "path"),
        ("{x}", {"x": str | None}, "x"),
        ("{x}", {"x": Annotated[str, api.Query()]}, "x"),
        ("a", {}, "x"),
        ("a", {"x": "NoSuchType"}, "x"),
        ("a", {"x": Annotated[int, api.Query(), api.Query()]}, "x"),
        ("a", {"x": "api.Body[list[T]]"}, "x"),
        ("a", {"x": Annotated[str, api.Header("Cookie")]}, "x"),
        ("a", {"x": api.Form[dict[str, int]]}, "x"),
        ("a", {"x": api.Body[Any]}, "x: Body requires"),
        ("a", {"x": Annotated[float, api.Header("Rate")]}, "x: a header requires"),
        ("a", {"x": Annotated[int, "unknown"]}, "x: unknown parameter marker"),
        ("a", {"x": Annotated[int, api.Query(unchecked(1))]}, "x: Query expects"),
        ("a", {"x": list[Fields]}, "x"),
        ("a", {"x": int, "return": api.Reply[api.Reply[int]]}, "return"),
    ],
)
def test_bad_argument_is_named_at_class_creation(path, hints, field):
    async def method(self, x):
        raise NotImplementedError

    method.__annotations__ = {"return": int, **hints}
    with pytest.raises(TypeError, match=rf"Bad\.method: {field}"):
        type("Bad", (Seller,), {"method": api.post(path)(method)})


def test_conflicting_declarations():
    async def method(self, x, y):
        raise NotImplementedError

    for first, second in [
        (api.Body[Fields], File),
        (File, api.Body[Fields]),
        (api.Form[Fields], api.Form[Fields]),
        (str, Annotated[int, api.Query("x")]),
        (Annotated[int, api.Header("X")], Annotated[int, api.Header("x")]),
    ]:
        method.__annotations__ = {"x": first, "y": second, "return": int}
        with pytest.raises(TypeError, match=r"Bad\.method: y"):
            type("Bad", (Seller,), {"method": api.post("a")(method)})
    with pytest.raises(TypeError, match="self / async"):
        type("Bad", (Seller,), {"method": api.get("a")(unchecked(lambda self: None))})

    with pytest.raises(TypeError, match=r"BadDefault\.read: page"):

        class BadDefault(Seller):
            @api.get("a")
            async def read(self, page: int = unchecked(None)) -> int:
                raise NotImplementedError


def test_prepare_validates_schema_at_import():
    class Strict(Codec):
        def prepare(self, tp):
            if tp is Fields:
                raise ValueError("invalid schema")

    with pytest.raises(TypeError, match=r"BadSchema\.create: body") as error:

        @api.ServiceBuilder(Strict())(API)
        class BadSchema(Shops):
            @api.post("a")
            async def create(self, body: api.Body[Fields]) -> None:
                raise NotImplementedError

    assert isinstance(error.value.__cause__, ValueError)


State = Literal["open", "closed"]


def test_literal_validation_and_conversion():
    dumped = []

    class Upper(Codec):
        def dump(self, data, tp):
            dumped.append((data, tp))
            return data.upper()

    @api.ServiceBuilder(Upper())(API)
    class Shop(Shops):
        @api.get("shops/{state}.json")
        async def items(self, state: State, status: State = "open", extra: list[State] | None = None) -> int:
            raise NotImplementedError

    user = Account("auth")
    req = Shop.items(user, "closed", extra=["open", "closed"]).request
    assert req.url == API + "/shops/CLOSED.json"
    assert req.params
    assert list(req.params.items()) == [("status", "OPEN"), ("extra", "OPEN"), ("extra", "CLOSED")]
    assert dumped == [(v, State) for v in ("closed", "open", "open", "closed")]
    with pytest.raises(ValueError, match=r"Shop\.items: state: expected one of"):
        Shop.items(user, unchecked("invalid"))
    with pytest.raises(ValueError, match=r"Shop\.items: status: expected one of"):
        Shop.items(user, "closed", unchecked("invalid"))
    with pytest.raises(ValueError, match=r"extra: element 1: expected one of"):
        Shop.items(user, "open", extra=unchecked(["closed", "invalid"]))


def test_value_errors_describe_the_constraint_without_showing_input():
    class Shop(Seller):
        @api.get("items/{item_id}")
        async def item(
            self,
            item_id: int,
            mode: Annotated[State, api.Query(secret=True)] = "open",
            page: Literal[1, 2] = 1,
            ids: list[int] | None = None,
        ) -> int:
            raise NotImplementedError

    user = Account("auth")
    with pytest.raises(ValueError, match=r"Shop\.item: item_id: expected int, got str"):
        Shop.item(user, unchecked("1"))
    with pytest.raises(ValueError, match=r"Shop\.item: mode: expected one of") as err:
        Shop.item(user, 1, unchecked("private-value"))
    assert "private-value" not in repr(err.value) + repr(err.value.__cause__)
    with pytest.raises(ValueError, match="page: expected one of"):
        Shop.item(user, 1, page=unchecked(value=True))
    with pytest.raises(ValueError, match="ids: expected list, got str"):
        Shop.item(user, 1, ids=unchecked("one"))
    with pytest.raises(ValueError, match="missing a required argument"):
        unchecked(Shop.item)(user)
    with pytest.raises(ValueError, match="path segment cannot be empty"):
        Seller.get(user, "..")


def test_declaration_errors_explain_unsupported_queries_and_literal_defaults():
    with pytest.raises(TypeError, match=r"X\.m: v: this type is not supported in a query"):

        class X(Seller):
            @api.get("items")
            async def m(self, v: dict[str, int]) -> int:
                raise NotImplementedError

    invalid: Any = "private-default"
    with pytest.raises(TypeError, match=r"Bad\.items: state: invalid default, expected one of") as error:

        class Bad(Seller):
            @api.get("items")
            async def items(self, state: Annotated[State, api.Query(secret=True)] = invalid) -> int:
                raise NotImplementedError

    assert "private-default" not in repr(error.value) + repr(error.value.__cause__)


def test_declaration_errors_for_ambiguous_signatures():
    with pytest.raises(TypeError, match=r"BadQuery\.read: request: reserved"):

        class BadQuery(Seller):
            @api.get("shops")
            async def read(self, request: str) -> int:
                raise NotImplementedError

    with pytest.raises(TypeError, match=r"Variadic\.read: args: variadic"):

        class Variadic(Seller):
            @api.get("shops")
            async def read(self, *args: str) -> int:
                raise NotImplementedError

    with pytest.raises(TypeError, match=r"BadPath\.read: ref: invalid default"):

        class BadPath(Seller):
            @api.get("shops/{ref}")
            async def read(self, ref: str = "..") -> int:
                raise NotImplementedError

    with pytest.raises(TypeError, match=r"BadBody\.read: payload: GET cannot send"):

        class BadBody(Seller):
            @api.get("shops")
            async def read(self, payload: api.Body[Fields]) -> int:
                raise NotImplementedError


def test_invalid_file_default():
    invalid = File("item", "text")
    with pytest.raises(TypeError, match=r"Invalid.upload: file: invalid default, expected a File"):

        class Invalid(Seller):
            @api.post("upload")
            async def upload(self, file: File = invalid) -> bytes:
                raise NotImplementedError


if TYPE_CHECKING:

    class MissingModel:
        pass
elif sys.version_info < (3, 14):
    MissingModel = "UnavailableModel"


def test_unknown_annotation_names_argument():
    with pytest.raises(TypeError, match=r"Unknown.read: item: cannot resolve type annotation"):

        class Unknown(Seller):
            Alias = str

            @api.get("item")
            async def read(self, alias: Annotated[Alias, api.Query("MissingModel")], item: MissingModel) -> bytes:
                raise NotImplementedError


def test_private_endpoint_names():
    class Private(Seller):
        @api.get("bind")
        async def _bind(self) -> bytes:
            raise NotImplementedError

        @api.get("definition")
        async def _api_definition(self) -> bytes:
            raise NotImplementedError

    account = Account("ok")
    assert Private._bind(account).request.url == API + "/bind"
    assert isinstance(Private(Client(), account)._api_definition, api.Bound)


def test_invalid_header_default():
    with pytest.raises(TypeError, match=r"Invalid.read: version: invalid default, invalid header value"):

        class Invalid(Seller):
            @api.get("read")
            async def read(self, version: Annotated[str, api.Header("X-Version")] = "v1\r\n") -> bytes:
                raise NotImplementedError


@pytest.mark.skipif(sys.version_info < (3, 14), reason="deferred annotation expressions")
def test_invalid_marker_after_class_local_alias():
    with pytest.raises(TypeError, match=r"Invalid.read: second: cannot resolve type annotation"):

        class Invalid(Seller):
            Alias = int

            @api.get("read")
            async def read(self, first: Alias, second: Annotated[str, unchecked(api.Query)(bad=True)]) -> bytes:
                raise NotImplementedError
