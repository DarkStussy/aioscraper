from typing import Callable

import pytest

from recadero.config import BackoffStrategy, Config, RequestRetryConfig, SessionConfig
from recadero.exceptions import HTTPException
from recadero.types import (
    Request,
    RequestHandler,
    RequestMiddleware,
    RequestMiddlewareFactory,
    Response,
    ScheduleRequest,
)
from tests.mocks import MockRecadero, MockResponse


class MiddlewareEntrypoint:
    def __init__(self):
        self.response: dict | None = None
        self.before: bool | None = None
        self.after_flag: bool | None = None
        self.exception_seen: bool = False

    async def __call__(self, schedule_request: ScheduleRequest):
        await schedule_request(Request(url="https://api.test.com/v1", callback=self.parse))
        await schedule_request(Request(url="https://api.test.com/error", errback=self.handle_error))

    async def parse(self, response: Response, request: Request, before: bool):
        self.response = await response.json()
        self.before = before
        self.after_flag = request.state.get("after")

    async def handle_error(self, exc: Exception):
        self.exception_seen = isinstance(exc, HTTPException)


def register_via_decorator(app: MockRecadero, factory: RequestMiddlewareFactory):
    app.middleware(factory)


def register_via_add(app: MockRecadero, factory: RequestMiddlewareFactory):
    app.middleware.add(factory)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "register",
    [
        pytest.param(register_via_decorator, id="decorator"),
        pytest.param(register_via_add, id="add"),
    ],
)
async def test_middleware(
    mock_app: MockRecadero,
    register: Callable[[MockRecadero, RequestMiddlewareFactory], None],
):
    mock_app.server.add("https://api.test.com/v1", handler=lambda _: {"status": "OK"})
    mock_app.server.add("https://api.test.com/error", handler=lambda _: MockResponse(status=500))

    calls = {"before": 0, "after": 0, "exception": 0}

    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            calls["before"] += 1
            request.cb_kwargs["before"] = True
            try:
                response = await call_next(request)
            except HTTPException:
                calls["exception"] += 1
                raise
            calls["after"] += 1
            request.state["after"] = True
            return response

        return middleware

    register(mock_app, factory)

    entrypoint = MiddlewareEntrypoint()
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    mock_app.server.assert_all_routes_handled()

    assert entrypoint.response == {"status": "OK"}
    assert entrypoint.before is True
    assert entrypoint.after_flag is True
    assert entrypoint.exception_seen is True
    assert calls == {"before": 2, "after": 1, "exception": 1}


@pytest.mark.asyncio
async def test_middleware_registration_order_controls_wrapping(mock_app: MockRecadero):
    """First registered middleware is the outermost wrapper."""
    mock_app.server.add("https://api.test.com/v1", handler=lambda _: {"status": "OK"})

    order: list[str] = []

    def outer_factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            order.append("outer-before")
            response = await call_next(request)
            order.append("outer-after")
            return response

        return middleware

    def inner_factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            order.append("inner-before")
            response = await call_next(request)
            order.append("inner-after")
            return response

        return middleware

    mock_app.middleware.add(outer_factory)
    mock_app.middleware.add(inner_factory)

    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(Request(url="https://api.test.com/v1", callback=handle))

    async def handle():
        return None

    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    assert order == ["outer-before", "inner-before", "inner-after", "outer-after"]


@pytest.mark.asyncio
async def test_middleware_short_circuit_skips_dispatch_and_callback(mock_app: MockRecadero):
    """Middleware that returns without calling call_next short-circuits dispatch and callback."""
    mock_app.server.add("https://api.test.com/v1", handler=lambda _: {"status": "OK"})

    calls: list[str] = []

    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            calls.append("middleware")
            return None

        return middleware

    mock_app.middleware.add(factory)

    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(Request(url="https://api.test.com/v1", callback=callback))

    async def callback():
        calls.append("callback")

    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    assert calls == ["middleware"]


@pytest.mark.asyncio
async def test_middleware_catches_exception_skips_errback(mock_app: MockRecadero):
    """Middleware that catches the exception and returns None should skip the errback."""
    mock_app.server.add("https://api.test.com/error", handler=lambda _: MockResponse(status=500))

    calls: list[str] = []

    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            try:
                return await call_next(request)
            except HTTPException:
                calls.append("caught")
                return None

        return middleware

    mock_app.middleware.add(factory)

    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(Request(url="https://api.test.com/error", errback=errback))

    async def errback(exc: Exception):
        calls.append("errback")

    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    mock_app.server.assert_all_routes_handled()

    assert calls == ["caught"]


@pytest.mark.asyncio
async def test_middleware_reads_response_body_lazily_after_call_next(mock_app: MockRecadero):
    """Middleware can consume the response body after ``call_next`` returns.

    The response context manager is kept open by the per-request AsyncExitStack
    until the whole chain unwinds, so body reads work even though dispatch has
    already returned.
    """
    mock_app.server.add("https://api.test.com/v1", handler=lambda _: {"status": "OK"})

    captured: dict[str, object] = {}

    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            response = await call_next(request)
            assert response is not None
            captured["status"] = response.status
            captured["body"] = await response.json()
            return response

        return middleware

    mock_app.middleware.add(factory)

    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(Request(url="https://api.test.com/v1", callback=callback))

    async def callback(): ...

    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    mock_app.server.assert_all_routes_handled()

    assert captured == {"status": 200, "body": {"status": "OK"}}


@pytest.mark.asyncio
async def test_outer_middleware_catches_inner_exception(mock_app: MockRecadero):
    """Outer middleware can catch an exception raised by an inner middleware (or dispatch)."""
    mock_app.server.add("https://api.test.com/error", handler=lambda _: MockResponse(status=500))

    calls: list[str] = []

    def outer_factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            try:
                return await call_next(request)
            except HTTPException:
                calls.append("outer-caught")
                return None

        return middleware

    def inner_factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            calls.append("inner-before")
            try:
                return await call_next(request)
            except HTTPException:
                calls.append("inner-rethrow")
                raise

        return middleware

    mock_app.middleware.add(outer_factory)
    mock_app.middleware.add(inner_factory)

    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(Request(url="https://api.test.com/error", errback=errback))

    async def errback(exc: Exception):
        calls.append("errback")

    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    mock_app.server.assert_all_routes_handled()

    assert calls == ["inner-before", "inner-rethrow", "outer-caught"]


@pytest.mark.asyncio
async def test_inner_middleware_short_circuit_propagates_none_to_outer(mock_app: MockRecadero):
    """When an inner middleware returns ``None``, the outer sees ``None`` from ``call_next``."""
    mock_app.server.add("https://api.test.com/v1", handler=lambda _: {"status": "OK"})

    calls: list[str] = []
    received: dict[str, Response | None] = {}

    def outer_factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            calls.append("outer-before")
            response = await call_next(request)
            calls.append("outer-after")
            received["response"] = response
            return response

        return middleware

    def inner_factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            calls.append("inner-short-circuit")
            return None

        return middleware

    mock_app.middleware.add(outer_factory)
    mock_app.middleware.add(inner_factory)

    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(Request(url="https://api.test.com/v1", callback=callback))

    async def callback():
        calls.append("callback")

    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    assert calls == ["outer-before", "inner-short-circuit", "outer-after"]
    assert received["response"] is None


@pytest.mark.asyncio
async def test_middleware_factory_receives_dependencies(mock_app: MockRecadero):
    """Middleware factories receive injected dependencies via parameter names."""
    mock_app.server.add("https://api.test.com/v1", handler=lambda _: {"status": "OK"})

    captured: dict = {}

    def factory(schedule_request: ScheduleRequest, custom_dep: str) -> RequestMiddleware:
        captured["custom_dep"] = custom_dep
        captured["schedule_request"] = schedule_request

        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            return await call_next(request)

        return middleware

    mock_app.add_dependencies(custom_dep="injected")
    mock_app.middleware.add(factory)

    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(Request(url="https://api.test.com/v1", callback=callback))

    async def callback(): ...

    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    assert captured["custom_dep"] == "injected"
    assert callable(captured["schedule_request"])


def _retry_everything(app: MockRecadero, attempts: int = 1):
    app.config = Config(
        session=SessionConfig(
            retry=RequestRetryConfig(
                enabled=True,
                attempts=attempts,
                base_delay=0.01,
                backoff=BackoffStrategy.CONSTANT,
            ),
        ),
    )
    app.should_retry = lambda request, exc, retries: True


@pytest.mark.asyncio
async def test_middleware_failure_reaches_the_retry_policy(mock_app: MockRecadero):
    """A middleware turning a 200 into a failure is a failure of the attempt, not of the response."""
    mock_app.server.add("https://api.test.com/v1", handler=lambda _: {"status": "OK"}, repeat=2)

    attempts = 0
    errors: list[Exception] = []

    async def on_error(exc: Exception):
        errors.append(exc)

    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            nonlocal attempts
            response = await call_next(request)
            attempts += 1
            if attempts == 1:
                raise RuntimeError("bad payload")

            return response

        return middleware

    mock_app.middleware.add(factory)

    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(Request(url="https://api.test.com/v1", callback=callback, errback=on_error))

    async def callback(): ...

    mock_app.entrypoint(entrypoint)
    _retry_everything(mock_app)

    async with mock_app:
        await mock_app.wait()

    assert attempts == 2
    assert errors == []
    mock_app.server.assert_all_routes_handled()


@pytest.mark.asyncio
async def test_callback_failure_is_not_retried(mock_app: MockRecadero):
    """Retrying a callback failure would send the request again over a response already read."""
    mock_app.server.add("https://api.test.com/v1", handler=lambda _: {"status": "OK"})

    calls = 0
    errors: list[Exception] = []

    async def on_error(exc: Exception):
        errors.append(exc)

    async def callback():
        nonlocal calls
        calls += 1
        raise RuntimeError("bad payload")

    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(Request(url="https://api.test.com/v1", callback=callback, errback=on_error))

    mock_app.entrypoint(entrypoint)
    _retry_everything(mock_app)

    async with mock_app:
        await mock_app.wait()

    assert calls == 1
    assert [type(exc) for exc in errors] == [RuntimeError]
    mock_app.server.assert_all_routes_handled()


@pytest.mark.asyncio
async def test_middleware_can_swallow_a_failure_before_the_retry_policy(mock_app: MockRecadero):
    """Returning None means the middleware handled it, so there is nothing left to retry."""
    mock_app.server.add("https://api.test.com/error", handler=lambda _: MockResponse(status=500))

    errors: list[Exception] = []

    async def on_error(exc: Exception):
        errors.append(exc)

    def factory() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            try:
                return await call_next(request)
            except HTTPException:
                return None

        return middleware

    mock_app.middleware.add(factory)

    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(Request(url="https://api.test.com/error", errback=on_error))

    mock_app.entrypoint(entrypoint)
    _retry_everything(mock_app, attempts=3)

    async with mock_app:
        await mock_app.wait()

    assert errors == []
    mock_app.server.assert_all_routes_handled()
