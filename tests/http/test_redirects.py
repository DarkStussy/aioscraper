import pytest

from recadero.exceptions import TooManyRedirects
from recadero.types import Request, Response, ScheduleRequest
from tests.mocks import MockRecadero, MockResponse


class Entrypoint:
    def __init__(self, allow_redirects: bool):
        self.allow_redirects = allow_redirects
        self.final_url: str | None = None
        self.status: int | None = None

    async def __call__(self, schedule_request: ScheduleRequest):
        await schedule_request(
            Request(
                url="https://api.test.com/redirect",
                method="GET",
                allow_redirects=self.allow_redirects,
                callback=self.parse,
            ),
        )

    async def parse(self, response: Response):
        self.final_url = response.url
        self.status = response.status


@pytest.mark.asyncio
async def test_redirect_followed(mock_app: MockRecadero):
    mock_app.server.add(
        "https://api.test.com/redirect",
        handler=lambda _: MockResponse(status=302, headers={"Location": "https://api.test.com/final"}),
    )
    mock_app.server.add("https://api.test.com/final", handler=lambda _: MockResponse(text="done"))

    entrypoint = Entrypoint(allow_redirects=True)
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    mock_app.server.assert_all_routes_handled()

    assert entrypoint.status == 200
    assert entrypoint.final_url == "https://api.test.com/final"


@pytest.mark.asyncio
async def test_redirect_not_followed(mock_app: MockRecadero):
    mock_app.server.add(
        "https://api.test.com/redirect",
        handler=lambda _: MockResponse(status=302, headers={"Location": "https://api.test.com/final"}),
    )

    entrypoint = Entrypoint(allow_redirects=False)
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    mock_app.server.assert_no_unused_routes(ignore_infinite_repeats=True)

    assert entrypoint.status == 302
    assert entrypoint.final_url == "https://api.test.com/redirect"


class _LoopEntrypoint:
    def __init__(self, url: str):
        self._url = url
        self.error: Exception | None = None

    async def __call__(self, schedule_request: ScheduleRequest):
        await schedule_request(Request(url=self._url, errback=self.on_error))

    async def on_error(self, exc: Exception):
        self.error = exc


@pytest.mark.asyncio
async def test_a_redirect_loop_is_the_same_error_on_every_backend(mock_app: MockRecadero):
    mock_app.server.add(
        "https://api.test.com/loop",
        handler=lambda _: MockResponse(status=302, headers={"Location": "https://api.test.com/loop"}),
        repeat=64,
    )

    entrypoint = _LoopEntrypoint("https://api.test.com/loop")
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    assert isinstance(entrypoint.error, TooManyRedirects)
