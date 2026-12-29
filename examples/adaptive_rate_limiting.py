"""Run with python examples/adaptive_rate_limiting.py from the repository root.

Each host starts at one request every 0.5 seconds. Responses and transport
errors adjust that host's interval within the configured range.
"""

import asyncio

from yarl import URL

from recadero import Call, Client, Limit, Request, Response, each
from recadero.exceptions import ClientException

PACE = Limit.adaptive("host", initial_seconds=0.5, min_seconds=0.1, max_seconds=10)


async def status(response: Response) -> int:
    return response.status


def get(url: str) -> Call[int]:
    host = URL(url).host
    if not host:
        raise ValueError("Expected an absolute URL")
    return Call(Request(url, limit=PACE.by(host)), status)


async def main() -> None:
    urls = ("https://api.github.com/users/octocat", "https://pypi.org/pypi/recadero/json")
    async with Client() as client:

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
