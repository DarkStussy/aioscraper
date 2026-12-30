"""Role-specific conversions, inheritance and declaration errors without external mappers."""

from dataclasses import FrozenInstanceError, dataclass, replace
from datetime import date
from functools import partial
from typing import Annotated, Any, assert_type

import pytest

from recadero import Client, File, Limit, api
from tests.mocks import make_response
from tests.test_api import Account, Codec, Seller, service
from tests.test_api_declarations import unchecked
from tests.test_calls import API, MemorySession


@dataclass
class Filter:
    day: date


class Writer:
    def __init__(self, result: Any):
        self.result = result
        self.prepared = []
        self.calls = []

    def prepare(self, tp):
        self.prepared.append(tp)

    def dump(self, value, tp):
        self.calls.append((value, tp))
        return self.result


class Reader:
    def __init__(self):
        self.prepared = []

    def prepare(self, tp):
        self.prepared.append(tp)

    def load(self, data, tp):
        return tp(date.fromisoformat(data["day"]))


async def test_builder_selects_converters_per_destination():
    day = date(2026, 1, 2)
    path, query = Writer("a/b"), Writer("20260102")
    body, form = Writer({"date": "iso"}), Writer({"date": 7, "extra": None})
    reader = Reader()
    reports = api.ServiceBuilder(
        Codec(),
        path_dumper=path,
        query_dumper=query,
        body_dumper=body,
        form_dumper=form,
        response_loader=reader,
        unwrap=lambda data: data["result"],
    )

    @reports(API)
    class Reports(api.PublicApi):
        @api.post("reports/{d}")
        async def send(
            self,
            d: date,
            data: api.Body[Filter],
            days: Annotated[list[date] | None, api.Query(csv=True)] = None,
        ) -> api.Reply[Filter]:
            raise NotImplementedError

        @api.post("form")
        async def upload(
            self, data: api.Form[Filter], file: File, version: Annotated[int, api.Header("X-Version")]
        ) -> None:
            raise NotImplementedError

        @api.get("raw")
        async def raw(self) -> bytes:
            raise NotImplementedError

    assert path.prepared == query.prepared == [date]
    assert body.prepared == form.prepared == reader.prepared == [Filter]
    call = Reports.send(None, day, Filter(day), [day, day])
    assert call.request.url == API + "/reports/a%2Fb"
    assert call.request.params
    assert call.request.params["days"] == "20260102,20260102"
    assert call.request.json_data == {"date": "iso"}
    reply = assert_type(await call.parse(make_response(b'{"result":{"day":"2026-01-02"}}')), api.Reply[Filter])
    assert reply.value == Filter(day)
    file = File("sample", b"data")
    upload = Reports.upload(None, Filter(day), file, 3)
    assert upload.request.data == {"date": "7"}
    assert upload.request.files == {"file": file}
    assert upload.request.headers == {"X-Version": "3"}
    await upload.parse(make_response(b"not-json"))
    assert await Reports.raw(None).parse(make_response(b"raw")) == b"raw"
    assert form.calls == body.calls == [(Filter(day), Filter)]
    assert path.calls == [(day, date)]
    assert not Reports.send(None, day, Filter(day)).request.params
    assert query.calls == [(day, date), (day, date)]


def test_replace_changes_only_the_selected_destination():
    query = Writer("custom")
    derived = replace(service, query_dumper=query)
    with pytest.raises(FrozenInstanceError):
        unchecked(service).query_dumper = query

    @derived(API)
    class Items(api.PublicApi):
        @api.get("days/{day}")
        async def read(self, day: date, days: list[date]) -> int:
            raise NotImplementedError

    day = date(2026, 1, 2)
    request = Items.read(None, day, [day, day]).request
    assert request.url.endswith("/2026-01-02")
    assert request.params
    assert list(request.params.items()) == [("days", "custom"), ("days", "custom")]
    assert service.query_dumper is None
    ordinary = Seller.get(Account("x"), "normal").request
    assert ordinary.params
    assert ordinary.params["page"] == 1


async def test_error_and_unwrap_can_be_overridden_per_service():
    shared = api.ServiceBuilder(
        Codec(), unwrap=lambda data: data["default"], error=lambda status, data: api.Problem("default")
    )

    class Read(api.PublicApi):
        @api.get("value")
        async def value(self) -> int:
            raise NotImplementedError

    @shared(API)
    class Default(Read):
        pass

    @shared(API, unwrap=lambda data: data["other"], error=lambda status, data: api.Problem("other"))
    class Other(Read):
        pass

    for cls, result, code in [(Default, 1, "default"), (Other, 2, "other")]:
        call = cls.value(None)
        assert await call.parse(make_response(b'{"default":1,"other":2}')) == result
        session = MemorySession(statuses={"value": [409]})
        async with Client(sessionmaker_factory=lambda _, mem=session: lambda: mem) as client:
            with pytest.raises(api.ApiError) as err:
                await cls(client).value()
        assert err.value.code == code


def test_failed_preparation_names_method_and_argument():
    class DatesOnly(Writer):
        def prepare(self, tp):
            if tp is not date:
                raise ValueError("unsupported")

    builder = replace(service, query_dumper=DatesOnly("value"))
    with pytest.raises(TypeError, match=r"Search\.read: page") as err:

        @builder(API)
        class Search(api.PublicApi):
            @api.get("search")
            async def read(self, page: int) -> int:
                raise NotImplementedError

    assert isinstance(err.value.__cause__, ValueError)


def test_validate_converters_and_limits():
    with pytest.raises(TypeError, match=r"query_dumper\.dump"):
        replace(service, query_dumper=unchecked(Reader()))
    with pytest.raises(TypeError, match=r"response_loader\.load"):
        replace(service, response_loader=unchecked(Writer("bad")))
    with pytest.raises(TypeError, match="anonymous_key"):
        service(API, anonymous_key="")(type("Bad", (api.PublicApi,), {}))
    with pytest.raises(TypeError, match="limit"):
        service(API, limit=unchecked("bad"))(type("Bad", (api.PublicApi,), {}))

    quota = Limit.concurrent("public.read", max_in_flight=2)

    @service(API, anonymous_key="public")
    class Open(api.PublicApi):
        @api.get("x", limit=quota)
        async def read(self) -> int:
            raise NotImplementedError

    assert Open.read(None).request.limit == (quota.by("public"),)


def test_invalid_auth_hooks_are_rejected_at_declaration():
    class Empty(api.Auth):
        pass

    with pytest.raises(TypeError, match="implement headers or auth_segment"):

        @service(API)
        class Broken(api.Api[Empty]):
            pass

    for hook in [lambda self, other: {}, staticmethod(dict)]:

        class Bad(Account):
            headers = unchecked(hook)

        with pytest.raises(TypeError, match=r"Bad\.headers"):

            @service(API)
            class BadService(api.Api[Bad]):
                pass

    class Sync(Account):
        renew = unchecked(lambda self, client: None)

    with pytest.raises(TypeError, match=r"renew: expected an async"):

        @service(API)
        class BadRenew(api.Api[Sync]):
            pass


def test_service_configuration_is_local_to_one_api_base():
    with pytest.raises(TypeError, match="expected an Api or PublicApi subclass"):
        service(API)(api.PublicApi)
    with pytest.raises(TypeError, match="use a ServiceBuilder"):
        type("Legacy", (api.PublicApi,), {"__api__": service})
    with pytest.raises(TypeError, match="base_url requires a configured base"):

        class Missing(api.PublicApi, base_url=API):
            pass

    @service("https://other.example")
    class Other(api.PublicApi):
        pass

    with pytest.raises(TypeError, match="cannot combine multiple API bases"):
        type("Ambiguous", (Other, Seller), {})

    quota = Limit.concurrent("public.read", max_in_flight=2)
    with pytest.raises(TypeError, match=r"Empty.__init__: limit: declare anonymous_key"):

        @service(API, limit=quota)
        class Empty(api.PublicApi):
            pass


def test_invalid_method_settings_name_method():
    with pytest.raises(TypeError, match=r"BadMode.read: auth: use"):

        class BadMode(Seller):
            @api.get("x", auth=unchecked(None))
            async def read(self) -> int:
                raise NotImplementedError

    with pytest.raises(TypeError, match=r"BadLimit.read: limit: expected"):

        class BadLimit(Seller):
            @api.get("x", limit=unchecked("bad"))
            async def read(self) -> int:
                raise NotImplementedError


def test_async_callable_instance_cannot_be_a_synchronous_hook():
    class Async:
        async def __call__(self, value: Any, tp: Any = None) -> Any:
            return value

    class Lazy:
        load = Async()
        dump = Async()

    class Wrapped:
        def __init__(self):
            self.load = partial(Async())

    async def stream(value, tp):
        yield value

    with pytest.raises(TypeError, match=r"response_loader.load: expected a synchronous"):
        api.ServiceBuilder(Codec(), response_loader=Wrapped())
    with pytest.raises(TypeError, match=r"error: expected a synchronous"):
        api.ServiceBuilder(Codec(), error=unchecked(stream))
    with pytest.raises(TypeError, match=r"response_loader.load: expected a synchronous"):
        api.ServiceBuilder(Codec(), response_loader=Lazy())
    with pytest.raises(TypeError, match=r"body_dumper.dump: expected a synchronous"):
        api.ServiceBuilder(Codec(), body_dumper=Lazy())
    with pytest.raises(TypeError, match=r"unwrap: expected a synchronous"):
        api.ServiceBuilder(Codec(), unwrap=Async())


def test_auth_subclass_checked_on_construction_and_factory():
    class Broken(Account):
        headers = unchecked(lambda self, extra: {})

    with pytest.raises(TypeError, match=r"Seller: Broken.headers"):
        Seller(Client(), Broken("test"))
    with pytest.raises(TypeError, match=r"Seller.get: Broken.headers"):
        Seller.get(Broken("test"), "shop")


async def test_falsey_hook_is_still_used():
    class Unwrap:
        def __bool__(self):
            return False

        def __call__(self, data):
            return data["result"]

    @service(API, unwrap=Unwrap())
    class Open(api.PublicApi):
        @api.get("x")
        async def read(self) -> int:
            raise NotImplementedError

    assert await Open.read(None).parse(make_response(b'{"result":7}')) == 7
