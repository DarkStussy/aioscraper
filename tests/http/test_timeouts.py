import asyncio

import pytest
from aiohttp import web

from recadero.config import Config, SessionConfig
from recadero.exceptions import InvalidRequestData, TransportTimeout
from recadero.types import Request, Response, ScheduleRequest
from tests.mocks import MockRecadero, MockResponse

# Long enough to expire on the response and not on the connect: anyio leaks the socket of a connect
# canceled as it completes, and the ResourceWarning then fails whichever test is running at the time.
CONNECTED_TIMEOUT = 0.2


class Entrypoint:
    def __init__(self, timeout: float | None):
        self.timeout = timeout
        self.result: str | None = None
        self.error: Exception | None = None

    async def __call__(self, schedule_request: ScheduleRequest):
        await schedule_request(
            Request(
                url="https://api.test.com/slow",
                method="GET",
                timeout=self.timeout,
                callback=self.parse,
                errback=self.on_error,
            ),
        )

    async def parse(self, response: Response):
        self.result = await response.text()

    async def on_error(self, exc: Exception):
        self.error = exc


@pytest.mark.asyncio
async def test_request_timeout_triggers_errback(mock_app: MockRecadero):
    async def slow_handler(_):
        await asyncio.sleep(1.0)
        return MockResponse(text="ok")

    mock_app.server.add("https://api.test.com/slow", handler=slow_handler)

    entrypoint = Entrypoint(timeout=CONNECTED_TIMEOUT)
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    assert isinstance(entrypoint.error, TransportTimeout)
    assert entrypoint.result is None


@pytest.mark.asyncio
async def test_no_timeout_succeeds(mock_app: MockRecadero):
    mock_app.server.add("https://api.test.com/slow", handler=lambda _: MockResponse(text="ok"))

    entrypoint = Entrypoint(timeout=1.0)
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    assert entrypoint.result == "ok"
    assert entrypoint.error is None


@pytest.mark.asyncio
async def test_global_timeout_from_config(mock_app: MockRecadero):
    async def slow_handler(_):
        await asyncio.sleep(1.0)
        return MockResponse(text="ok")

    mock_app.server.add("https://api.test.com/slow", handler=slow_handler)

    entrypoint = Entrypoint(timeout=None)
    mock_app.entrypoint(entrypoint)

    mock_app.config = Config(session=SessionConfig(timeout=CONNECTED_TIMEOUT))

    async with mock_app:
        await mock_app.wait()

    assert entrypoint.result is None
    assert isinstance(entrypoint.error, TransportTimeout)
    # the class aiohttp raises on its own, which a policy written for it still catches
    assert isinstance(entrypoint.error, asyncio.TimeoutError)


class _StreamEntrypoint:
    def __init__(self, url: str, timeout: float | None):
        self._url = url
        self._timeout = timeout
        self.error: Exception | None = None
        self.body: bytes | None = None

    async def __call__(self, schedule_request: ScheduleRequest):
        await schedule_request(
            Request(url=self._url, timeout=self._timeout, callback=self.parse, errback=self.on_error),
        )

    async def parse(self, response: Response):
        self.body = await response.read()

    async def on_error(self, exc: Exception):
        self.error = exc


def _drip(chunks: int, pause: float):
    "A body that arrives one chunk at a time, each within any per-phase read timeout."

    async def handler(request: web.BaseRequest) -> web.StreamResponse:
        response = web.StreamResponse(status=200)
        await response.prepare(request)
        for _ in range(chunks):
            await response.write(b"x" * 8)
            await asyncio.sleep(pause)

        await response.write_eof()
        return response

    return handler


@pytest.mark.asyncio
async def test_the_timeout_is_a_budget_for_the_whole_response(mock_app: MockRecadero):
    """A drip-fed body must not outlive the timeout on any backend: httpx times each phase, not the
    request, so the framework holds the budget itself."""
    mock_app.server.add("https://api.test.com/drip", handler=_drip(chunks=40, pause=0.05))

    entrypoint = _StreamEntrypoint("https://api.test.com/drip", timeout=0.3)
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    assert entrypoint.body is None
    assert isinstance(entrypoint.error, TransportTimeout)


@pytest.mark.asyncio
async def test_a_body_within_the_budget_is_read_whole(mock_app: MockRecadero):
    mock_app.server.add("https://api.test.com/drip", handler=_drip(chunks=4, pause=0.01))

    entrypoint = _StreamEntrypoint("https://api.test.com/drip", timeout=5.0)
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    assert entrypoint.error is None
    assert entrypoint.body == b"x" * 32


@pytest.mark.parametrize("timeout", [0, -1.0, float("nan"), float("inf")])
@pytest.mark.asyncio
async def test_a_non_positive_timeout_is_rejected(mock_app: MockRecadero, timeout: float):
    """Every backend gets the same answer, instead of aiohttp and httpx each inventing one."""
    sent: list[Request] = []

    @mock_app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest):
        with pytest.raises(InvalidRequestData, match="positive"):
            await schedule_request(Request(url="https://api.test.com/slow", timeout=timeout))

        sent.append(await schedule_request(Request(url="https://api.test.com/slow", timeout=1.0)))

    mock_app.server.add("https://api.test.com/slow", handler=lambda _: MockResponse(text="ok"))

    async with mock_app:
        result = await mock_app.wait()

    assert len(sent) == 1
    assert result.ok is True
