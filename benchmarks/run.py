"""Measure Recadero against a local HTTP server. See docs/benchmarks.rst."""

import argparse
import asyncio
import json
import multiprocessing
import platform
import sys
from concurrent.futures import ProcessPoolExecutor
from importlib.metadata import version
from time import perf_counter

from aiohttp import web
from aiohttp.test_utils import TestServer

from recadero import Limit, Pipeline, Recadero, Request, Response, ScheduleRequest, run
from recadero.config import (
    Config,
    HttpBackend,
    SchedulerConfig,
    SessionConfig,
)

SCENARIOS = ("baseline", "latency", "retry", "adaptive")
RETRY_AFTER = 1


def peak_rss_mib() -> float | None:
    if sys.platform not in {"darwin", "linux"}:
        return None

    import resource

    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(rss / (1024**2 if sys.platform == "darwin" else 1024), 2)


async def collect(url: str, scenario: str, args: argparse.Namespace):
    limited = scenario in {"retry", "adaptive"}
    pace = Limit.adaptive("api", initial_seconds=0.001) if scenario == "adaptive" else Limit.every("api", seconds=0.001)
    limits = pace.by(1) if limited else ()
    config = Config(
        session=SessionConfig(http_backend=HttpBackend.AIOHTTP),
        scheduler=SchedulerConfig(concurrent_requests=args.concurrency, ready_queue_max_size=2 * args.concurrency),
    )
    app = Recadero(config=config, rule=(lambda _: limits) if scenario == "retry" else None)

    @app.entrypoint
    async def fetch(schedule_request: ScheduleRequest):
        for i in range(args.requests):
            await schedule_request(
                Request(url, params={"page": i}, callback=parse, limit=limits if scenario == "adaptive" else ())
            )

    async def parse(response: Response, pipeline: Pipeline):
        for item in await response.json():
            await pipeline(item)

    @app.pipeline(dict)
    class CountItems:
        def __init__(self):
            self.count = 0

        async def put_item(self, item: dict) -> dict:
            self.count += 1
            return item

        async def close(self):
            if self.count != args.requests * args.items:
                raise ValueError(f"Unexpected item count: {self.count}")

    start = perf_counter()
    result = await run(app, install_signal_handlers=False)
    elapsed = perf_counter() - start
    if not result.ok or result.requests_succeeded != args.requests or result.requests_retried != int(limited):
        raise RuntimeError(f"Incomplete or unexpected run: {result}")

    return {
        "seconds": round(elapsed, 4),
        "requests_per_second": round(result.requests_succeeded / elapsed, 1),
        "items_per_second": round(result.items_processed / elapsed, 1),
        "retries": result.requests_retried,
        "peak_rss_mib": peak_rss_mib(),
    }


def run_client(url: str, scenario: str, args: argparse.Namespace):
    return asyncio.run(collect(url, scenario, args))


async def measure(scenario: str, args: argparse.Namespace):
    body = json.dumps([{"id": i, "name": f"Product {i}"} for i in range(args.items)]).encode()
    limited = scenario in {"retry", "adaptive"}
    resume_at = None
    during_pause = 0

    async def respond(request: web.Request) -> web.Response:
        nonlocal resume_at, during_pause
        if limited:
            now = perf_counter()
            if resume_at is None:
                resume_at = now + RETRY_AFTER
                return web.Response(status=429, headers={"Retry-After": str(RETRY_AFTER)})
            if now < resume_at:
                during_pause += 1
        if scenario == "latency":
            await asyncio.sleep(args.delay_ms / 1000)
        return web.Response(body=body, content_type="application/json")

    api = web.Application()
    api.router.add_get("/products", respond)
    async with TestServer(api) as server:
        url = str(server.make_url("/products"))
        # A fresh process gives each run its own memory high-water mark.
        with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
            stats = await asyncio.get_running_loop().run_in_executor(pool, run_client, url, scenario, args)

    return {
        "scenario": scenario,
        "requests": args.requests,
        "items_per_response": args.items,
        "concurrency": args.concurrency,
        "delay_ms": args.delay_ms if scenario == "latency" else 0,
        "requests_during_retry_after": during_pause if limited else None,
        **stats,
    }


def positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("Expected a positive integer")
    return number


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=(*SCENARIOS, "all"), default="all")
    parser.add_argument("--requests", type=positive, default=1000)
    parser.add_argument("--items", type=positive, default=10)
    parser.add_argument("--concurrency", type=positive, default=32)
    parser.add_argument("--delay-ms", type=positive, default=20)
    parser.add_argument("--repeat", type=positive, default=1)
    args = parser.parse_args()
    environment = {
        "python": platform.python_version(),
        "platform": sys.platform,
        "recadero": version("recadero"),
        "aiohttp": version("aiohttp"),
    }
    for scenario in SCENARIOS if args.scenario == "all" else (args.scenario,):
        for sample in range(1, args.repeat + 1):
            stats = await measure(scenario, args)
            print(json.dumps({**environment, "sample": sample, **stats}), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
