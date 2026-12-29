"""A small typed GitHub client. Set GITHUB_TOKEN before running."""

import asyncio
import os
from dataclasses import dataclass, field
from typing import Annotated, Any

from recadero import Client, Limit, api


@dataclass
class Account:
    name: str
    token: str = field(repr=False)


@dataclass
class Repository:
    full_name: str


class Codec:
    def load(self, data: Any, tp: Any) -> Any:
        if tp == (Repository | None) and isinstance(data["full_name"], str):
            return Repository(data["full_name"])
        raise ValueError("unexpected response")

    def dump(self, data: Any, tp: Any) -> Any:
        raise TypeError("no request bodies on this API")


class GitHub(api.Api[Account]):
    __api__ = api.Settings(
        Account,
        "https://api.github.com",
        Codec(),
        headers=lambda account: {"Authorization": f"Bearer {account.token}"},
        limit=Limit.concurrent("github.total", max_in_flight=8),
        limit_by=lambda account: account.name,
    )

    @api.get("repos/{owner}/{repo}")
    async def repo(
        self, owner: str, repo: str, *, etag: Annotated[str | None, api.Header("If-None-Match")] = None
    ) -> api.Reply[Repository | None]:
        raise NotImplementedError


async def main():
    account = Account("reader", os.environ["GITHUB_TOKEN"])
    async with Client() as client:
        github = GitHub(client, account)
        reply = await github.repo("python", "cpython")
        if reply.value is not None:
            print(reply.value.full_name, reply.headers.get("ETag"))


if __name__ == "__main__":
    asyncio.run(main())
