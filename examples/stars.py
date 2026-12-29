"""Run with python examples/stars.py from the repository root."""

import asyncio
from http import HTTPStatus

from recadero import Call, Client, Request, Response, each
from recadero.exceptions import HTTPException


async def parse_stars(response: Response) -> int:
    return int((await response.json())["stargazers_count"])


def stars(repo: str) -> Call[int]:
    return Call(Request(f"https://api.github.com/repos/{repo}"), parse_stars)


async def main() -> None:
    repos = ("python/cpython", "django/django", "pallets/flask")
    counts: list[int] = []

    async with Client() as client:

        async def collect(repo: str) -> None:
            try:
                async with asyncio.timeout(30):
                    count = await client.fetch(stars, repo)
            except HTTPException as error:
                if error.status_code != HTTPStatus.NOT_FOUND:
                    raise
                print("Skipped", repo)
                return

            print(repo, count)
            counts.append(count)

        await each(repos, collect, limit=2)

    print(f"{len(counts)}/{len(repos)} repositories, {sum(counts)} stars")


if __name__ == "__main__":
    asyncio.run(main())
