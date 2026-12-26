import gc
import inspect
import weakref
from functools import partial, partialmethod
from types import MethodType
from typing import Any

import pytest

from recadero import Recadero, RunResult
from recadero._helpers.deps import CALLBACK_ARGUMENTS, RESERVED_DEPENDENCIES
from recadero._helpers.func import get_func_kwargs
from recadero.types import Request, RequestHandler, Response, ScheduleRequest
from tests.mocks import MockRecadero, make_response


class Entrypoint:
    def __init__(self):
        self.results = {}

    async def __call__(self, schedule_request: ScheduleRequest, dep: str):
        self.results["entrypoint_dep"] = dep
        await schedule_request(Request(url="https://api.test.com/deps", callback=self.parse))

    async def parse(self, response: Response, dep: str):
        self.results["response_dep"] = dep
        self.results["payload"] = await response.json()


@pytest.mark.asyncio
async def test_dependencies(mock_app: MockRecadero):
    response_data = {"status": "OK"}
    mock_app.server.add("https://api.test.com/deps", handler=lambda _: response_data)

    entrypoint = Entrypoint()

    mock_app.entrypoint(entrypoint)
    async with mock_app:
        mock_app.add_dependencies(dep="injected")
        await mock_app.wait()

    assert entrypoint.results["entrypoint_dep"] == "injected"
    assert entrypoint.results["response_dep"] == "injected"
    assert entrypoint.results["payload"] == response_data
    mock_app.server.assert_all_routes_handled()


@pytest.mark.parametrize("name", sorted(RESERVED_DEPENDENCIES))
def test_add_dependencies_rejects_a_reserved_name(name: str):
    with pytest.raises(ValueError, match=f"Dependency names reserved by the framework: {name}"):
        Recadero().add_dependencies(**{name: "registered"})


def test_schedule_is_reserved_before_anything_is_passed_under_it():
    with pytest.raises(ValueError, match=r"Dependency names reserved by the framework: schedule$"):
        Recadero().add_dependencies(schedule="registered")


@pytest.mark.asyncio
async def test_config_stays_overridable(mock_app: MockRecadero):
    captured = {}

    async def entrypoint(config: object = None):
        captured["config"] = config

    mock_app.entrypoint(entrypoint)
    async with mock_app:
        mock_app.add_dependencies(config="registered")
        await mock_app.wait()

    assert captured["config"] == "registered"


@pytest.mark.asyncio
async def test_a_reserved_name_written_into_the_mapping_fails_the_start(mock_app: MockRecadero):
    """add_dependencies is not the only way in: dependencies is a public attribute."""
    mock_app.dependencies["pipeline"] = "registered"
    seen = []

    @mock_app.pipeline.global_middleware
    def factory(pipeline: object):
        seen.append(pipeline)
        raise AssertionError("the factory must not run")

    with pytest.raises(ValueError, match="Dependency names reserved by the framework: pipeline"):
        async with mock_app:
            await mock_app.wait()

    # the factories are built before the executor, so the check cannot live there alone
    assert not seen


@pytest.mark.parametrize("name", sorted(CALLBACK_ARGUMENTS))
def test_cb_kwargs_rejects_a_callback_argument(name: str):
    with pytest.raises(ValueError, match=f"cb_kwargs names reserved by the framework: {name}"):
        Request("https://api.test.com/deps", cb_kwargs={name: "mine"})


async def _run_request(app: MockRecadero, request: Request) -> RunResult:
    @app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(request)

    async with app:
        return await app.wait()


@pytest.mark.parametrize("name", sorted(CALLBACK_ARGUMENTS))
async def test_a_reserved_name_added_later_is_rejected_when_scheduled(mock_app: MockRecadero, name: str):
    """Through the dict the request was built from: it is the same object."""
    cb_kwargs: dict[str, Any] = {"page": 1}
    request = Request("https://api.test.com/deps", cb_kwargs=cb_kwargs)
    cb_kwargs[name] = "mine"

    with pytest.raises(ValueError, match=f"cb_kwargs names reserved by the framework: {name}"):
        await _run_request(mock_app, request)

    assert mock_app.result.requests_started == 0


@pytest.mark.parametrize("when", ["before", "after", "instead"])
async def test_a_reserved_name_from_a_middleware_reaches_the_errback_only(mock_app: MockRecadero, when: str):
    """Before the request is sent, once it has come back, and with nothing sent at all."""
    if when != "instead":
        mock_app.server.add("https://api.test.com/deps", handler=lambda _: {}, repeat=1)

    called: list[object] = []
    failures: list[tuple[Exception, object]] = []

    @mock_app.middleware
    def factory():
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            response = make_response(b"") if when == "instead" else None
            if when == "after":
                response = await call_next(request)

            request.cb_kwargs["result"] = "mine"
            return response or await call_next(request)

        return middleware

    async def parse(result: object):
        called.append(result)

    async def on_error(exc: Exception, page: int, result: object = None):
        failures.append((exc, result))

    request = Request("https://api.test.com/deps", callback=parse, errback=on_error, cb_kwargs={"page": 1})
    result = await _run_request(mock_app, request)

    assert not called
    assert len(failures) == 1
    exc, passed = failures[0]
    assert isinstance(exc, ValueError)
    assert "reserved by the framework: result" in str(exc)
    assert passed is None
    assert (result.requests_failed, result.requests_succeeded) == (1, 0)


async def test_a_reserved_name_does_not_hide_the_failure_being_handled(mock_app: MockRecadero):
    mock_app.server.add("https://api.test.com/deps", handler=lambda _: {})
    failures: list[Exception] = []

    async def parse(request: Request):
        request.cb_kwargs["exc"] = request.cb_kwargs["result"] = "mine"
        raise RuntimeError("the real failure")

    async def on_error(exc: Exception, result: object = None):
        assert result is None
        failures.append(exc)

    result = await _run_request(
        mock_app,
        Request("https://api.test.com/deps", callback=parse, errback=on_error),
    )

    assert [str(exc) for exc in failures] == ["the real failure"]
    assert result.error_counts == {}


@pytest.mark.asyncio
async def test_cb_kwargs_wins_over_a_dependency(mock_app: MockRecadero):
    mock_app.server.add("https://api.test.com/deps", handler=lambda _: {})
    captured = {}

    async def parse(dep: str):
        captured["dep"] = dep

    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(
            Request("https://api.test.com/deps", callback=parse, cb_kwargs={"dep": "per-request"}),
        )

    mock_app.entrypoint(entrypoint)
    async with mock_app:
        mock_app.add_dependencies(dep="global")
        await mock_app.wait()

    assert captured["dep"] == "per-request"


def test_get_func_kwargs_picks_only_known_params():
    def fn(a, b, c): ...

    kwargs = get_func_kwargs(fn, a=1, b=2, c=3, d=4)

    assert kwargs == {"a": 1, "b": 2, "c": 3}


def test_get_func_kwargs_handles_missing_optional_params():
    def fn(a, b=2): ...

    kwargs = get_func_kwargs(fn, a=1, c=3)

    assert kwargs == {"a": 1}


class _Handler:
    def parse(self, a: int): ...


def test_a_signature_is_inspected_once_per_function(monkeypatch: pytest.MonkeyPatch):
    """Every access makes a new bound method, so the function behind it has to be what is remembered."""

    class Handler:
        def parse(self, a: int): ...

    inspected: list[Any] = []
    signature = inspect.signature

    def counting(func: Any) -> inspect.Signature:
        inspected.append(func)
        return signature(func)

    monkeypatch.setattr(inspect, "signature", counting)

    for handler in (Handler(), Handler()):
        for _ in range(3):
            assert get_func_kwargs(handler.parse, a=1, b=2) == {"a": 1}

    assert [method.__func__ for method in inspected] == [Handler.parse]


@pytest.mark.parametrize("bound_first", [True, False])
def test_a_function_called_bound_and_plain_keeps_both_signatures(bound_first: bool):
    def fn(a: int, b: int): ...

    calls = [(MethodType(fn, object()), {"b": 2}), (fn, {"a": 1, "b": 2})]
    for func, expected in calls if bound_first else reversed(calls):
        assert get_func_kwargs(func, a=1, b=2) == expected


def test_the_instance_of_a_method_is_not_an_argument_to_inject():
    assert get_func_kwargs(_Handler().parse, self="mine", a=1) == {"a": 1}


def test_an_unhashable_callable_is_accepted():
    class Callback:
        __hash__ = None  # type: ignore[reportAssignmentType]

        def __call__(self, a: int): ...

    assert get_func_kwargs(Callback(), a=1, b=2) == {"a": 1}


def test_a_callable_without_weak_references_is_accepted():
    class Callback:
        __slots__ = ()

        def __call__(self, a: int): ...

    assert get_func_kwargs(Callback(), a=1, b=2) == {"a": 1}


def test_equal_callables_keep_their_own_signatures():
    """A callable may compare by value, and be equal to one of another shape."""

    class Get(str):
        __slots__ = ("__weakref__",)

        def __call__(self, response: object): ...

    class HandleError(str):
        __slots__ = ("__weakref__",)

        def __call__(self, exc: object): ...

    # both alive at once: a weakly held one would be gone before the other is looked up
    parse, on_error = Get("url"), HandleError("url")
    assert parse == on_error
    assert get_func_kwargs(parse, response=1, exc=2) == {"response": 1}
    assert get_func_kwargs(on_error, response=1, exc=2) == {"exc": 2}


def test_the_arguments_are_the_ones_inspect_reports():
    class Handler:
        def method(self, a: int): ...

        def variadic(*args: Any, a: int): ...

        @classmethod
        def of_class(cls, a: int): ...

        @staticmethod
        def static(a: int): ...

        def __call__(self, a: int): ...

        partial_method = partialmethod(method, a=1)

    handler = Handler()
    callables = [
        handler.method,
        Handler.method,
        handler.variadic,
        handler.of_class,
        handler.static,
        handler.partial_method,
        handler,
        partial(Handler.method, handler),
    ]
    known = {"self": 0, "cls": 0, "args": 0, "a": 1, "b": 2}

    for func in callables:
        expected = {name: known[name] for name in inspect.signature(func).parameters if name in known}
        # twice: inspected, then remembered
        assert get_func_kwargs(func, **known) == expected
        assert get_func_kwargs(func, **known) == expected


def test_a_remembered_method_does_not_keep_its_instance_alive():
    handler = _Handler()
    get_func_kwargs(handler.parse, a=1)
    ref = weakref.ref(handler)
    del handler
    gc.collect()

    assert ref() is None


def test_a_remembered_signature_does_not_keep_the_callable_alive():
    def fn(a: int): ...

    get_func_kwargs(fn, a=1)
    ref = weakref.ref(fn)
    del fn
    gc.collect()

    assert ref() is None
