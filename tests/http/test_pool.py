import asyncio
import ssl

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from recadero import Call, Client, Fetch, Recadero, Request, run
from recadero.config import Config, HttpBackend, RequestRetryConfig, SchedulerConfig, SessionConfig
from tests.conftest import HTTP_BACKENDS
from tests.test_calls import parse_text


@pytest.mark.parametrize("backend", HTTP_BACKENDS)
@pytest.mark.parametrize("via_proxy", [False, True], ids=["client", "app-proxy"])
async def test_owned_pool_reaches_scheduler_concurrency(backend, via_proxy):
    workers = 256
    arrived = 0
    full = asyncio.Event()
    release = asyncio.Event()

    async def hold(request):
        # No response can free a connection until every request has reached the server.
        nonlocal arrived
        arrived += 1
        if arrived == workers:
            full.set()
        await release.wait()
        return web.Response(text="ok")

    server_app = web.Application()
    server_app.router.add_get("/", hold)
    async with TestServer(server_app) as server:
        url = str(server.make_url("/"))
        proxy: str | dict[str, str | None] | None = None
        if via_proxy:
            proxy = url if backend == "aiohttp" else {"http": url}
            url = "http://origin.invalid/"

        config = Config(
            scheduler=SchedulerConfig(concurrent_requests=workers),
            session=SessionConfig(
                http_backend=HttpBackend(backend),
                retry=RequestRetryConfig(enabled=False),
                proxy=proxy,
                ssl=ssl.create_default_context() if via_proxy else True,
            ),
        )

        def get():
            return Call(Request(url), parse_text)

        async def exercise(fetch: Fetch):
            tasks = [asyncio.create_task(fetch(get)) for _ in range(workers)]
            try:
                await asyncio.wait_for(full.wait(), timeout=10)
            except TimeoutError:
                pytest.fail(f"Only {arrived} of {workers} requests reached the server")
            finally:
                release.set()
                await asyncio.gather(*tasks)

        if via_proxy:
            app = Recadero(exercise)
            app.config = config  # the run must pick up settings changed after construction
            assert (await run(app)).ok
        else:
            async with Client(config=config) as client:
                await exercise(client.fetch)
        assert arrived == workers
