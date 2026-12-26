from typing import Any

import pytest

from recadero.types import Request, Response, ScheduleRequest
from tests.mocks import MockRecadero


class Entrypoint:
    def __init__(self, payload: bytes):
        self.payload = payload
        self.response_data: dict[str, Any] | None = None

    async def __call__(self, schedule_request: ScheduleRequest):
        await schedule_request(
            Request(
                url="https://api.test.com/binary",
                method="POST",
                data=self.payload,
                headers={"Content-Type": "application/octet-stream"},
                callback=self.parse,
            ),
        )

    async def parse(self, response: Response):
        self.response_data = await response.json()


@pytest.mark.asyncio
async def test_binary_body_sent_as_bytes(mock_app: MockRecadero):
    payload = bytes(range(256)) * 4  # 1 KB of binary data
    seen_body: bytes | None = None

    async def handler(req):
        nonlocal seen_body
        seen_body = await req.read()
        return {"length": len(seen_body) if seen_body is not None else 0}

    mock_app.server.add("https://api.test.com/binary", method="POST", handler=handler)

    entrypoint = Entrypoint(payload)
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    mock_app.server.assert_all_routes_handled()

    assert seen_body == payload
    assert entrypoint.response_data is not None
    assert entrypoint.response_data["length"] == len(payload)
