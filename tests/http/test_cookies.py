from typing import Any

import pytest

from recadero.types import Request, Response, ScheduleRequest
from tests.mocks import MockRecadero, MockResponse


class Entrypoint:
    def __init__(self):
        self.seen_cookies: dict[str, str] | None = None
        self.response_cookies: dict[str, Any] | None = None

    async def __call__(self, schedule_request: ScheduleRequest):
        await schedule_request(
            Request(
                url="https://api.test.com/cookies",
                method="GET",
                cookies={"session": "abc123"},
                callback=self.parse,
            ),
        )

    async def parse(self, response: Response, request: Request):
        self.seen_cookies = await response.json()
        self.response_cookies = response.cookies


@pytest.mark.asyncio
async def test_cookies_passed_to_server(mock_app: MockRecadero):
    mock_app.server.add(
        "https://api.test.com/cookies",
        handler=lambda r: {"session": r.cookies.get("session")},
    )

    entrypoint = Entrypoint()
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    mock_app.server.assert_all_routes_handled()

    assert entrypoint.seen_cookies == {"session": "abc123"}


@pytest.mark.asyncio
async def test_cookies_received_from_server(mock_app: MockRecadero):
    mock_app.server.add(
        "https://api.test.com/cookies",
        handler=lambda _: MockResponse(json={"ok": True}, headers={"Set-Cookie": "token=xyz; Path=/"}),
    )

    entrypoint = Entrypoint()
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    mock_app.server.assert_all_routes_handled()

    assert entrypoint.response_cookies is not None
    assert entrypoint.response_cookies["token"].value == "xyz"
