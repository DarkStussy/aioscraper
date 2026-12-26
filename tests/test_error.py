import pytest

from recadero.exceptions import ClientException, HTTPException
from recadero.types import Request, Response, ScheduleRequest
from tests.mocks import MockRecadero, MockResponse


class Entrypoint:
    def __init__(self):
        self.status = None
        self.response_data = None

    async def __call__(self, schedule_request: ScheduleRequest):
        await schedule_request(Request(url="https://api.test.com/v1", errback=self.errback))

    async def errback(self, exc: ClientException):
        if isinstance(exc, HTTPException):
            self.status = exc.status_code
            self.response_data = exc.message


@pytest.mark.asyncio
async def test_error(mock_app: MockRecadero):
    response_data = "Internal Server Error"
    mock_app.server.add(
        "https://api.test.com/v1",
        handler=lambda _: MockResponse(status=500, text=response_data),
    )

    entrypoint = Entrypoint()
    mock_app.entrypoint(entrypoint)
    async with mock_app:
        await mock_app.wait()

    assert entrypoint.status == 500
    assert entrypoint.response_data == response_data
    mock_app.server.assert_all_routes_handled()


class CallbackErrorEntrypoint:
    def __init__(self):
        self.exc_message = None
        self.request_url = None

    async def __call__(self, schedule_request: ScheduleRequest):
        await schedule_request(Request(url="https://api.test.com/v2", callback=self.parse, errback=self.errback))

    async def parse(self, response: Response):
        raise RuntimeError("parse failed")

    async def errback(self, exc: Exception, request: Request):
        self.exc_message = str(exc)
        self.request_url = request.url


@pytest.mark.asyncio
async def test_callback_error_triggers_errback(mock_app: MockRecadero):
    mock_app.server.add("https://api.test.com/v2")

    entrypoint = CallbackErrorEntrypoint()
    mock_app.entrypoint(entrypoint)
    async with mock_app:
        await mock_app.wait()

    assert entrypoint.exc_message == "parse failed"
    assert entrypoint.request_url == "https://api.test.com/v2"
    mock_app.server.assert_all_routes_handled()


class ErrbackKwargsEntrypoint:
    def __init__(self):
        self.status = None
        self.meta = None

    async def __call__(self, schedule_request: ScheduleRequest):
        await schedule_request(
            Request(url="https://api.test.com/v3", errback=self.errback, cb_kwargs={"meta": "value"})
        )

    async def errback(self, exc: ClientException, meta: str):
        if isinstance(exc, HTTPException):
            self.status = exc.status_code
        self.meta = meta


@pytest.mark.asyncio
async def test_errback_receives_cb_kwargs(mock_app: MockRecadero):
    mock_app.server.add(
        "https://api.test.com/v3",
        handler=lambda _: MockResponse(status=503, text="Service Unavailable"),
    )

    entrypoint = ErrbackKwargsEntrypoint()
    mock_app.entrypoint(entrypoint)
    async with mock_app:
        await mock_app.wait()

    assert entrypoint.status == 503
    assert entrypoint.meta == "value"
    mock_app.server.assert_all_routes_handled()
