"""A small typed GitHub client. Set GITHUB_TOKEN to make authenticated calls."""

import asyncio
import os
from dataclasses import dataclass, field
from typing import Annotated, Any

from recadero import Client, Limit, api


@dataclass
class Account(api.Auth):
    name: str
    token: str = field(repr=False)

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def limit_key(self) -> str:
        return self.name


@dataclass
class Repository:
    full_name: str


class Mapper:
    def load(self, data: Any, tp: Any) -> Any:
        if tp == (Repository | None) and isinstance(data["full_name"], str):
            return Repository(data["full_name"])
        raise ValueError("unexpected response")

    def dump(self, data: Any, tp: Any) -> Any:
        return data


service = api.ServiceBuilder(Mapper())


@service(
    "https://api.github.com",
    limit=Limit.concurrent("github.total", max_in_flight=8),
    anonymous_key="github:anonymous",
)
class GitHub(api.Api[Account | None]):
    @api.get("repos/{owner}/{repo}", auth="optional")
    async def repo(
        self, owner: str, repo: str, *, etag: Annotated[str | None, api.Header("If-None-Match")] = None
    ) -> api.Reply[Repository | None]:
        raise NotImplementedError


async def main():
    token = os.environ.get("GITHUB_TOKEN")
    account = Account("reader", token) if token else None
    async with Client() as client:
        github = GitHub(client, account)
        reply = await github.repo("python", "cpython")
        if reply.value is not None:
            print(reply.value.full_name, reply.headers.get("ETag"))


if __name__ == "__main__":
    asyncio.run(main())
