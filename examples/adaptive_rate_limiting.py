"""Run with python examples/adaptive_rate_limiting.py from the repository root.

Each host starts at one request every 0.5 seconds. Responses and transport
errors adjust that host's interval within the configured range.
"""

import asyncio

from recadero import Call, Client, Request, Response, each
from recadero.config import AdaptiveRateLimitConfig, Config, RateLimitConfig, SessionConfig
from recadero.exceptions import ClientException

limits = RateLimitConfig(
    per_group=True,
    default_interval=0.5,
    adaptive=AdaptiveRateLimitConfig(min_interval=0.1, max_interval=10.0),
)


async def status(response: Response) -> int:
    return response.status


def get(url: str) -> Call[int]:
    return Call(Request(url), status)


async def main() -> None:
    urls = ("https://api.github.com/users/octocat", "https://pypi.org/pypi/recadero/json")
    config = Config(session=SessionConfig(rate_limit=limits))
    async with Client(config=config) as client:

        async def check(url: str) -> None:
            try:
                code = await client.fetch(get, url)
            except ClientException as error:
                print(url, error)
            else:
                print(url, code)

        await each(urls * 10, check, limit=4)


if __name__ == "__main__":
    asyncio.run(main())
