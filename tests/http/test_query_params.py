import pytest

from recadero.types import Request, Response, ScheduleRequest
from tests.mocks import MockRecadero


class Entrypoint:
    def __init__(self):
        self.seen: dict[str, str] | None = None

    async def __call__(self, schedule_request: ScheduleRequest):
        await schedule_request(
            Request(
                url="https://api.test.com/params?static=1",
                method="GET",
                params={"q": "test", "page": 2},
                callback=self.parse,
            ),
        )

    async def parse(self, response: Response, request: Request):
        self.seen = await response.json()


@pytest.mark.asyncio
async def test_query_params_passed(mock_app: MockRecadero):
    mock_app.server.add("https://api.test.com/params", handler=lambda r: dict(r.query))

    entrypoint = Entrypoint()
    mock_app.entrypoint(entrypoint)

    async with mock_app:
        await mock_app.wait()

    mock_app.server.assert_all_routes_handled()

    assert entrypoint.seen == {"static": "1", "q": "test", "page": "2"}


@pytest.mark.asyncio
async def test_params_extend_a_query_the_url_already_has(mock_app: MockRecadero):
    """Both backends append, so a key present in the URL is not replaced."""
    seen: list[list[tuple[str, str]]] = []
    mock_app.server.add(
        "https://api.test.com/params",
        handler=lambda r: seen.append(list(r.query.items())) or {},
    )

    @mock_app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(Request(url="https://api.test.com/params?tag=old", params={"tag": "new"}))

    async with mock_app:
        await mock_app.wait()

    assert seen == [[("tag", "old"), ("tag", "new")]]
