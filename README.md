<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/darkstussy/recadero/main/docs/static/recadero_dark.png">
    <img src="https://raw.githubusercontent.com/darkstussy/recadero/main/docs/static/recadero.png" alt="recadero logo" width="340">
  </picture>
</p>

<p align="center">
  <a href="https://recadero.readthedocs.io/en/latest/installation.html"><img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-624BD3?style=flat-square&amp;logo=python&amp;logoColor=white&amp;labelColor=27253B"></a>
  <a href="https://pypi.org/project/recadero/"><img alt="PyPI version" src="https://img.shields.io/pypi/v/recadero?label=PyPI&amp;color=624BD3&amp;style=flat-square&amp;logo=pypi&amp;logoColor=white&amp;labelColor=27253B"></a>
  <a href="https://pypistats.org/packages/recadero"><img alt="Monthly PyPI downloads" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fshieldcn.dev%2Fpypi%2Fdm%2Frecadero.json&amp;query=%24.value&amp;label=Downloads&amp;color=624BD3&amp;style=flat-square&amp;logo=pypi&amp;logoColor=white&amp;labelColor=27253B"></a>
  <a href="https://github.com/darkstussy/recadero/blob/main/LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/License-MIT-624BD3?style=flat-square&amp;logo=opensourceinitiative&amp;logoColor=white&amp;labelColor=27253B"></a>
  <a href="https://github.com/darkstussy/recadero/actions/workflows/tests.yml"><img alt="Test status" src="https://img.shields.io/github/actions/workflow/status/darkstussy/recadero/tests.yml?branch=main&amp;style=flat-square&amp;logo=githubactions&amp;logoColor=white&amp;label=Tests&amp;labelColor=27253B"></a>
  <a href="https://codecov.io/gh/darkstussy/recadero"><img alt="Code coverage" src="https://img.shields.io/codecov/c/github/darkstussy/recadero/main?label=Coverage&amp;style=flat-square&amp;logo=codecov&amp;logoColor=white&amp;labelColor=27253B"></a>
  <a href="https://recadero.readthedocs.io/en/latest/"><img alt="Documentation build" src="https://img.shields.io/readthedocs/recadero?style=flat-square&amp;logo=readthedocs&amp;logoColor=white&amp;label=Docs&amp;labelColor=27253B"></a>
</p>

**Recadero collects data from HTTP APIs with asyncio.**

Use `await client.fetch(stars, repo)` to get a typed result. Tasks that share
a client also share its HTTP session, priority queue, rate limits and retries.
You can set limits for a host, an account or several methods with a common quota.

[Quickstart](https://recadero.readthedocs.io/en/latest/quickstart.html) ·
[Configuration](https://recadero.readthedocs.io/en/latest/concepts/config.html) ·
[API reference](https://recadero.readthedocs.io/en/latest/api.html)

## Installation

Use Python 3.11 or later. The examples below work with Recadero 0.20.0 or later.
The experimental [typed API classes](https://recadero.readthedocs.io/en/latest/concepts/account-api.html)
require 0.21.0 or later.

```bash
python -m pip install "recadero[aiohttp]>=0.21.0"
```

To run this checkout, use `python -m pip install -e ".[aiohttp]"` from the project root.
The [installation guide](https://recadero.readthedocs.io/en/latest/installation.html)
also covers `httpx` and `httpx2`.

## Quickstart

Save this as `stars.py` and run `python stars.py` to print a GitHub repository's
star count.

```python
import asyncio

from recadero import Call, Client, Request, Response


async def parse_stars(response: Response) -> int:
    return int((await response.json())["stargazers_count"])


def stars(repo: str) -> Call[int]:
    return Call(Request(f"https://api.github.com/repos/{repo}"), parse_stars)


async def main() -> None:
    async with Client() as client:
        async with asyncio.timeout(30):
            print(await client.fetch(stars, "python/cpython"))


if __name__ == "__main__":
    asyncio.run(main())
```

The `stars` function pairs a request with a parser. Its return type
`Call[int]` tells the type checker that `await client.fetch(stars, repo)`
returns an integer. The timeout covers queueing, retries and parsing.

## Fetch a batch

Replace `main` with the following code to fetch two repositories at a time.

```python
from recadero import each


async def main() -> None:
    repos = ("python/cpython", "django/django", "pallets/flask")
    async with Client() as client:

        async def show(repo: str) -> None:
            print(repo, await client.fetch(stars, repo))

        await each(repos, show, limit=2)
```

`each` reads a regular or async iterable as slots open up. The limit covers
the whole operation, including any pagination or writes you await in `show`.
An unhandled error cancels the other operations, as in `asyncio.TaskGroup`.
The [quickstart](https://recadero.readthedocs.io/en/latest/quickstart.html)
shows how to skip a missing repository and total the successful results.

## Control the request rate

Declare the quota where you build the request. This version of `stars` spaces
starts at least 250 ms apart across all repositories on the same client.

```python
from recadero import Limit

github = Limit.every("github", seconds=0.25)


def stars(repo: str) -> Call[int]:
    url = f"https://api.github.com/repos/{repo}"
    return Call(Request(url, limit=github.by("public")), parse_stars)
```

Use `.by(account_id)` to give each account its own quota. Pass a tuple
to enforce several [limits](https://recadero.readthedocs.io/en/latest/concepts/config.html#rate-limiting)
together. A `429` pauses all keys in `Request.limit`, including shared
account quotas. Keys supplied only by a client `rule` stay available to
other accounts. Use the same client for all requests that share a quota.
Multiple processes sharing one account are unsupported in this beta.

Upgrading from 0.19? See the [migration guide](https://recadero.readthedocs.io/en/latest/concepts/config.html#migrating-from-group-settings)
for replacements for `group_by`, `GroupPolicy` and `SESSION_RATE_LIMIT_*`.

## Integrate with an application

In an async service, open one `Client` per worker at startup and close it
at shutdown. See the [client guide](https://recadero.readthedocs.io/en/latest/concepts/client.html)
for timeouts, cancellation and processing large inputs.

For a [CLI app with pipelines](https://recadero.readthedocs.io/en/latest/application.html),
use `Recadero`. Its entrypoint can [request `fetch: Fetch`](https://recadero.readthedocs.io/en/latest/concepts/wiring.html#entrypoint-fetch)
to await an endpoint on the same scheduler as callbacks registered with
`@app.on` or `Request(callback=...)`.

## Examples

- [Fetch GitHub star counts and handle missing repositories](examples/stars.py)
- [Share a client across FastAPI requests](examples/web_client.py)
- [Adjust each host's request rate as responses arrive](examples/adaptive_rate_limiting.py)
- [Sync a paginated catalog to PostgreSQL in batches](https://recadero.readthedocs.io/en/latest/catalog.html) · [Source](https://github.com/darkstussy/recadero/blob/main/examples/catalog_sync.py)
- [Process jobs from Redis Pub/Sub](https://github.com/darkstussy/recadero/blob/main/examples/queue_consumer.py)
- [Run a worker inside FastAPI](https://github.com/darkstussy/recadero/blob/main/examples/web_service.py)
- [Load configuration from TOML](https://github.com/darkstussy/recadero/blob/main/examples/third_party_config.py)
- [Follow pagination links and parse HTML with BeautifulSoup](https://github.com/darkstussy/recadero/blob/main/examples/quotes.py)

## Local benchmarks

Measure throughput and peak client memory against a local JSON server. The
[benchmark suite](https://recadero.readthedocs.io/en/latest/benchmarks.html)
also shows how many requests reach the server during a `Retry-After` pause.

## Project status

Recadero is in beta. Pin the version you deploy and check the
[changelog](https://github.com/darkstussy/recadero/blob/main/CHANGELOG.md) for breaking changes before upgrading.

[Documentation](https://recadero.readthedocs.io/) ·
[Contributing](https://recadero.readthedocs.io/en/latest/contributing.html) ·
[MIT license](https://github.com/darkstussy/recadero/blob/main/LICENSE)
