import pytest

from recadero.exceptions import HTTPException
from recadero.types import Request, Response, ScheduleRequest
from tests.mocks import MockRecadero, MockResponse


class Entrypoint:
    def __init__(self, status: int):
        self.status = status
        self.seen_error: HTTPException | None = None
        self.seen_response: Response | None = None

    async def __call__(self, schedule_request: ScheduleRequest):
        await schedule_request(
            Request(
                url=f"https://api.test.com/{self.status}",
                method="GET",
                callback=self.parse,
                errback=self.on_error,
            ),
        )

    async def parse(self, response: Response):
        self.seen_response = response

    async def on_error(self, exc: Exception):
        if isinstance(exc, HTTPException):
            self.seen_error = exc


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 404, 500])
async def test_status_errors_raise_http_exception(mock_app: MockRecadero, status: int):
    mock_app.server.add(f"https://api.test.com/{status}", handler=lambda _: MockResponse(status=status))

    entrypoint = Entrypoint(status)
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    assert entrypoint.seen_response is None
    assert isinstance(entrypoint.seen_error, HTTPException)
    assert entrypoint.seen_error.status_code == status
    assert entrypoint.seen_error.url == f"https://api.test.com/{status}"


@pytest.mark.asyncio
async def test_status_ok_calls_callback(mock_app: MockRecadero):
    mock_app.server.add("https://api.test.com/200", handler=lambda _: {"ok": True})

    entrypoint = Entrypoint(200)
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    assert entrypoint.seen_error is None
    assert entrypoint.seen_response is not None
    assert entrypoint.seen_response.status == 200
