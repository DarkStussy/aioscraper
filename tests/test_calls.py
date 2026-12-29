# the typing checks at the end rely on it: an ignore that hides no error is an error itself
# pyright: reportUnnecessaryTypeIgnoreComment=error
import asyncio
import gc
import logging
from collections import Counter, UserDict, defaultdict
from copy import deepcopy
from dataclasses import FrozenInstanceError, dataclass, replace
from decimal import Decimal
from http.cookies import Morsel, SimpleCookie
from itertools import count, cycle
from time import monotonic
from typing import Any, Callable, Iterator, MutableMapping

import httpx
import httpx2
import pytest
from aiohttp import web
from multidict import CIMultiDict
from yarl import URL

from recadero import Call, Pipeline, Recadero, Request, Response, Router, RunResult, Schedule, ScheduleRequest
from recadero._helpers.deps import RESERVED_DEPENDENCIES
from recadero.config import (
    AdaptiveRateLimitConfig,
    BackoffStrategy,
    Config,
    ExecutionConfig,
    RateLimitConfig,
    RequestRetryConfig,
    SchedulerConfig,
    SessionConfig,
)
from recadero.core.rate_limiter import RateLimitManager, RequestOutcome
from recadero.core.session import BaseRequestContextManager, BaseSession
from recadero.exceptions import HTTPException, InvalidRequestData, InvalidURL, RecaderoError
from recadero.types import GroupPolicy, RequestHandler, RequestMiddleware
from tests.helpers import wait_for
from tests.mocks import MockRecadero, MockResponse, make_response
from tests.test_group_pause import PushbackSession

API = "https://api.test.com"
NO_RETRIES = RequestRetryConfig(enabled=False)
RETRIES = RequestRetryConfig(attempts=2, base_delay=0.01, backoff=BackoffStrategy.CONSTANT, statuses=(503,))


class ApiError(Exception):
    "What an API reports in the body of a 200."


async def parse_json(response: Response) -> Any:
    payload = await response.json()
    if isinstance(payload, dict) and "error" in payload:
        raise ApiError(payload["error"])

    return payload


async def parse_text(response: Response) -> str:
    return await response.text()


async def parse_nothing(response: Response) -> None: ...


class Api:
    "Numbers its tokens, so that a request shows which call of the endpoint it came from."

    def __init__(self):
        self.headers = {"X-Client": "tests"}
        self.tokens = count(1)

    def _request(self, path: str, **kwargs: Any) -> Request:
        return Request(
            f"{API}/{path}", headers=self.headers | {"Authorization": f"token-{next(self.tokens)}"}, **kwargs
        )

    def get_item(self, item_id: int, lang: str = "en") -> Call[Any]:
        return Call(self._request(f"items/{item_id}"), parse_json)

    def get_text(self, path: str) -> Call[str]:
        return Call(self._request(path), parse_text)

    def get_stream(self, path: str) -> Call[Response]:
        async def parse(response: Response) -> Response:
            return response

        return Call(self._request(path, buffer_body=False), parse)


class _ContextManager(BaseRequestContextManager):
    def __init__(self, request: Request, answer: Callable[[Request], Response]):
        super().__init__(request)
        self._answer = answer

    async def __aenter__(self) -> Response:
        return self._answer(self._request)


class MemorySession(BaseSession):
    "Answers from memory. Statuses are taken per URL path, then every answer is a 200."

    def __init__(self, body: bytes = b"{}", *, statuses: dict[str, list[int]] | None = None):
        self.body = body
        self.statuses = statuses or {}
        self.sent: list[tuple[str, str]] = []

    @property
    def paths(self) -> list[str]:
        return [path for path, _ in self.sent]

    @property
    def tokens(self) -> list[str]:
        return [token for _, token in self.sent]

    def make_request(self, request: Request) -> BaseRequestContextManager:
        path = request.url.removeprefix(f"{API}/")
        self.sent.append((path, (request.headers or {}).get("Authorization", "")))
        return _ContextManager(request, self._answer)

    def _answer(self, request: Request) -> Response:
        statuses = self.statuses.get(request.url.removeprefix(f"{API}/"))
        return make_response(
            self.body,
            url=request.url,
            method=request.method,
            status=statuses.pop(0) if statuses else 200,
            headers={},
        )

    async def _close_client(self): ...


def _app(
    session: BaseSession,
    *,
    retry: RequestRetryConfig = NO_RETRIES,
    rate_limit: RateLimitConfig | None = None,
    scheduler: SchedulerConfig | None = None,
    **kwargs: Any,
) -> Recadero:
    return Recadero(
        config=Config(
            session=SessionConfig(retry=retry, rate_limit=rate_limit or RateLimitConfig()),
            scheduler=scheduler or SchedulerConfig(),
            execution=ExecutionConfig(shutdown_check_interval=0.01),
        ),
        sessionmaker_factory=lambda _: lambda: session,
        **kwargs,
    )


async def _run(app: Recadero, *endpoint_and_args: Any) -> RunResult:
    "Run the app, scheduling one call when it is given."
    if endpoint_and_args:

        @app.entrypoint
        async def entrypoint(schedule: Schedule):
            endpoint, *args = endpoint_and_args
            await schedule(endpoint, *args)

    async with app, asyncio.timeout(10.0):
        return await app.wait()


async def _ignore(result: Any): ...


# --- Call ---


@pytest.mark.parametrize(
    "options",
    [{"callback": parse_json}, {"errback": parse_json}, {"cb_kwargs": {"page": 1}}],
    ids=["callback", "errback", "cb_kwargs"],
)
def test_a_call_rejects_a_request_with_handlers(options: dict[str, Any]):
    with pytest.raises(ValueError, match=f"cannot have {next(iter(options))}"):
        Call(Request(API, **options), parse_json)


async def test_handlers_put_on_the_request_later_are_rejected_when_scheduled():
    call = Call(Request(API), parse_json)
    call.request.callback = parse_json
    app = _app(session := MemorySession())

    def endpoint() -> Call[Any]:
        return call

    app.on(endpoint)(_ignore)
    with pytest.raises(ValueError, match="cannot have callback"):
        await _run(app, endpoint)

    assert not session.sent


class _EmptyHandler(list[Any]):
    "Falsy, and a valid handler all the same."

    async def __call__(self, *args: Any): ...


@pytest.mark.parametrize("name", ["callback", "errback"])
def test_a_falsy_handler_on_the_request_is_rejected_too(name: str):
    with pytest.raises(ValueError, match=f"cannot have {name}"):
        Call(Request(API, **{name: _EmptyHandler()}), parse_json)  # type: ignore[reportArgumentType]


def test_a_call_is_frozen_and_can_be_created_through_its_alias():
    call = Call[int](Request(API), parse_json)

    with pytest.raises(FrozenInstanceError):
        call.request = Request(API)  # type: ignore[reportAttributeAccessIssue]


async def test_an_async_endpoint_is_rejected_when_scheduled():
    async def endpoint() -> Call[Any]:
        return Call(Request(API), parse_json)

    app = _app(MemorySession())
    app.on(endpoint)(_ignore)  # type: ignore[reportArgumentType]
    with pytest.raises(TypeError, match=r"endpoint must return a Call, got coroutine; .* not an async one"):
        await _run(app, endpoint)

    gc.collect()


async def test_an_endpoint_returning_a_request_is_rejected_when_scheduled():
    def endpoint() -> Any:
        return Request(API)

    app = _app(MemorySession())
    app.on(endpoint)(_ignore)
    with pytest.raises(TypeError, match=r"endpoint must return a Call, got Request$"):
        await _run(app, endpoint)


# --- the whole path ---


@dataclass
class Item:
    id: int
    source: str


async def test_a_call_carries_a_typed_result_to_its_handler(mock_app: MockRecadero):
    mock_app.server.add(f"{API}/items/5", handler=lambda _: {"id": 5})
    api = Api()
    items: list[Item] = []

    class Collect:
        async def put_item(self, item: Item) -> Item:
            items.append(item)
            return item

        async def close(self): ...

    mock_app.pipeline.add(Item, Collect())
    mock_app.add_dependencies(api=api)
    seen: dict[str, Any] = {}

    @mock_app.entrypoint
    async def entrypoint(schedule: Schedule, api: Api):
        await schedule.using(source="nightly").options(priority=1)(api.get_item, 5)

    @mock_app.on(Api.get_item)
    async def on_item(
        payload: dict[str, int],
        item_id: int,
        lang: str,
        source: str,
        pipeline: Pipeline,
        api: Api,
        request: Request,
        response: Response,
    ):
        seen.update(item_id=item_id, lang=lang, api=api, priority=request.priority, status=response.status)
        await pipeline(Item(payload["id"], source))

    result = await _run(mock_app)

    assert items == [Item(5, "nightly")]
    assert seen == {"item_id": 5, "lang": "en", "api": api, "priority": 1, "status": 200}
    assert (result.requests_started, result.requests_succeeded, result.ok) == (1, 1, True)
    mock_app.server.assert_all_routes_handled()


async def test_schedule_is_injected_wherever_schedule_request_is():
    session = MemorySession(statuses={"bad": [404]})
    app = _app(session)
    api = Api()
    app.on(Api.get_text)(_ignore)

    @app.middleware
    def factory(schedule: Schedule) -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            if request.url == f"{API}/ok":
                await schedule(api.get_text, "from-middleware")

            return await call_next(request)

        return middleware

    async def callback(schedule: Schedule):
        await schedule(api.get_text, "from-callback")

    async def errback(schedule: Schedule):
        await schedule(api.get_text, "from-errback")

    @app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(Request(f"{API}/ok", callback=callback))
        await schedule_request(Request(f"{API}/bad", errback=errback))

    await _run(app)

    assert sorted(session.paths) == ["bad", "from-callback", "from-errback", "from-middleware", "ok"]


async def test_a_handler_schedules_the_next_page_of_its_own_endpoint(mock_app: MockRecadero):
    for page in range(1, 4):
        mock_app.server.add(
            f"{API}/items/{page}", handler=lambda _, page=page: {"next": page + 1 if page < 3 else None}
        )

    api = Api()
    pages: list[tuple[int, str]] = []

    @mock_app.entrypoint
    async def entrypoint(schedule: Schedule):
        await schedule.using(source="first")(api.get_item, 1)

    @mock_app.on(Api.get_item)
    async def on_page(page: dict[str, int], item_id: int, source: str, schedule: Schedule):
        pages.append((item_id, source))
        if page["next"]:
            await schedule.using(source=f"page {item_id}")(api.get_item, page["next"])

    result = await _run(mock_app)

    assert pages == [(1, "first"), (2, "page 1"), (3, "page 2")]
    assert result.ok
    mock_app.server.assert_all_routes_handled()


# --- one request per attempt ---


async def test_a_retry_sends_a_fresh_request(mock_app: MockRecadero):
    seen: list[tuple[str, str]] = []

    def handler(request: web.BaseRequest) -> MockResponse:
        seen.append((request.headers["Authorization"], request.headers["X-Trace"]))
        return MockResponse(status=503 if len(seen) < 3 else 200, json={})

    mock_app.server.add(f"{API}/items/1", handler=handler, repeat=3)
    mock_app.config = Config(session=SessionConfig(retry=RETRIES))
    asked: list[str] = []
    handled: list[str] = []

    def should_retry(request: Request, exc: Exception, retries: int) -> bool | None:
        asked.append((request.headers or {})["Authorization"])
        return None

    mock_app.should_retry = should_retry

    @mock_app.middleware
    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            assert request.headers is not None
            request.headers["X-Trace"] = request.headers.get("X-Trace", "") + "x"
            return await call_next(request)

        return middleware

    @mock_app.on(Api.get_item)
    async def on_item(item: Any, request: Request):
        handled.append((request.headers or {})["Authorization"])

    result = await _run(mock_app, Api().get_item, 1)

    # the first token went to the build that checked the call when it was scheduled
    assert seen == [("token-2", "x"), ("token-3", "x"), ("token-4", "x")]
    assert asked == ["token-2", "token-3"]
    assert handled == ["token-4"]
    assert (result.requests_retried, result.requests_succeeded) == (2, 1)


@pytest.mark.parametrize("swallow", [False, True], ids=["raised", "swallowed"])
async def test_a_call_held_back_by_a_pause_is_built_again(mock_app: MockRecadero, swallow: bool):
    """Neither parse nor the handler runs for the attempt held back, whatever its middleware makes of the signal."""
    sent: dict[str, list[str]] = defaultdict(list)

    def handler(request: web.BaseRequest) -> MockResponse:
        sent[request.path].append(request.headers["Authorization"])
        if request.path == "/first":
            return MockResponse(status=429, headers={"Retry-After": "0.3"})

        return MockResponse(text="ok")

    mock_app.server.add(f"{API}/first", handler=handler)
    mock_app.server.add(f"{API}/second", handler=handler)
    mock_app.config = Config(
        session=SessionConfig(
            retry=NO_RETRIES,
            rate_limit=RateLimitConfig(per_group=True, adaptive=AdaptiveRateLimitConfig()),
        ),
    )
    paused = asyncio.Event()
    entered: list[str] = []
    results: list[str] = []
    parsed: list[str] = []
    first, second = Api(), Api()

    async def parse(response: Response) -> str:
        parsed.append(await response.text())
        return parsed[-1]

    def endpoint(api: Api, path: str) -> Call[str]:
        return replace(api.get_text(path), parse=parse)

    @mock_app.middleware
    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            if request.url.endswith("/first"):
                try:
                    return await call_next(request)
                finally:
                    paused.set()

            entered.append((request.headers or {})["Authorization"])
            await paused.wait()
            try:
                return await call_next(request)
            except BaseException:
                if swallow:
                    return make_response(b"made up")

                raise

        return middleware

    @mock_app.entrypoint
    async def entrypoint(schedule: Schedule):
        await schedule(endpoint, first, "first")
        await schedule(endpoint, second, "second")

    @mock_app.on(endpoint)
    async def on_text(text: str):
        results.append(text)

    @mock_app.on_error(endpoint)
    async def on_text_error(exc: Exception, path: str):
        assert path == "first"

    result = await _run(mock_app)

    assert entered == ["token-2", "token-3"]
    assert sent == {"/first": ["token-2"], "/second": ["token-3"]}
    assert parsed == results == ["ok"]
    # the attempt held back is not counted twice
    assert (result.requests_started, result.requests_succeeded, result.requests_failed) == (2, 1, 1)


async def test_what_a_middleware_changes_does_not_reach_the_objects_of_the_endpoint():
    """An endpoint may hand out one request, or headers shared by the client."""
    session = MemorySession(statuses={"shared": [503, 503]})
    shared = Request(f"{API}/shared", headers={"Authorization": "a"}, state={"runs": 0})
    app = _app(session, retry=RETRIES)
    states: list[int] = []

    @app.middleware
    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            assert request.headers is not None
            request.headers["Authorization"] += "b"
            request.state["runs"] += 1
            request.method = "HEAD"
            return await call_next(request)

        return middleware

    def endpoint() -> Call[None]:
        return Call(shared, parse_nothing)

    @app.on(endpoint)
    async def on_shared(result: None, request: Request):
        states.append(request.state["runs"])

    @app.entrypoint
    async def entrypoint(schedule: Schedule):
        await schedule.options(priority=3)(endpoint)

    await _run(app)

    assert session.tokens == ["ab", "ab", "ab"]
    assert states == [1]
    assert (shared.headers, shared.method, shared.priority) == ({"Authorization": "a"}, "GET", 0)


class _PlainMapping(MutableMapping[str, str]):
    "Has no way to copy itself."

    def __init__(self, items: dict[str, str]):
        self._items = dict(items)

    def __getitem__(self, key: str) -> str:
        return self._items[key]

    def __setitem__(self, key: str, value: str):
        self._items[key] = value

    def __delitem__(self, key: str):
        del self._items[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)


@pytest.mark.parametrize(
    ("field", "factory"),
    [
        ("headers", httpx.Headers),
        ("headers", httpx2.Headers),
        ("headers", CIMultiDict),
        ("headers", UserDict),
        ("headers", _PlainMapping),
        ("params", _PlainMapping),
        ("cookies", httpx.Cookies),
        ("cookies", httpx2.Cookies),
        ("cookies", SimpleCookie),
        ("cookies", _PlainMapping),
    ],
)
async def test_an_attempt_shares_no_mapping_with_the_endpoint(field: str, factory: Callable[[dict[str, str]], Any]):
    """Whatever the type: some keep their items where copy.copy() does not look."""

    def read(mapping: Any) -> str:
        value = mapping["key"]
        return value.value if isinstance(value, Morsel) else value

    shared = factory({"key": "a"})
    seen: list[str] = []
    app = _app(MemorySession(statuses={"shared": [503, 503]}), retry=RETRIES)

    @app.middleware
    def middleware_factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            mapping = getattr(request, field)
            mapping["key"] = read(mapping) + "b"
            seen.append(read(mapping))
            return await call_next(request)

        return middleware

    def endpoint() -> Call[None]:
        return Call(Request(f"{API}/shared", **{field: shared}), parse_nothing)

    app.on(endpoint)(_ignore)

    assert (await _run(app, endpoint)).ok
    assert seen == ["ab", "ab", "ab"]
    assert read(shared) == "a"


def _get_batch(body: Any) -> list[int]:
    return body if isinstance(body, list) else body["items"][0]["ids"]


@pytest.mark.parametrize(
    "make_body",
    [
        lambda: [1],
        lambda: {"items": [{"ids": [1]}]},
        lambda: {"items": ({"ids": [1]},)},
        lambda: UserDict(items=[{"ids": [1]}]),
    ],
    ids=["list", "nested", "in a tuple", "custom mapping"],
)
async def test_what_a_middleware_adds_to_a_json_body_does_not_pile_up(make_body: Callable[[], Any]):
    """A batch would otherwise be sent with the same items twice."""
    argument = make_body()
    session = MemorySession(statuses={"batch": [503, 503]})
    app = _app(session, retry=RETRIES)
    seen: list[list[int]] = []
    handled: list[list[int]] = []

    @app.middleware
    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            _get_batch(request.json_data).append(2)
            seen.append(list(_get_batch(request.json_data)))
            return await call_next(request)

        return middleware

    def endpoint(body: Any) -> Call[None]:
        return Call(Request(f"{API}/batch", method="POST", json_data=body, retryable=True), parse_nothing)

    @app.on(endpoint)
    async def on_batch(result: None, body: Any, request: Request):
        handled.extend((_get_batch(body), _get_batch(request.json_data)))

    assert (await _run(app, endpoint, argument)).ok
    assert seen == [[1, 2]] * 3
    assert handled == [[1], [1, 2]]
    assert _get_batch(argument) == [1]


async def test_group_by_is_called_for_every_admission():
    session = MemorySession(statuses={"items/1": [503]})
    seen: list[str] = []

    def group_by(request: Request) -> GroupPolicy:
        seen.append((request.headers or {})["Authorization"])
        return GroupPolicy(key=request.url, interval=0)

    app = _app(session, retry=RETRIES, rate_limit=RateLimitConfig(per_group=True), group_by=group_by)
    app.on(Api.get_item)(_ignore)
    await _run(app, Api().get_item, 1)

    # a retry is routed by the request that failed, and what is built to be sent is checked against its group
    assert seen == ["token-1", "token-2", "token-2", "token-3"]
    assert session.tokens == ["token-2", "token-3"]


class _BusySession(MemorySession):
    "Keeps every request for a while and records how many each host had at once."

    def __init__(self, **kwargs: Any):
        super().__init__(**kwargs)
        self.hosts: list[str] = []
        self.busy: Counter[str] = Counter()
        self.peak: Counter[str] = Counter()

    def make_request(self, request: Request) -> BaseRequestContextManager:
        session, host = self, URL(request.url).host or ""
        self.hosts.append(host)

        class ContextManager(BaseRequestContextManager):
            async def __aenter__(self) -> Response:
                session.busy[host] += 1
                session.peak[host] = max(session.peak[host], session.busy[host])
                await asyncio.sleep(0.05)
                return session._answer(self._request)

            async def __aexit__(self, *args: object):
                session.busy[host] -= 1

        return ContextManager(request)


ONE_PER_GROUP = RateLimitConfig(per_group=True, group_concurrency=1)


async def test_a_call_built_for_another_group_waits_for_its_turn_there():
    session = _BusySession()
    app = _app(session, rate_limit=ONE_PER_GROUP, scheduler=SchedulerConfig(ready_queue_max_size=2))
    moved: set[str] = set()
    handled: list[str] = []

    def endpoint(name: str) -> Call[Any]:
        # routed by a host of its own, then sent to the one the rest are sent to
        host = "shared" if name in moved else name
        moved.add(name)
        return Call(Request(f"https://{host}.test.com/"), parse_json)

    @app.on(endpoint)
    async def on_result(result: Any, name: str):
        handled.append(name)

    @app.entrypoint
    async def entrypoint(schedule: Schedule):
        for name in ("a", "b", "c", "d"):
            await schedule(endpoint, name)

    result = await _run(app)

    assert session.hosts == ["shared.test.com"] * 4
    assert session.peak == {"shared.test.com": 1}
    assert sorted(handled) == ["a", "b", "c", "d"]
    # being passed on to another group is not an attempt
    assert (result.requests_started, result.requests_succeeded, result.ok) == (4, 4, True)


async def test_a_retry_can_move_to_another_group():
    session = _BusySession(statuses={"https://old.test.com/": [503]})
    app = _app(session, retry=RETRIES, rate_limit=ONE_PER_GROUP)
    hosts = iter(("old", "old", "new", "new"))

    def endpoint() -> Call[Any]:
        return Call(Request(f"https://{next(hosts)}.test.com/"), parse_json)

    app.on(endpoint)(_ignore)
    result = await _run(app, endpoint)

    assert session.hosts == ["old.test.com", "new.test.com"]
    assert (result.requests_started, result.requests_retried, result.requests_succeeded) == (2, 1, 1)


async def test_an_endpoint_that_never_settles_on_a_group_is_sent_from_the_second_one():
    """It would otherwise be passed between the groups for as long as the run lasts."""
    session = _BusySession()
    numbers = count()
    handled: list[str] = []
    app = _app(session, rate_limit=ONE_PER_GROUP)

    def endpoint() -> Call[Any]:
        return Call(Request(f"https://{next(numbers)}.test.com/"), parse_json)

    @app.on(endpoint)
    async def on_endpoint(result: Any, request: Request):
        handled.append(request.url)

    result = await _run(app, endpoint)

    # 0 is built when scheduled, 1 moves the attempt to its group, and 2 belongs to neither
    assert session.hosts == ["1.test.com"]
    assert handled == ["https://1.test.com/"]
    assert result.ok
    assert (result.requests_started, result.requests_succeeded) == (1, 1)


async def test_every_call_is_sent_once_when_the_endpoint_rotates_accounts():
    session = MemorySession()
    accounts = cycle("ABC")
    calls = 30
    handled: list[tuple[int, str]] = []
    failures: list[Exception] = []

    def get_account(request: Request) -> str:
        return (request.headers or {})["Authorization"]

    def group_by(request: Request) -> GroupPolicy:
        return GroupPolicy(key=get_account(request), interval=0)

    def endpoint(number: int) -> Call[Any]:
        return Call(Request(f"{API}/{number}", headers={"Authorization": next(accounts)}), parse_json)

    app = _app(session, rate_limit=ONE_PER_GROUP, group_by=group_by)

    @app.on(endpoint)
    async def on_result(result: Any, number: int, request: Request):
        handled.append((number, get_account(request)))

    @app.on_error(endpoint)
    async def on_result_error(exc: Exception):
        failures.append(exc)

    @app.entrypoint
    async def entrypoint(schedule: Schedule):
        for number in range(calls):
            await schedule(endpoint, number)
            # calls already queued are built in between, so the accounts do not come in a fixed order
            await asyncio.sleep(0)

    result = await _run(app)

    assert not failures
    assert sorted(session.paths, key=int) == [str(number) for number in range(calls)]
    # the handler gets the request that was sent, not the one built after it
    assert sorted((str(number), account) for number, account in handled) == sorted(session.sent)
    assert (result.requests_started, result.requests_succeeded, result.ok) == (calls, calls, True)


@pytest.mark.parametrize("last", ["limited", "other"], ids=["settles", "moves on"])
async def test_a_call_moving_to_a_paused_group_waits_the_pause_out(last: str):
    session = PushbackSession(limited="0.3")
    session.answer("limited")
    paths = iter(("first", "limited", last))
    built: list[tuple[str, float]] = []
    app = _app(
        session,
        rate_limit=RateLimitConfig(
            per_group=True,
            group_concurrency=1,
            adaptive=AdaptiveRateLimitConfig(custom_trigger_statuses=(429,)),
        ),
        group_by=lambda request: GroupPolicy(key=request.url, interval=0),
    )

    def limit() -> Call[Any]:
        return Call(Request(f"{API}/limited"), parse_nothing)

    def endpoint() -> Call[Any]:
        path = next(paths)
        built.append((path, monotonic()))
        return Call(Request(f"{API}/{path}"), parse_nothing)

    app.on(limit)(_ignore)
    app.on(endpoint)(_ignore)

    @app.on_error(limit)
    async def on_limit_error(exc: Exception, schedule: Schedule):
        # the group is paused by now
        await schedule(endpoint)

    result = await _run(app, limit)

    assert session.paths == ["limited", "limited"]
    assert session.sent[1][1] - session.pushed_back_at >= 0.28
    # it moved while the group was paused, and was not built again before the pause was over
    assert [path for path, _ in built] == ["first", "limited", last]
    assert built[1][1] - session.pushed_back_at < 0.28 <= built[2][1] - session.pushed_back_at
    assert (result.requests_started, result.requests_succeeded, result.requests_failed) == (2, 1, 1)
    assert result.ok


async def test_a_failure_of_the_call_kept_for_a_group_is_reported_with_its_request():
    session = _BusySession(statuses={"https://1.test.com/": [503]})
    numbers = count()
    failed: list[str] = []
    app = _app(session, rate_limit=ONE_PER_GROUP)

    def endpoint() -> Call[Any]:
        return Call(Request(f"https://{next(numbers)}.test.com/"), parse_json)

    app.on(endpoint)(_ignore)

    @app.on_error(endpoint)
    async def on_endpoint_error(exc: Exception, request: Request):
        failed.append(request.url)

    await _run(app, endpoint)

    assert session.hosts == ["1.test.com"]
    assert failed == ["https://1.test.com/"]


async def test_a_group_by_failing_after_a_move_fails_the_run():
    """The call kept for the group does not hide it."""
    session = _BusySession()
    numbers = count()
    failure = ValueError("unknown host")

    def group_by(request: Request) -> GroupPolicy:
        if request.url == "https://2.test.com/":
            raise failure

        return GroupPolicy(key=request.url, interval=0)

    def endpoint() -> Call[Any]:
        return Call(Request(f"https://{next(numbers)}.test.com/"), parse_json)

    app = _app(session, rate_limit=ONE_PER_GROUP, group_by=group_by)
    app.on(endpoint)(_ignore)

    with pytest.raises(RecaderoError, match="group_by failed") as raised:
        await _run(app, endpoint)

    assert raised.value.__cause__ is failure
    assert not session.hosts


async def test_a_call_kept_for_a_group_is_used_once():
    """Held back by a pause after it went through the middlewares, which can have changed it in place."""
    session = PushbackSession(limited="0.1")
    paths = iter(("first", "limited", "other", "last", "last"))
    paused = asyncio.Event()
    app = _app(
        session,
        rate_limit=RateLimitConfig(
            per_group=True,
            group_concurrency=2,
            adaptive=AdaptiveRateLimitConfig(custom_trigger_statuses=(429,)),
        ),
        group_by=lambda request: GroupPolicy(key=request.url, interval=0),
    )

    def limit() -> Call[Any]:
        return Call(Request(f"{API}/limited"), parse_nothing)

    def endpoint() -> Call[Any]:
        return Call(Request(f"{API}/{next(paths)}", headers={"Authorization": "endpoint"}), parse_nothing)

    app.on(limit)(_ignore)
    app.on(endpoint)(_ignore)

    @app.on_error(limit)
    async def on_limit_error(exc: Exception):
        paused.set()

    @app.middleware
    def pause_inside():
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            if request.headers:
                session.answer("limited")
                await paused.wait()

            return await call_next(request)

        return middleware

    @app.entrypoint
    async def entrypoint(schedule: Schedule):
        await schedule(limit)
        await schedule(endpoint)

    result = await _run(app)

    assert session.paths == ["limited", "last"]
    assert next(paths, None) is None
    assert (result.requests_started, result.requests_succeeded, result.requests_failed) == (2, 1, 1)


async def test_a_group_does_not_matter_without_rate_limiting_per_group():
    session = _BusySession()
    app = _app(session, group_by=lambda request: pytest.fail("must not be called"))
    numbers = count()

    def endpoint() -> Call[Any]:
        return Call(Request(f"https://{next(numbers)}.test.com/"), parse_json)

    app.on(endpoint)(_ignore)

    assert (await _run(app, endpoint)).ok
    assert session.hosts == ["1.test.com"]


@pytest.mark.parametrize("failing", [2, 4], ids=["first attempt", "retry"])
async def test_a_group_by_failing_once_on_what_was_built_fails_the_run(failing: int):
    """As it does for any other request, and the hook is not asked again: it could answer this time."""
    session = MemorySession(statuses={"items/1": [503]})
    failure = ValueError("unknown token")
    calls = count(1)

    def group_by(request: Request) -> GroupPolicy:
        # scheduled, built for the first attempt, routed for the retry, built for the retry
        if next(calls) == failing:
            raise failure

        return GroupPolicy(key="api", interval=0)

    app = _app(session, retry=RETRIES, rate_limit=ONE_PER_GROUP, group_by=group_by)
    app.on(Api.get_item)(_ignore)

    @app.on_error(Api.get_item)
    async def on_item_error(exc: Exception):
        raise AssertionError("not a failure of the request")

    with pytest.raises(RecaderoError, match="group_by failed") as raised:
        await _run(app, Api().get_item, 1)

    assert raised.value.__cause__ is failure
    assert len(session.sent) == (0 if failing == 2 else 1)
    assert next(calls) == failing + 1


async def test_a_call_moves_to_the_group_it_was_checked_against():
    session = _BusySession()
    seen: list[str] = []
    hosts = iter(("a", "b", "b"))

    def group_by(request: Request) -> GroupPolicy:
        seen.append(request.url)
        return GroupPolicy(key=request.url, interval=0)

    def endpoint() -> Call[Any]:
        return Call(Request(f"https://{next(hosts)}.test.com/"), parse_json)

    app = _app(session, rate_limit=ONE_PER_GROUP, group_by=group_by)
    app.on(endpoint)(_ignore)

    assert (await _run(app, endpoint)).ok
    # when scheduled, when built, which also routes it, and when built for its turn in the other group
    assert seen == ["https://a.test.com/", "https://b.test.com/", "https://b.test.com/"]


@pytest.mark.parametrize("per_group", [False, True])
@pytest.mark.parametrize(
    ("broken", "error"),
    [
        ({"url": "http://[broken"}, InvalidURL),
        ({"url": API, "data": "a", "json_data": {}}, InvalidRequestData),
    ],
    ids=["url", "body"],
)
async def test_an_invalid_request_built_for_a_retry_reaches_on_error(
    per_group: bool,
    broken: dict[str, Any],
    error: type[Exception],
):
    """Checked before its group: group_by would fail on it, and the run along with it."""
    session = MemorySession(statuses={"items/1": [503]})
    valid = {"url": f"{API}/items/1"}
    requests: Iterator[dict[str, Any]] = iter((valid, valid, broken))
    app = _app(session, retry=RETRIES, rate_limit=RateLimitConfig(per_group=per_group))
    failures: list[Exception] = []

    def endpoint() -> Call[Any]:
        return Call(Request(**next(requests)), parse_json)

    app.on(endpoint)(_ignore)

    @app.on_error(endpoint)
    async def on_endpoint_error(exc: Exception, request: Request):
        # one that cannot be sent never becomes the request of the attempt
        assert request.url == valid["url"]
        failures.append(exc)

    result = await _run(app, endpoint)

    assert [type(exc) for exc in failures] == [error]
    assert session.paths == ["items/1"]
    assert (result.requests_started, result.requests_retried, result.requests_failed) == (2, 1, 1)
    assert result.ok


async def test_an_invalid_request_built_for_a_retry_can_be_retried():
    """The next attempt is routed by the last request that could be sent, not by the broken one."""
    session = MemorySession(statuses={"items/1": [503]})
    urls = iter((f"{API}/items/1", f"{API}/items/1", "http://[broken", f"{API}/items/1"))
    app = _app(session, retry=RETRIES, rate_limit=ONE_PER_GROUP, should_retry=lambda *_: True)

    def endpoint() -> Call[Any]:
        return Call(Request(next(urls)), parse_json)

    app.on(endpoint)(_ignore)
    result = await _run(app, endpoint)

    assert session.paths == ["items/1", "items/1"]
    assert (result.requests_retried, result.requests_succeeded, result.ok) == (2, 1, True)


def _break_url(request: Request):
    request.url = "http://[broken"


def _break_host(request: Request):
    # parses, and fails only once the host is decoded
    request.url = "https://xn--a.test/"


def _break_params(request: Request):
    request.params = {"page": None}  # type: ignore[reportAttributeAccessIssue]


def _overflow_params(request: Request):
    request.params = {"page": Decimal("Infinity")}  # type: ignore[reportAttributeAccessIssue]


def _add_breaking_middleware(app: Recadero, break_request: Callable[[Request], None], times: int | None = None):
    "Spoil the request in place, on the first ``times`` attempts or on all of them."
    runs = count(1)

    @app.middleware
    def middleware_factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            if times is None or next(runs) <= times:
                break_request(request)

            return await call_next(request)

        return middleware


@pytest.mark.parametrize("per_group", [False, True])
@pytest.mark.parametrize(
    ("break_request", "error"),
    [
        (_break_url, InvalidURL),
        (_break_host, InvalidURL),
        (_break_params, TypeError),
        (_overflow_params, OverflowError),
    ],
    ids=["url", "host", "params", "overflow"],
)
@pytest.mark.parametrize("as_call", [False, True], ids=["request", "call"])
async def test_a_request_broken_by_a_middleware_is_retried_and_reaches_the_errback(
    as_call: bool,
    break_request: Callable[[Request], None],
    error: type[Exception],
    per_group: bool,
):
    """The retry stays in the group of the failed attempt: group_by would fail on it, and the run along with it."""
    session = MemorySession()
    rate_limit = RateLimitConfig(per_group=per_group, group_concurrency=int(per_group))
    app = _app(session, retry=RETRIES, rate_limit=rate_limit, should_retry=lambda *_: True)
    _add_breaking_middleware(app, break_request)
    failures: list[Exception] = []

    async def on_failure(exc: Exception):
        failures.append(exc)

    def endpoint() -> Call[Any]:
        return Call(Request(f"{API}/items/1"), parse_json)

    app.on(endpoint)(_ignore)
    app.on_error(endpoint)(on_failure)

    @app.entrypoint
    async def entrypoint(schedule: Schedule, schedule_request: ScheduleRequest):
        if as_call:
            await schedule(endpoint)
        else:
            await schedule_request(Request(f"{API}/items/1", errback=on_failure))

    result = await _run(app)

    assert [type(exc) for exc in failures] == [error]
    assert not session.sent
    assert (result.requests_started, result.requests_retried, result.requests_failed) == (3, 2, 1)
    assert result.ok


async def test_a_call_broken_by_a_middleware_once_is_built_again_for_the_retry():
    session = MemorySession()
    seen: list[str] = []

    def group_by(request: Request) -> GroupPolicy:
        seen.append(request.url)
        return GroupPolicy(key=URL(request.url).host, interval=0)

    app = _app(session, retry=RETRIES, rate_limit=ONE_PER_GROUP, group_by=group_by, should_retry=lambda *_: True)
    _add_breaking_middleware(app, _break_url, times=1)
    app.on(Api.get_item)(_ignore)
    result = await _run(app, Api().get_item, 1)

    assert session.paths == ["items/1"]
    assert (result.requests_retried, result.requests_succeeded, result.ok) == (1, 1, True)
    # when scheduled and when built for each attempt, never with the broken one
    assert seen == [f"{API}/items/1"] * 3


@pytest.mark.parametrize("retried", [False, True])
async def test_an_endpoint_failing_on_a_later_attempt_goes_through_the_retry_policy(
    mock_app: MockRecadero,
    retried: bool,
):
    responses = iter((MockResponse(status=503), MockResponse(json={"id": 1})))
    mock_app.server.add(f"{API}/flaky", handler=lambda _: next(responses), repeat=2 if retried else 1)
    mock_app.config = Config(session=SessionConfig(retry=RETRIES))
    asked: list[tuple[type[Exception], str]] = []
    results: list[str] = []
    failures: list[tuple[Exception, str, str]] = []
    calls = count(1)

    def get_number(request: Request) -> str:
        return (request.headers or {})["X-Number"]

    def should_retry(request: Request, exc: Exception, retries: int) -> bool | None:
        asked.append((type(exc), get_number(request)))
        return retried if isinstance(exc, RuntimeError) else None

    mock_app.should_retry = should_retry

    def endpoint(name: str) -> Call[Any]:
        # the first call is the check when scheduling
        if (number := next(calls)) == 3:
            raise RuntimeError("the token expired")

        return Call(Request(f"{API}/flaky", headers={"X-Number": str(number)}), parse_json)

    @mock_app.on(endpoint)
    async def on_result(result: Any, request: Request):
        results.append(get_number(request))

    @mock_app.on_error(endpoint)
    async def on_endpoint_error(exc: Exception, name: str, request: Request):
        failures.append((exc, name, get_number(request)))

    result = await _run(mock_app, endpoint, "mine")

    # there is no request of the attempt that failed to build one, so the last one built goes with it
    assert asked == [(HTTPException, "2"), (RuntimeError, "2")]
    assert result.ok
    mock_app.server.assert_all_routes_handled()
    if retried:
        assert (results, failures) == (["4"], [])
        assert (result.requests_started, result.requests_retried, result.requests_succeeded) == (3, 2, 1)
    else:
        ((failure, name, number),) = failures
        assert isinstance(failure, RuntimeError)
        assert (results, name, number) == ([], "mine", "2")
        assert (result.requests_started, result.requests_retried, result.requests_failed) == (2, 1, 1)


# --- parse ---


@pytest.mark.parametrize("per_group", [False, True])
async def test_an_endpoint_failing_after_a_middleware_broke_the_request_reports_the_valid_one(per_group: bool):
    session = MemorySession()
    urls = iter((f"{API}/items/1", f"{API}/items/2"))
    asked: list[tuple[type[Exception], Request]] = []
    failures: list[tuple[type[Exception], Request]] = []

    def should_retry(request: Request, exc: Exception, retries: int) -> bool:
        asked.append((type(exc), deepcopy(request)))
        return True

    app = _app(session, retry=RETRIES, rate_limit=RateLimitConfig(per_group=per_group), should_retry=should_retry)

    def break_request(request: Request):
        request.url = "http://[broken"
        request.state["attempt"] = 1
        request.json_data["ids"].append(2)

    _add_breaking_middleware(app, break_request)

    def endpoint() -> Call[Any]:
        if (url := next(urls, None)) is None:
            raise RuntimeError("the token expired")

        return Call(Request(url, json_data={"ids": [1]}), parse_json)

    app.on(endpoint)(_ignore)

    @app.on_error(endpoint)
    async def on_endpoint_error(exc: Exception, request: Request):
        failures.append((type(exc), request))

    result = await _run(app, endpoint)

    valid = Request(f"{API}/items/2", json_data={"ids": [1]})
    broken = Request("http://[broken", json_data={"ids": [1, 2]}, state={"attempt": 1})
    # the attempt that ran the middleware reports what the middleware made of the request, the others do not.
    # The second failure in a row still has the valid one
    assert asked == [(InvalidURL, broken), (RuntimeError, valid)]
    assert failures == [(RuntimeError, valid)]
    assert not session.sent
    assert (result.requests_started, result.requests_retried, result.requests_failed) == (3, 2, 1)


@pytest.mark.parametrize("moved", [False, True], ids=["same group", "moved on"])
async def test_an_endpoint_failing_after_a_pause_reports_the_last_valid_request(moved: bool):
    """The attempt went through the middlewares before it was held back."""
    session = PushbackSession(limited="0.1")
    paused = asyncio.Event()
    # when scheduled, before the pause and, in another group, after it
    urls = iter((f"{API}/held", f"{API}/held", *(["https://other.test.com/held"] if moved else [])))
    failures: list[Request] = []
    app = _app(
        session,
        rate_limit=RateLimitConfig(
            per_group=True,
            adaptive=AdaptiveRateLimitConfig(custom_trigger_statuses=(429,)),
        ),
    )

    def limit() -> Call[Any]:
        return Call(Request(f"{API}/limited"), parse_nothing)

    def endpoint() -> Call[Any]:
        if (url := next(urls, None)) is None:
            raise RuntimeError("the token expired")

        return Call(Request(url, state={"held": True}), parse_nothing)

    app.on(limit)(_ignore)
    app.on(endpoint)(_ignore)

    @app.on_error(limit)
    async def on_limit_error(exc: Exception):
        paused.set()

    @app.on_error(endpoint)
    async def on_endpoint_error(exc: Exception, request: Request):
        assert isinstance(exc, RuntimeError)
        failures.append(request)

    @app.middleware
    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            if request.state:
                request.state["seen"] = True
                request.url = f"{API}/changed"
                session.answer("limited")
                await paused.wait()

            return await call_next(request)

        return middleware

    @app.entrypoint
    async def entrypoint(schedule: Schedule):
        await schedule(limit)
        await schedule(endpoint)

    result = await _run(app)

    assert failures == [Request("https://other.test.com/held" if moved else f"{API}/held", state={"held": True})]
    assert session.paths == ["limited"]
    assert (result.requests_started, result.requests_failed) == (2, 2)


async def test_an_error_in_a_200_is_retried_through_should_retry(mock_app: MockRecadero):
    answers = iter(({"error": "busy"}, {"error": "busy"}, {"id": 1}))
    mock_app.server.add(f"{API}/items/1", handler=lambda _: next(answers), repeat=3)
    mock_app.config = Config(session=SessionConfig(retry=RETRIES))
    mock_app.should_retry = lambda request, exc, retries: isinstance(exc, ApiError) or None
    results: list[Any] = []

    @mock_app.on(Api.get_item)
    async def on_item(item: Any):
        results.append(item)

    result = await _run(mock_app, Api().get_item, 1)

    assert results == [{"id": 1}]
    assert (result.requests_retried, result.requests_succeeded, result.ok) == (2, 1, True)
    mock_app.server.assert_all_routes_handled()


async def test_a_parse_failure_that_is_not_retried_reaches_on_error():
    session = MemorySession(b'{"error": "gone"}')
    asked: list[tuple[type[Exception], int]] = []

    def should_retry(request: Request, exc: Exception, retries: int) -> bool | None:
        asked.append((type(exc), retries))
        return retries < 1

    app = _app(session, retry=RETRIES, should_retry=should_retry)
    failures: list[tuple[str, str]] = []

    @app.on(Api.get_item)
    async def on_item(item: Any):
        raise AssertionError("nothing was parsed")

    @app.on_error(Api.get_item)
    async def on_item_error(exc: Exception, request: Request):
        failures.append((str(exc), (request.headers or {})["Authorization"]))

    result = await _run(app, Api().get_item, 1)

    assert asked == [(ApiError, 0), (ApiError, 1)]
    assert failures == [("gone", "token-3")]
    assert (result.requests_failed, result.ok) == (1, True)


async def test_a_middleware_can_pass_on_a_copy_of_the_request(mock_app: MockRecadero):
    seen: list[str] = []

    def handler(request: web.BaseRequest) -> MockResponse:
        seen.append(request.headers["X-Copy"])
        return MockResponse(text="body")

    mock_app.server.add(f"{API}/copied", handler=handler)

    @mock_app.middleware
    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            return await call_next(replace(request, headers={"X-Copy": "yes"}))

        return middleware

    results: list[tuple[str, bool]] = []

    @mock_app.on(Api.get_text)
    async def on_text(text: str, request: Request):
        results.append((text, "X-Copy" in (request.headers or {})))

    await _run(mock_app, Api().get_text, "copied")

    assert seen == ["yes"]
    assert results == [("body", False)]


@pytest.mark.parametrize("answer", [b"replaced", None], ids=["response", "none"])
async def test_parse_gets_what_the_middlewares_return(mock_app: MockRecadero, answer: bytes | None):
    mock_app.server.add(f"{API}/text", handler=lambda _: MockResponse(text="sent"))
    parsed: list[str] = []
    results: list[str] = []
    replacement = None if answer is None else make_response(answer)

    @mock_app.middleware
    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            await call_next(request)
            return replacement

        return middleware

    def endpoint() -> Call[str]:
        async def parse(response: Response) -> str:
            parsed.append(await response.text())
            return parsed[-1]

        return Call(Request(f"{API}/text"), parse)

    @mock_app.on(endpoint)
    async def on_text(text: str, response: Response):
        assert response is replacement
        results.append(text)

    @mock_app.on_error(endpoint)
    async def on_text_error(exc: Exception):
        raise AssertionError("nothing failed") from exc

    result = await _run(mock_app, endpoint)

    assert parsed == results == ([] if answer is None else ["replaced"])
    assert (result.requests_succeeded, result.ok) == (len(results), True)
    mock_app.server.assert_all_routes_handled()


async def test_a_parsed_none_is_delivered_but_a_missing_response_is_not():
    session = MemorySession()
    app = _app(session)
    parsed: list[str] = []
    delivered: list[tuple[str, None]] = []

    @app.middleware
    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            response = await call_next(request)
            return None if request.url.endswith("/suppressed") else response

        return middleware

    def endpoint(path: str) -> Call[None]:
        async def parse(response: Response) -> None:
            parsed.append(response.url)

        return Call(Request(f"{API}/{path}"), parse)

    @app.on(endpoint)
    async def on_result(value: None, path: str):
        delivered.append((path, value))

    @app.entrypoint
    async def start(schedule: Schedule):
        await schedule(endpoint, "suppressed")
        await schedule(endpoint, "empty")

    result = await _run(app)

    assert parsed == [f"{API}/empty"]
    assert delivered == [("empty", None)]
    assert (result.requests_started, result.requests_succeeded, result.requests_failed) == (2, 1, 0)
    assert result.ok


async def test_only_the_parse_failure_retries_and_the_handler_runs_before_the_response_closes():
    events: list[str] = []

    class Session(MemorySession):
        def make_request(self, request: Request) -> BaseRequestContextManager:
            context = super().make_request(request)
            context._exit_stack.callback(events.append, "close")
            return context

    session = Session()
    app = _app(session, retry=replace(RETRIES, exceptions=(ApiError,)))

    async def parse(response: Response) -> str:
        events.append("parse")
        if len(session.sent) == 1:
            raise ApiError("retry")

        return "ok"

    def endpoint() -> Call[str]:
        return Call(Request(f"{API}/data"), parse)

    @app.on(endpoint)
    async def on_result(value: str):
        events.append(value)
        raise ApiError("handler failed")

    @app.on_error(endpoint)
    async def on_error(exc: Exception):
        events.append(str(exc))

    result = await _run(app, endpoint)

    assert events == ["parse", "close", "parse", "ok", "close", "handler failed"]
    assert (result.requests_started, result.requests_retried, result.requests_failed) == (2, 1, 1)
    assert result.ok


async def test_a_parse_failure_is_no_outcome_for_the_adaptive_rate_limiter(monkeypatch: pytest.MonkeyPatch):
    outcomes: list[RequestOutcome] = []
    monkeypatch.setattr(RateLimitManager, "on_request_outcome", lambda self, outcome: outcomes.append(outcome))
    app = _app(
        MemorySession(b'{"error": "busy"}'),
        rate_limit=RateLimitConfig(
            per_group=True,
            adaptive=AdaptiveRateLimitConfig(custom_trigger_exceptions=(ApiError,)),
        ),
    )
    app.on(Api.get_item)(_ignore)
    result = await _run(app, Api().get_item, 1)

    assert result.requests_failed == 1
    assert [(outcome.status_code, outcome.exception_type) for outcome in outcomes] == [(200, None)]


async def test_a_handler_reads_an_unbuffered_response_to_its_end(mock_app: MockRecadero):
    chunk = b"x" * 1024

    async def handler(request: web.BaseRequest) -> web.StreamResponse:
        response = web.StreamResponse()
        await response.prepare(request)
        for _ in range(4):
            await response.write(chunk)
            await asyncio.sleep(0.01)

        return response

    mock_app.server.add(f"{API}/stream", handler=handler)
    received = bytearray()

    @mock_app.on(Api.get_stream)
    async def on_stream(stream: Response):
        # nothing has been read for the handler
        assert stream._content is None
        async for part in stream.iter_bytes(512):
            await asyncio.sleep(0)
            received.extend(part)

    result = await _run(mock_app, Api().get_stream, "stream")

    assert received == chunk * 4
    assert result.ok


# --- handlers ---


async def test_the_result_is_passed_by_position_whatever_the_parameter_is_called():
    """An endpoint argument or the request under the same name does not get in its way."""
    app = _app(MemorySession(b'"text"'))
    seen: list[tuple[str, Any, Any]] = []

    def by_argument(item: int) -> Call[Any]:
        return Call(Request(f"{API}/a"), parse_json)

    def by_request() -> Call[Any]:
        return Call(Request(f"{API}/missing/b"), parse_json)

    def positional_only(item: int) -> Call[Any]:
        return Call(Request(f"{API}/c"), parse_json)

    @app.on(by_argument)
    async def on_argument(item: str):
        seen.append(("argument", item, None))

    @app.on(by_request)
    async def on_request(request: str, response: Response):
        seen.append(("request", request, response.status))

    @app.on(positional_only)
    async def on_positional(result: str, /, item: int):
        seen.append(("positional", result, item))

    @app.entrypoint
    async def entrypoint(schedule: Schedule):
        await schedule(by_argument, item=1)
        await schedule(by_request)
        await schedule(positional_only, 3)

    result = await _run(app)

    assert result.ok
    assert sorted(seen) == [("argument", "text", None), ("positional", "text", 3), ("request", "text", 200)]


@pytest.mark.parametrize("status", [200, 404])
async def test_arguments_and_context_win_over_a_dependency(status: int):
    app = _app(MemorySession(b'"text"', statuses={"shared": [status]}))
    app.add_dependencies(lang="dependency", source="dependency", other="dependency", config="dependency")
    seen: list[tuple[Any, ...]] = []

    def endpoint(lang: str = "argument", *rest: int, **extra: Any) -> Call[Any]:
        return Call(Request(f"{API}/shared"), parse_json)

    @app.on(endpoint)
    async def on_result(
        result: Any,
        lang: str,
        rest: tuple[int, ...],
        page: int,
        source: str,
        other: str,
        config: str,
        response: Any = None,
    ):
        seen.append(("on", lang, rest, page, source, other, config, response is not None))

    @app.on_error(endpoint)
    async def on_result_error(
        exc: Exception,
        lang: str,
        rest: tuple[int, ...],
        page: int,
        source: str,
        other: str,
        config: str,
        response: Any = None,
    ):
        seen.append(("on_error", lang, rest, page, source, other, config, response is not None))

    @app.entrypoint
    async def entrypoint(schedule: Schedule):
        await schedule.using(source="context", config="context")(endpoint, page=2)

    await _run(app)

    # only the result has a response
    kind = ("on", True) if status == 200 else ("on_error", False)
    assert seen == [(kind[0], "argument", (), 2, "context", "dependency", "context", kind[1])]


async def test_a_failing_handler_goes_to_on_error_without_a_retry():
    session = MemorySession()
    failure = ConnectionError("the database is down")
    app = _app(session, retry=replace(RETRIES, exceptions=(ConnectionError,)), should_retry=lambda *_: True)
    failures: list[Exception] = []

    @app.on(Api.get_item)
    async def on_item(item: Any):
        raise failure

    @app.on_error(Api.get_item)
    async def on_item_error(exc: Exception):
        failures.append(exc)

    result = await _run(app, Api().get_item, 1)

    assert failures == [failure]
    assert len(session.sent) == 1
    assert (result.requests_failed, result.requests_retried, result.error_counts) == (1, 0, {})


@pytest.mark.parametrize("source", ["handler", "request"])
async def test_without_on_error_a_failure_is_logged_and_recorded(source: str, caplog: pytest.LogCaptureFixture):
    app = _app(MemorySession(statuses={"items/1": [404 if source == "request" else 200]}))

    @app.on(Api.get_item)
    async def on_item(item: Any):
        raise RuntimeError("the handler failed")

    with caplog.at_level(logging.ERROR, logger="recadero"):
        result = await _run(app, Api().get_item, 1)

    (error,) = result.errors
    assert error.context == "request"
    assert isinstance(error.exception, RuntimeError if source == "handler" else HTTPException)
    assert f"{API}/items/1" in caplog.text


async def test_a_failing_on_error_is_recorded_with_the_original():
    app = _app(MemorySession(statuses={"items/1": [404]}))
    app.on(Api.get_item)(_ignore)

    @app.on_error(Api.get_item)
    async def on_item_error(exc: Exception):
        raise RuntimeError("on_error failed")

    result = await _run(app, Api().get_item, 1)

    (error,) = result.errors
    assert isinstance(error.exception, ExceptionGroup)
    assert [type(exc) for exc in error.exception.exceptions] == [HTTPException, RuntimeError]


async def test_options_replace_the_handlers_of_one_call():
    app = _app(MemorySession(statuses={"bad": [404], "bad2": [404]}))
    api = Api()
    seen: list[tuple[str, str]] = []

    def record(name: str) -> Callable[..., Any]:
        async def handler(result: Any, path: str):
            seen.append((name, path))

        return handler

    app.on(Api.get_text)(record("on"))
    app.on_error(Api.get_text)(record("on_error"))

    def unregistered(path: str) -> Call[str]:
        return api.get_text(path)

    @app.entrypoint
    async def entrypoint(schedule: Schedule):
        replaced = schedule.options(on=record("my on"), on_error=record("my on_error"))
        for path in ("ok", "bad"):
            await replaced(api.get_text, path)

        await replaced(unregistered, "ok2")
        await schedule(api.get_text, "ok3")
        await schedule(api.get_text, "bad2")

    await _run(app)

    assert sorted(seen) == [
        ("my on", "ok"),
        ("my on", "ok2"),
        ("my on_error", "bad"),
        ("on", "ok3"),
        ("on_error", "bad2"),
    ]


# --- which endpoint is it ---


async def test_a_method_is_one_endpoint_bound_or_not():
    class Inherited(Api): ...

    app = _app(MemorySession())
    registered, other = Api(), Api()
    seen: list[str] = []

    @app.on(registered.get_text)
    async def on_text(text: str, path: str):
        seen.append(path)

    with pytest.raises(ValueError, match=r"Endpoint Api\.get_text already has an on handler"):
        app.on(Api.get_text)(on_text)

    @app.entrypoint
    async def entrypoint(schedule: Schedule):
        await schedule(other.get_text, "bound")
        await schedule(Api.get_text, other, "unbound")
        await schedule(Inherited().get_text, "inherited")

    await _run(app)

    assert sorted(seen) == ["bound", "inherited", "unbound"]


async def test_an_override_is_an_endpoint_of_its_own():
    class Overridden(Api):
        def get_text(self, path: str) -> Call[str]:
            return super().get_text(f"new/{path}")

    app = _app(session := MemorySession())
    app.on(Api.get_text)(_ignore)

    with pytest.raises(LookupError, match=r"Overridden\.get_text"):
        await _run(app, Overridden().get_text, "a")

    app = _app(session)
    app.on(Api.get_text)(_ignore)
    app.on(Overridden.get_text)(_ignore)
    assert (await _run(app, Overridden().get_text, "a")).ok
    assert session.paths == ["new/a"]


# --- Router ---


async def test_an_app_runs_the_handlers_of_the_routers_it_includes():
    app = _app(MemorySession(statuses={"bad": [404]}))
    api = Api()
    seen: list[tuple[str, str]] = []
    inner, outer = Router(), Router()

    @inner.on_error(Api.get_text)
    async def on_text_error(exc: Exception, path: str):
        seen.append(("on_error", path))

    outer.include(inner)

    @outer.on(Api.get_text)
    async def on_text(text: str, path: str, source: str):
        seen.append((source, path))

    # one kind each, so the endpoint is in both without a conflict
    app.on(Api.get_item)(_ignore)
    app.include(outer)

    @app.entrypoint
    async def entrypoint(schedule: Schedule):
        for path in ("ok", "bad"):
            await schedule.using(source="context")(api.get_text, path)

    result = await _run(app)

    assert sorted(seen) == [("context", "ok"), ("on_error", "bad")]
    assert result.ok


@pytest.mark.parametrize("conflict", ["on", "on_error"])
def test_include_adds_nothing_when_a_handler_is_taken(conflict: str):
    app, router = _app(MemorySession()), Router()
    getattr(app, conflict)(Api.get_text)(_ignore)
    for endpoint in (Api.get_item, Api.get_text, Api.get_stream):
        router.on(endpoint)(_ignore)
        router.on_error(endpoint)(_ignore)

    with pytest.raises(ValueError, match=rf"already have an {conflict} handler: Api\.get_text$"):
        app.include(router)

    # everything else is still free
    other = "on" if conflict == "on_error" else "on_error"
    getattr(app, other)(Api.get_text)(_ignore)
    for endpoint in (Api.get_item, Api.get_stream):
        app.on(endpoint)(_ignore)
        app.on_error(endpoint)(_ignore)


async def test_include_copies_the_handlers_registered_so_far():
    app, router = _app(MemorySession()), Router()
    app.include(router)
    router.on(Api.get_text)(_ignore)

    with pytest.raises(LookupError, match=r"Api\.get_text has no on handler"):
        await _run(app, Api().get_text, "late")

    # and nothing goes the other way
    app.on(Api.get_item)(_ignore)
    router.on(Api.get_item)(_ignore)


def test_a_router_has_the_early_errors_of_an_app():
    router = Router()
    router.on(Api.get_text)(_ignore)

    with pytest.raises(ValueError, match=r"Endpoint Api\.get_text already has an on handler"):
        router.on(Api.get_text)(_ignore)

    with pytest.raises(TypeError, match="first positional parameter"):
        router.on_error(Api.get_text)(_no_parameters)  # type: ignore[reportArgumentType]


# --- early errors ---


@pytest.mark.parametrize("register", ["on", "on_error"])
def test_an_endpoint_takes_one_handler_of_each_kind(register: str):
    app = _app(MemorySession())
    app.on(Api.get_item)(_ignore)
    app.on_error(Api.get_item)(_ignore)

    with pytest.raises(ValueError, match=rf"Endpoint Api\.get_item already has an {register} handler"):
        getattr(app, register)(Api.get_item)(_ignore)


async def _no_parameters(): ...


async def _keyword_only(*, item: Any): ...


async def _only_kwargs(**kwargs: Any): ...


@pytest.mark.parametrize("handler", [_no_parameters, _keyword_only, _only_kwargs])
async def test_a_handler_without_a_positional_parameter_is_rejected(handler: Any):
    app = _app(MemorySession())
    for decorator in (app.on(Api.get_item), app.on_error(Api.get_item)):
        with pytest.raises(TypeError, match=rf"{handler.__name__} must take .* first positional parameter"):
            decorator(handler)

    # nothing was registered by the attempts above
    app.on(Api.get_item)(_ignore)
    app.on_error(Api.get_item)(_ignore)

    @app.entrypoint
    async def entrypoint(schedule: Schedule):
        for options in ({"on": handler}, {"on_error": handler}):
            with pytest.raises(TypeError, match="first positional parameter"):
                schedule.options(**options)

    assert (await _run(app)).ok


@pytest.mark.parametrize("name", sorted(RESERVED_DEPENDENCIES))
async def test_a_reserved_name_is_rejected(name: str):
    namespace: dict[str, Any] = {}
    exec(f"def endpoint({name}=1): ...", namespace)  # noqa: S102
    endpoint = namespace["endpoint"]
    app = _app(MemorySession())

    for decorator in (app.on(endpoint), app.on_error(endpoint)):
        with pytest.raises(ValueError, match=f"endpoint reserved by the framework: {name}"):
            decorator(_ignore)

    def with_kwargs(**kwargs: Any) -> Call[Any]:
        raise AssertionError("must not be called")

    @app.entrypoint
    async def entrypoint(schedule: Schedule):
        with pytest.raises(ValueError, match=f"Context names reserved by the framework: {name}"):
            schedule.using(**{name: 1})

        # neither was seen by the registration
        with pytest.raises(ValueError, match=f"endpoint reserved by the framework: {name}"):
            await schedule.options(on=_ignore)(endpoint)

        with pytest.raises(ValueError, match=f"with_kwargs reserved by the framework: {name}"):
            await schedule.options(on=_ignore)(with_kwargs, **{name: 1})

    assert (await _run(app)).ok


async def test_what_is_wrong_with_a_call_is_raised_when_scheduled():
    session = MemorySession()
    app = _app(session)
    api = Api()
    app.on(Api.get_item)(_ignore)

    def broken(url: str) -> Call[Any]:
        return Call(Request(url), parse_json)

    @app.entrypoint
    async def entrypoint(schedule: Schedule):
        # an argument left at its default is repeated just as well
        with pytest.raises(ValueError, match=r"repeat arguments of endpoint Api\.get_item: lang"):
            await schedule.using(lang="de", source="x")(api.get_item, 1)

        with pytest.raises(LookupError, match=r"Api\.get_text has no on handler: register one .* options\(on=\.\.\.\)"):
            await schedule(api.get_text, "a")

        call: Any = schedule
        for args, kwargs in (((), {}), ((1, "en", 3), {}), ((1,), {"unknown": 1})):
            with pytest.raises(TypeError, match=r"Endpoint Api\.get_item: "):
                await call(api.get_item, *args, **kwargs)

        with pytest.raises(InvalidURL):
            await schedule.options(on=_ignore)(broken, "http://[broken")

        with pytest.raises(InvalidRequestData, match="delay"):
            await schedule.options(delay=-1)(api.get_item, 1)

    result = await _run(app)

    assert result.ok
    assert result.requests_started == 0
    assert not session.sent


# --- using and options ---


async def test_using_and_options_combine_in_any_order_without_changing_the_original():
    session = MemorySession(b'"text"')
    app = _app(session, retry=RETRIES)
    api = Api()
    seen: list[tuple[str, Any, Any, int, float | None, bool | None]] = []

    @app.on(Api.get_text)
    async def on_text(text: str, path: str, request: Request, a: Any = None, b: Any = None):
        seen.append((path, a, b, request.priority, request.delay, request.retryable))

    @app.entrypoint
    async def entrypoint(schedule: Schedule):
        await schedule.using(a=1).options(priority=2).using(b=3).options(delay=0.01, retryable=False)(api.get_text, "1")
        await (
            schedule.options(delay=0.01, priority=5)
            .options(priority=2, retryable=False)
            .using(a=0, b=3)
            .using(a=1)(
                api.get_text,
                "2",
            )
        )
        await schedule(api.get_text, "3")

    assert (await _run(app)).ok
    assert sorted(seen) == [
        ("1", 1, 3, 2, 0.01, False),
        ("2", 1, 3, 2, 0.01, False),
        ("3", None, None, 0, None, None),
    ]


async def test_priority_and_retryable_apply_to_every_attempt():
    session = MemorySession(statuses={"retried": [503], "single": [503]})
    app = _app(session, retry=replace(RETRIES, methods=()), scheduler=SchedulerConfig(concurrent_requests=1))
    api = Api()
    app.on(Api.get_text)(_ignore)
    priorities: list[int] = []

    @app.middleware
    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            if request.url.endswith("/retried"):
                priorities.append(request.priority)

            return await call_next(request)

        return middleware

    @app.entrypoint
    async def entrypoint(schedule: Schedule):
        for priority, path in ((3, "c"), (1, "a"), (2, "b")):
            await schedule.options(priority=priority)(api.get_text, path)

        await schedule.options(priority=4, retryable=True)(api.get_text, "retried")
        await schedule.options(priority=5)(api.get_text, "single")

    result = await _run(app)

    assert session.paths[:3] == ["a", "b", "c"]
    assert priorities == [4, 4]
    assert session.paths.count("single") == 1
    assert (result.requests_retried, result.requests_failed) == (1, 1)


async def test_only_an_entrypoint_waits_for_a_free_slot():
    app = _app(MemorySession(), scheduler=SchedulerConfig(concurrent_requests=1, ready_queue_max_size=1))
    api = Api()
    blocked: list[bool] = []

    @app.on(Api.get_text)
    async def on_text(text: str, path: str, schedule: Schedule):
        if path != "0":
            return

        # the only scheduler slot is held here, so waiting for the queue would never end
        for i in range(5):
            await schedule(api.get_text, f"job-{i}")

    @app.entrypoint
    async def entrypoint(schedule: Schedule):
        await schedule.options(delay=0.1)(api.get_text, "0")
        waiting = asyncio.ensure_future(schedule(api.get_text, "1"))
        await asyncio.sleep(0.02)
        blocked.append(not waiting.done())
        await waiting

    result = await _run(app)

    assert blocked == [True]
    assert result.requests_succeeded == 7


# --- stopping ---


@pytest.mark.parametrize("stop", ["close", "timeout"])
async def test_a_stopped_run_drops_the_calls_still_queued(stop: str):
    started = asyncio.Event()

    class StuckContextManager(BaseRequestContextManager):
        async def __aenter__(self) -> Response:
            started.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    class StuckSession(MemorySession):
        def make_request(self, request: Request) -> BaseRequestContextManager:
            super().make_request(request)
            return StuckContextManager(request)

    session = StuckSession()
    app = _app(session, scheduler=SchedulerConfig(concurrent_requests=1))
    api = Api()
    handled: list[Any] = []

    async def handler(result: Any):
        handled.append(result)

    app.on(Api.get_text)(handler)
    app.on_error(Api.get_text)(handler)

    @app.entrypoint
    async def entrypoint(schedule: Schedule):
        for i in range(10):
            await schedule.options(delay=30 if i > 5 else None)(api.get_text, str(i))

    tasks = asyncio.all_tasks()
    async with app, asyncio.timeout(5.0):
        await wait_for(started.is_set)
        if stop == "close":
            await app.close()
        else:
            assert (await app.wait(timeout=0.05)).timed_out

    assert app.result.canceled
    assert session.paths == ["0"]
    assert not handled
    assert asyncio.all_tasks() == tasks
    gc.collect()


# --- typing: never run, checked by basedpyright ---


async def _on_text(text: str, path: str): ...


async def _on_number(number: int, path: str): ...


async def _on_http_error(exc: HTTPException): ...


async def _typing(app: Recadero, api: Api, schedule: Schedule):
    app.on(Api.get_text)(_on_text)
    app.on(api.get_text)(_on_text)
    app.on(Api.get_text)(_on_number)  # type: ignore[reportArgumentType]
    app.on_error(Api.get_text)(_ignore)
    # any exception can come, not just this one
    app.on_error(Api.get_text)(_on_http_error)  # type: ignore[reportArgumentType]

    await schedule(api.get_text, "path")
    await schedule.using(a=1).options(priority=1)(api.get_text, path="path")
    await schedule(api.get_text, 1)  # type: ignore[reportArgumentType]
    await schedule(api.get_text)  # type: ignore[reportCallIssue]
    await schedule(api.get_text, "path", unknown=1)  # type: ignore[reportCallIssue]
    await schedule.options(delay=1).using(a=1)(api.get_text, 1)  # type: ignore[reportArgumentType]
    await schedule(parse_text)  # type: ignore[reportArgumentType]


def test_rebuilding_a_subclass_preserves_its_copy_hook_and_extra_fields():
    from recadero.core.calls import build_call

    class SignedRequest(Request):
        def __copy__(self):
            return replace(self, headers={"signature": "fresh"})

    @dataclass(frozen=True)
    class SignedCall(Call[str]):
        account: str

    shared = SignedRequest(API, headers={"signature": "old"}, state={"attempt": 0})
    rebuilt = build_call(lambda: SignedCall(shared, parse_text, "account"))
    assert isinstance(rebuilt, SignedCall)
    assert rebuilt.account == "account"
    assert isinstance(rebuilt.request, SignedRequest)
    assert rebuilt.request.headers == {"signature": "fresh"}
    rebuilt.request.state["attempt"] = 1
    assert shared.state == {"attempt": 0}
