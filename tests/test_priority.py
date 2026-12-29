import asyncio

import pytest

from recadero.config import Config, SchedulerConfig
from recadero.limits import Limit
from recadero.types import Request, Response, ScheduleRequest
from tests.mocks import MockRecadero, MockResponse


class PriorityEntrypoint:
    def __init__(self):
        self.order: list[int] = []

    async def __call__(self, schedule_request: ScheduleRequest):
        for priority in range(1, 4):
            await schedule_request(Request(url="https://api.test.com/v1", callback=self.parse, priority=priority))

    async def parse(self, response: Response, request: Request):
        self.order.append(request.priority)


@pytest.mark.asyncio
async def test_request_priority_order(mock_app: MockRecadero):
    async def handle_request(_) -> MockResponse:
        await asyncio.sleep(0.1)
        return MockResponse(text="OK")

    mock_app.server.add("https://api.test.com/v1", handler=handle_request, repeat=3)

    mock_app.config = Config(scheduler=SchedulerConfig(concurrent_requests=1, pending_requests=3))

    entrypoint = PriorityEntrypoint()
    mock_app.entrypoint(entrypoint)
    async with mock_app:
        await mock_app.wait()

    assert entrypoint.order == [1, 2, 3]
    mock_app.server.assert_all_routes_handled()


@pytest.mark.asyncio
@pytest.mark.parametrize("limited", [False, True])
async def test_equal_priorities_are_first_in_first_out(mock_app: MockRecadero, limited: bool):
    order: list[int] = []

    async def parse(index: int):
        order.append(index)

    @mock_app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest):
        for index in range(12):
            await schedule_request(
                Request(
                    url="https://api.test.com/v1",
                    callback=parse,
                    limit=Limit.concurrent("fifo", max_in_flight=1).by(1) if limited else (),
                    cb_kwargs={"index": index},
                    priority=-1 if index == 11 else 0,
                ),
            )

    mock_app.server.add("https://api.test.com/v1", handler=lambda _: MockResponse(text="OK"), repeat=12)
    mock_app.config = Config(
        scheduler=SchedulerConfig(concurrent_requests=1),
    )

    async with mock_app:
        await mock_app.wait()

    assert order == [11, *range(11)]
