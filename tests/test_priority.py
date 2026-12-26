import asyncio

import pytest

from aioscraper.config import Config, RateLimitConfig, SchedulerConfig, SessionConfig
from aioscraper.types import Request, Response, ScheduleRequest
from tests.mocks import MockAIOScraper, MockResponse


class PriorityScraper:
    def __init__(self):
        self.order: list[int] = []

    async def __call__(self, schedule_request: ScheduleRequest):
        for priority in range(1, 4):
            await schedule_request(Request(url="https://api.test.com/v1", callback=self.parse, priority=priority))

    async def parse(self, response: Response, request: Request):
        self.order.append(request.priority)


@pytest.mark.asyncio
async def test_request_priority_order(mock_aioscraper: MockAIOScraper):
    async def handle_request(_) -> MockResponse:
        await asyncio.sleep(0.1)
        return MockResponse(text="OK")

    mock_aioscraper.server.add("https://api.test.com/v1", handler=handle_request, repeat=3)

    mock_aioscraper.config = Config(scheduler=SchedulerConfig(concurrent_requests=1, pending_requests=3))

    scraper = PriorityScraper()
    mock_aioscraper(scraper)
    async with mock_aioscraper:
        await mock_aioscraper.wait()

    assert scraper.order == [1, 2, 3]
    mock_aioscraper.server.assert_all_routes_handled()


@pytest.mark.asyncio
@pytest.mark.parametrize("per_group", [False, True])
async def test_equal_priorities_are_first_in_first_out(mock_aioscraper: MockAIOScraper, per_group: bool):
    order: list[int] = []

    async def parse(index: int):
        order.append(index)

    @mock_aioscraper
    async def run(schedule_request: ScheduleRequest):
        for index in range(12):
            await schedule_request(
                Request(
                    url="https://api.test.com/v1",
                    callback=parse,
                    cb_kwargs={"index": index},
                    priority=-1 if index == 11 else 0,
                ),
            )

    mock_aioscraper.server.add("https://api.test.com/v1", handler=lambda _: MockResponse(text="OK"), repeat=12)
    mock_aioscraper.config = Config(
        scheduler=SchedulerConfig(concurrent_requests=1),
        session=SessionConfig(rate_limit=RateLimitConfig(per_group=per_group)),
    )

    async with mock_aioscraper:
        await mock_aioscraper.wait()

    assert order == [11, *range(11)]
