from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from enum import Enum
from typing import Annotated, Any, TypeVar
from uuid import UUID

import pytest

from recadero import Client, File, Limit, LimitError, api
from tests.test_api import Account, Codec, Seller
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


class Files(Seller):
    __api__ = replace(Seller.__api__, codec=Upload())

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
    with pytest.raises(ValueError, match="headers"):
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

    class Shop(Seller):
        __api__ = replace(Seller.__api__, codec=Custom())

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

    class Local(Seller):
        __api__ = replace(Seller.__api__, base_url="http://orders.example")

    assert Local.get(Sub("ok"), "shop").request.url == "http://orders.example/shops/shop"
    with pytest.raises(TypeError, match="account"):
        Local(Client(), unchecked(None))
    instance = Local(Client(), Sub("ok"))
    for obj in (instance, Local):
        with pytest.raises(TypeError, match="__api__"):
            obj.__api__ = Seller.__api__
    with pytest.raises(TypeError, match="__api__"):
        del unchecked(Local).__api__
    unchecked(Local).extra = 3
    del unchecked(Local).extra


@pytest.mark.parametrize(
    "base", ["//example", "http://user@example.com", "https://[", "https://foo:invalid", "http://a/../b"]
)
def test_invalid_base_override(base):
    with pytest.raises(TypeError, match="Seller: base_url"):
        Seller(Client(), Account("ok"), base_url=base)


def test_invalid_settings():
    def wrong(user: str):
        return {"Authorization": user}

    async def async_headers(user):
        return {}

    with pytest.raises(TypeError, match="__api__"):

        class Missing(api.PublicApi):
            pass

    with pytest.raises(TypeError, match="__api__"):

        class Typo(Seller):
            settings = Seller.__api__

    with pytest.raises(TypeError, match="account"):

        class Unknown(api.Api[Any]):
            __api__ = api.Settings(API, Codec())

    for change, key in [
        ({"headers": wrong}, "headers"),
        ({"headers": async_headers}, "headers"),
        ({"codec": None}, "codec.load"),
        ({"unwrap": lambda: None}, "unwrap"),
        ({"limit": Limit.concurrent("api.total", max_in_flight=1)}, "limit"),
    ]:
        with pytest.raises(TypeError, match=key):
            type("Wrong", (Seller,), {"__api__": replace(Seller.__api__, **change)})


def test_limits_validate_ownership_and_consistency():
    class Limited(Seller):
        __api__ = replace(
            Seller.__api__, limit=Limit.concurrent("api.total", max_in_flight=1), limit_by=lambda a: a.key
        )

    with pytest.raises(LimitError, match="limit_by"):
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

        class BadSchema(Seller):
            __api__ = replace(Seller.__api__, codec=Strict())

            @api.post("a")
            async def create(self, body: api.Body[Fields]) -> None:
                raise NotImplementedError

    assert isinstance(error.value.__cause__, ValueError)
