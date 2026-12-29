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

**Recadero is an asyncio framework for collecting data from HTTP APIs in bulk.**

The scheduler dispatches requests from a priority queue through `aiohttp`,
`httpx` or `httpx2`. You can set rate and concurrency limits globally,
per hostname or by a custom grouping key. Recadero retries transient
failures with backoff and respects `Retry-After`.

Async callbacks process responses and can schedule more requests or pass
records to pipelines. Recadero selects the pipelines for each record by
its Python type. Applications run from the CLI or on an existing event loop.

[Quickstart](https://recadero.readthedocs.io/en/latest/quickstart.html) ·
[Configuration](https://recadero.readthedocs.io/en/latest/concepts/config.html) ·
[API reference](https://recadero.readthedocs.io/en/latest/api.html)

## Installation

Recadero requires Python 3.11 or later. Install it from
[PyPI](https://pypi.org/project/recadero/) with your preferred HTTP client.

```bash
pip install "recadero[aiohttp]"
```

The [installation guide](https://recadero.readthedocs.io/en/latest/installation.html)
covers `httpx`, `httpx2` and optional extras.

## Quickstart

This example fetches the star counts of three GitHub repositories.
Save it as `app.py`.

```python
from recadero import Recadero, Request, Response, ScheduleRequest

app = Recadero()


@app.entrypoint
async def fetch_repos(schedule_request: ScheduleRequest):
    for name in ("python/cpython", "django/django", "pallets/flask"):
        await schedule_request(Request(f"https://api.github.com/repos/{name}", callback=print_stars))


async def print_stars(response: Response):
    repo = await response.json()
    print(repo["full_name"], repo["stargazers_count"])
```

Run it with up to two requests at a time.

```bash
recadero app --concurrent-requests 2
```

`await schedule_request(...)` queues the request. The loop can submit the next
repository while the previous request is still in flight. You'll see one line per
successful response. The order can change between runs.

By default, Recadero retries timeouts and transient HTTP errors such as `503`
up to three times. If a request still fails, the other requests continue and
the command exits with code `1` once the run finishes.
The [quickstart](https://recadero.readthedocs.io/en/latest/quickstart.html)
shows how to aggregate results in a pipeline and check for missing data.
For an API with several methods, see
[typed endpoints](https://recadero.readthedocs.io/en/latest/concepts/endpoints.html).

## Control the request rate

Concurrency limits how many requests can run at once. A fast API can still receive
many requests per second. To space requests to each host 250 ms apart and limit
each host to four concurrent requests, run the app with these settings.

```bash
export SESSION_RATE_LIMIT_PER_GROUP=true
export SESSION_RATE_LIMIT_INTERVAL=0.25
export SESSION_RATE_LIMIT_GROUP_CONCURRENCY=4
recadero app
```

If an API limits requests by account or endpoint, use
[`group_by`](https://recadero.readthedocs.io/en/latest/concepts/config.html#custom-grouping)
to match that policy. With [adaptive rate limiting](https://recadero.readthedocs.io/en/latest/concepts/config.html#adaptive-rate-limiting),
a `429` can slow down one group while the others continue at their own rates.
A `Retry-After` header can pause the entire group, including queued retries.

## Examples

- [Sync a paginated catalog to PostgreSQL in batches](https://recadero.readthedocs.io/en/latest/catalog.html) · [Source](https://github.com/darkstussy/recadero/blob/main/examples/catalog_sync.py)
- [Adjust each host's request rate as responses arrive](https://github.com/darkstussy/recadero/blob/main/examples/adaptive_rate_limiting.py)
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
