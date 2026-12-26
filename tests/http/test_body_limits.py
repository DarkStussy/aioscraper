import pytest
from aiohttp import web

from recadero.config import Config, SessionConfig
from recadero.exceptions import HTTPException, ResponseTooLarge
from recadero.types import Request, Response, ScheduleRequest
from tests.mocks import MockRecadero, MockResponse

BODY_SIZE = 256 * 1024


class BodyEntrypoint:
    """Reads whole bodies and records what came back."""

    def __init__(self, *urls: str):
        self.urls = urls
        self.bodies: list[bytes] = []
        self.errors: list[Exception] = []

    async def __call__(self, schedule_request: ScheduleRequest):
        for url in self.urls:
            await schedule_request(Request(url=url, callback=self.parse, errback=self.on_error))

    async def parse(self, response: Response):
        self.bodies.append(await response.read())

    async def on_error(self, exc: Exception):
        self.errors.append(exc)


class StreamingEntrypoint:
    """Reads one chunk of the first response, then requests a second URL."""

    def __init__(self, stream_url: str, follow_up_url: str, chunk_size: int):
        self._stream_url = stream_url
        self._follow_up_url = follow_up_url
        self._chunk_size = chunk_size
        self.first_chunk: bytes | None = None
        self.follow_up: bytes | None = None
        self.errors: list[Exception] = []

    async def __call__(self, schedule_request: ScheduleRequest):
        await schedule_request(
            Request(url=self._stream_url, callback=self.stream, errback=self.on_error, buffer_body=False),
        )

    async def stream(self, response: Response, schedule_request: ScheduleRequest):
        async for chunk in response.iter_bytes(self._chunk_size):
            self.first_chunk = chunk
            break

        await schedule_request(Request(url=self._follow_up_url, callback=self.parse_follow_up, errback=self.on_error))

    async def parse_follow_up(self, response: Response):
        self.follow_up = await response.read()

    async def on_error(self, exc: Exception):
        self.errors.append(exc)


def _configure(app: MockRecadero, **session_kwargs):
    app.config = Config(session=SessionConfig(**session_kwargs))


@pytest.mark.asyncio
async def test_body_over_the_limit_is_rejected(mock_app: MockRecadero):
    mock_app.server.add("https://api.test.com/large", handler=lambda _: MockResponse(text="x" * BODY_SIZE))

    entrypoint = BodyEntrypoint("https://api.test.com/large")
    mock_app.entrypoint(entrypoint)
    _configure(mock_app, max_response_body_size=1024)

    async with mock_app:
        await mock_app.wait()

    assert not entrypoint.bodies
    assert len(entrypoint.errors) == 1
    assert isinstance(entrypoint.errors[0], ResponseTooLarge)
    assert entrypoint.errors[0].limit == 1024


@pytest.mark.asyncio
async def test_body_under_the_limit_is_read(mock_app: MockRecadero):
    mock_app.server.add("https://api.test.com/small", handler=lambda _: MockResponse(text="x" * 512))

    entrypoint = BodyEntrypoint("https://api.test.com/small")
    mock_app.entrypoint(entrypoint)
    _configure(mock_app, max_response_body_size=1024)

    async with mock_app:
        await mock_app.wait()

    assert not entrypoint.errors
    assert entrypoint.bodies == [b"x" * 512]


@pytest.mark.asyncio
async def test_a_body_under_the_default_is_read(mock_app: MockRecadero):
    """The default cap is 32 MiB, so an ordinary payload never meets it."""
    mock_app.server.add("https://api.test.com/large", handler=lambda _: MockResponse(text="x" * BODY_SIZE))

    entrypoint = BodyEntrypoint("https://api.test.com/large")
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    assert not entrypoint.errors
    assert entrypoint.bodies == [b"x" * BODY_SIZE]


@pytest.mark.asyncio
async def test_none_disables_the_cap(mock_app: MockRecadero):
    mock_app.server.add("https://api.test.com/large", handler=lambda _: MockResponse(text="x" * BODY_SIZE))

    entrypoint = BodyEntrypoint("https://api.test.com/large")
    mock_app.entrypoint(entrypoint)
    _configure(mock_app, max_response_body_size=None)

    async with mock_app:
        await mock_app.wait()

    assert not entrypoint.errors
    assert entrypoint.bodies == [b"x" * BODY_SIZE]


@pytest.mark.asyncio
async def test_error_body_is_truncated(mock_app: MockRecadero):
    mock_app.server.add(
        "https://api.test.com/boom",
        handler=lambda _: MockResponse(status=500, text="x" * BODY_SIZE),
    )

    entrypoint = BodyEntrypoint("https://api.test.com/boom")
    mock_app.entrypoint(entrypoint)
    _configure(mock_app, max_error_body_size=128)

    async with mock_app:
        await mock_app.wait()

    assert len(entrypoint.errors) == 1
    error = entrypoint.errors[0]
    assert isinstance(error, HTTPException)
    assert error.message == "x" * 128 + " [truncated]"


@pytest.mark.asyncio
async def test_short_error_body_is_kept_whole(mock_app: MockRecadero):
    mock_app.server.add(
        "https://api.test.com/boom",
        handler=lambda _: MockResponse(status=500, text="boom"),
    )

    entrypoint = BodyEntrypoint("https://api.test.com/boom")
    mock_app.entrypoint(entrypoint)
    _configure(mock_app, max_error_body_size=128)

    async with mock_app:
        await mock_app.wait()

    assert len(entrypoint.errors) == 1
    error = entrypoint.errors[0]
    assert isinstance(error, HTTPException)
    assert error.message == "boom"


@pytest.mark.asyncio
async def test_error_body_can_be_disabled(mock_app: MockRecadero):
    mock_app.server.add(
        "https://api.test.com/boom",
        handler=lambda _: MockResponse(status=500, text="boom"),
    )

    entrypoint = BodyEntrypoint("https://api.test.com/boom")
    mock_app.entrypoint(entrypoint)
    _configure(mock_app, max_error_body_size=0)

    async with mock_app:
        await mock_app.wait()

    assert len(entrypoint.errors) == 1
    error = entrypoint.errors[0]
    assert isinstance(error, HTTPException)
    assert error.message == ""


@pytest.mark.asyncio
async def test_error_body_ignores_the_response_limit(mock_app: MockRecadero):
    """A body too large to hand to a callback must still produce an HTTPException."""
    mock_app.server.add(
        "https://api.test.com/boom",
        handler=lambda _: MockResponse(status=500, text="x" * BODY_SIZE),
    )

    entrypoint = BodyEntrypoint("https://api.test.com/boom")
    mock_app.entrypoint(entrypoint)
    _configure(mock_app, max_response_body_size=1024, max_error_body_size=64)

    async with mock_app:
        await mock_app.wait()

    assert len(entrypoint.errors) == 1
    error = entrypoint.errors[0]
    assert isinstance(error, HTTPException)
    assert error.status_code == 500
    assert error.message == "x" * 64 + " [truncated]"


@pytest.mark.asyncio
async def test_early_break_releases_the_connection(mock_app: MockRecadero):
    """Abandoning a stream must not wedge the connection pool for later requests."""

    async def slow_stream(request: web.BaseRequest) -> web.StreamResponse:
        response = web.StreamResponse(status=200, headers={"Content-Type": "application/octet-stream"})
        await response.prepare(request)
        for _ in range(64):
            await response.write(b"x" * 8192)

        await response.write_eof()
        return response

    mock_app.server.add("https://api.test.com/stream", handler=slow_stream)
    mock_app.server.add("https://api.test.com/after", handler=lambda _: MockResponse(text="after"))

    entrypoint = StreamingEntrypoint("https://api.test.com/stream", "https://api.test.com/after", chunk_size=8192)
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    mock_app.server.assert_all_routes_handled()

    assert not entrypoint.errors
    assert entrypoint.first_chunk is not None
    assert len(entrypoint.first_chunk) <= 8192
    assert entrypoint.follow_up == b"after"
