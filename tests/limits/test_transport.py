import asyncio
from collections import Counter
from contextlib import suppress
from itertools import pairwise
from time import perf_counter
from typing import Any

import aiohttp
import httpx
import httpx2
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from recadero import Call, Client, Limit, LimitError, Request, RetryAfterTooLong
from recadero.exceptions import HTTPException
from tests.helpers import wait_for
from tests.limits.helpers import BACKENDS, CFG, borrowed, cfg, check_spacing, clear, gate_of, pace
from tests.test_calls import parse_text

pytestmark = pytest.mark.timeout(15)


async def test_retry_spends_again(origin):
    get, events, *_ = origin
    async with Client(config=CFG) as c:
        await c.fetch(get, "retry", pace())
        await c.fetch(get, "third", pace())
    assert [p for p, t in events] == ["/retry", "/retry", "/third"]
    assert all(events[i + 1][1] - events[i][1] >= 0.078 for i in range(2))


async def test_redirect(origin):
    get, events, *_ = origin
    async with Client(config=CFG) as c:
        for x in ((), pace()):
            assert await c.fetch(get, "go", x) == "ok"
    assert [p for p, t in events] == ["/go", "/escaped"] * 2
    assert not hasattr(Limit, "server")


async def test_cap_held_until_response_and_cancelled_send_charged(origin):
    get, events, entered, release = origin
    cap = Limit.concurrent("slots", max_in_flight=1).by("x")
    a = pace()
    async with Client(config=CFG) as c:
        t = asyncio.create_task(c.fetch(get, "hold", (a, cap)))
        await entered.wait()
        t2 = asyncio.create_task(c.fetch(get, "peer", cap))
        await wait_for(lambda: bool(gate_of(c).waiters))
        assert len(events) == 1
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        release.set()
        await t2
        await c.fetch(get, "later", a)
    assert events[2][1] - events[0][1] >= 0.078


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("pool", [1, 8])
async def test_trace_pool_and_slow_body(net, backend, pool):
    # Occupy the only connection longer than the quota interval. Starting
    # either clock in the client queue would admit two together on release.
    x = Limit.every("paced", seconds=0.07).by(1)
    async with borrowed(backend, pool) as c:
        block = None
        if pool == 1:
            block = asyncio.create_task(c.fetch(net.ep, "block", (), 0.21))
            await wait_for(lambda: net.counts["block"])
        await asyncio.gather(*(c.fetch(net.ep, "paced", x, 0.001 if pool == 1 else 0.27) for _ in range(4)))
        if block is not None:
            await block
        else:
            assert net.peak["paced"] >= 3
        ts = net.times("paced")
        check_spacing(ts, 0.07)
        assert max(y - x for x, y in pairwise(ts)) < 0.17
        clear(gate_of(c))


@pytest.mark.parametrize("backend", BACKENDS)
async def test_pair_and_window(net, backend):
    x = Limit.every("pace", seconds=0.036).by(1)
    w = Limit.window("window", requests=3, seconds=0.19).by("1")
    async with Client(config=cfg(backend)) as c:
        await asyncio.gather(*(c.fetch(net.ep, "pair", (x, w), 0.14) for _ in range(12)))
        ts = net.times("pair")
        check_spacing(ts, 0.036)
        check_spacing(ts, 0.19, 3)
        assert ts[-1] - ts[0] < 1
        clear(gate_of(c))


@pytest.mark.parametrize("backend", BACKENDS)
async def test_redirect_and_actual_retry(net, backend, charge_times):
    x = Limit.every("redirects", seconds=0.075).by(1)
    net.replies["retry"] = [(503, None)]
    async with Client(config=cfg(backend)) as c:
        for limit in ((), x):
            assert await c.fetch(net.ep, "redirect", limit) == "ok"
        assert len(charge_times[x]) == 1
        await c.fetch(net.ep, "retry", x)
        assert net.counts == Counter(redirect=2, dest=2, retry=2)
        assert [path for path, _ in net.log] == ["redirect", "dest"] * 2 + ["retry"] * 2
        assert len(charge_times[x]) == 3
        check_spacing(charge_times[x], 0.075)
        clear(gate_of(c))


@pytest.mark.parametrize("backend", BACKENDS)
async def test_cancel_in_pool_charges_from_cancel(net, backend):
    x = Limit.every("waiting", seconds=0.1).by(1)
    async with borrowed(backend, 1) as c:
        net.wait["block"] = asyncio.Event()
        block = asyncio.create_task(c.fetch(net.ep, "block"))
        await wait_for(lambda: net.counts["block"])
        t = asyncio.create_task(c.fetch(net.ep, "never", x))
        await wait_for(lambda: x in gate_of(c).states)
        await asyncio.sleep(0.14)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        net.wait["block"].set()
        await block
        await c.fetch(net.ep, "marker")
        await c.fetch(net.ep, "next", x)
        assert not net.counts["never"]
        assert net.times("next")[0] - net.times("marker")[0] > 0.065
        clear(gate_of(c))


def single_connection(backend):
    if backend == "aiohttp":
        return aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=1))
    lib: Any = httpx if backend == "httpx" else httpx2
    return lib.AsyncClient(trust_env=False, limits=lib.Limits(max_connections=1))


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("cap", [0.1, 2])
async def test_pause_while_waiting_for_pool(net, backend, status, cap):
    key = Limit.concurrent("account", max_in_flight=2).by(1)
    net.wait["owner"] = asyncio.Event()
    net.replies["owner"] = [(status, 1)]
    async with single_connection(backend) as session, Client(http_client=session, config=cfg(backend, cap)) as client:
        owner = asyncio.create_task(client.fetch(net.ep, "owner", key, retryable=False))
        await wait_for(lambda: net.counts["owner"] == 1)
        peer = asyncio.create_task(client.fetch(net.ep, "peer", key, retryable=False))
        try:
            await wait_for(lambda: gate_of(client).states[key].active == 2)
            await asyncio.sleep(0.03)
            assert not net.counts["peer"]
        finally:
            released = perf_counter()
            net.wait["owner"].set()
        first, second = await asyncio.gather(owner, peer, return_exceptions=True)
        if cap < 1:
            assert isinstance(first, RetryAfterTooLong)
            assert not net.counts["peer"], net.log
            assert isinstance(second, RetryAfterTooLong)
            assert second.until == first.until
        else:
            assert isinstance(first, HTTPException)
            assert second == "ok"
            assert net.times("peer")[0] - released >= 0.997


@pytest.mark.parametrize("backend", BACKENDS)
async def test_session_raises_on_status(net, backend):
    key = Limit.concurrent("account", max_in_flight=1).by(1)
    net.replies["owner"] = [(429, 900)]

    async def raise_for_status(response):
        response.raise_for_status()

    if backend == "aiohttp":
        external = aiohttp.ClientSession(raise_for_status=True)
    else:
        lib: Any = httpx if backend == "httpx" else httpx2
        external = lib.AsyncClient(trust_env=False, event_hooks={"response": [raise_for_status]})
    async with external as session, Client(http_client=session) as client:
        (first,) = await asyncio.gather(client.fetch(net.ep, "owner", key, retryable=False), return_exceptions=True)
        (second,) = await asyncio.gather(client.fetch(net.ep, "peer", key, retryable=False), return_exceptions=True)
    assert not net.counts["peer"], (net.log, first, second)
    assert isinstance(second, RetryAfterTooLong)


async def test_external_trace_context(net):
    trace = aiohttp.TraceConfig()
    seen = []

    async def record(session, ctx, params):
        seen.append(ctx.trace_request_ctx)

    trace.on_request_start.append(record)
    async with aiohttp.ClientSession(trace_configs=[trace]) as session, Client(http_client=session) as client:
        await client.fetch(net.ep, "baseline")
        await client.fetch(net.ep, "limited", Limit.every("account", seconds=1).by(1))
    assert seen == [None, None]


async def test_streaming_post_spacing():
    started = asyncio.Event()
    release = asyncio.Event()
    arrivals = []

    async def body():
        started.set()
        with suppress(TimeoutError):
            await asyncio.wait_for(release.wait(), 0.4)
        yield b"slow"

    async def handler(request):
        arrivals.append((request.path, perf_counter()))
        release.set()
        await request.read()
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_post("/{name}", handler)
    key = Limit.every("account", seconds=0.15).by(1)
    async with TestServer(app, host="127.0.0.1") as server, Client(config=cfg("aiohttp")) as client:

        def endpoint(name):
            data = body() if name == "first" else b"fast"
            return Call(Request(str(server.make_url("/" + name)), method="POST", limit=key, data=data), parse_text)

        first = asyncio.create_task(client.fetch(endpoint, "first"))
        await started.wait()
        await asyncio.gather(first, client.fetch(endpoint, "second"))
    assert len(arrivals) == 2
    assert arrivals[1][1] - arrivals[0][1] >= 0.147, arrivals


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize(("seconds", "error_type"), [(60, RetryAfterTooLong), (1, HTTPException)])
async def test_pause_while_stream_waits_for_first_chunk(seconds, error_type, empty):
    ready, release = asyncio.Event(), asyncio.Event()
    uploads = []

    async def stream():
        ready.set()
        await release.wait()
        if not empty:
            yield b"data"

    async def handler(request):
        if request.path == "/pause":
            return web.Response(status=429, headers={"Retry-After": str(seconds)})
        uploads.append(await request.read())
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_route("*", "/{name}", handler)
    key = Limit.concurrent("account", max_in_flight=2).by(1)
    async with TestServer(app, host="127.0.0.1") as server, Client(config=cfg("aiohttp")) as client:

        def endpoint(path):
            params = {"method": "POST", "data": stream()} if path == "/upload" else {}
            return Call(Request(str(server.make_url(path)), limit=key, **params), parse_text)

        upload = asyncio.create_task(client.fetch(endpoint, "/upload"))
        await ready.wait()
        with pytest.raises(error_type):
            await client.fetch(endpoint, "/pause")
        release.set()
        with pytest.raises(RetryAfterTooLong if seconds == 60 else LimitError):
            await upload
    assert not uploads


@pytest.mark.parametrize("backend", BACKENDS)
async def test_unlimited_without_retry_preserves_status(net, backend):
    net.replies["unlimited"] = [(503, 900)]
    async with Client(config=cfg(backend)) as client:
        with pytest.raises(HTTPException) as exc:
            await client.fetch(net.ep, "unlimited", retryable=False)
    assert exc.value.status_code == 503


@pytest.mark.parametrize("backend", BACKENDS)
async def test_redirect_consumes_one_slot_in_window(net, backend):
    key = Limit.window("redirect", requests=2, seconds=0.5).by(1)
    async with Client(config=cfg(backend)) as client:
        await client.fetch(net.ep, "redirect", key)
        async with asyncio.timeout(0.2):
            await client.fetch(net.ep, "next", key)
        await client.fetch(net.ep, "final", key)
    assert [path for path, _ in net.log] == ["redirect", "dest", "next", "final"]
    assert net.times("final")[0] - net.times("redirect")[0] >= 0.497


async def test_continue_must_finish_sent_upload(net):
    net.replies["stop"] = [(429, 60)]
    key = Limit.concurrent("upload", max_in_flight=2).by(1)
    ready, resume = asyncio.Event(), asyncio.Event()

    async def stream():
        ready.set()
        await resume.wait()
        yield b"data"

    async with Client(config=cfg("aiohttp")) as c:
        job = asyncio.create_task(
            c.fetch(net.ep, "post", key, method="POST", data=stream(), headers={"Expect": "100-continue"})
        )
        await ready.wait()
        await wait_for(lambda: bool(net.log))
        assert net.log[0][0] == "post"
        with pytest.raises(RetryAfterTooLong):
            await c.fetch(net.ep, "stop", key)
        resume.set()
        assert await job == "ok"


@pytest.mark.parametrize("lib", [aiohttp, httpx, httpx2], ids=lambda lib: lib.__name__)
async def test_borrowed_hooks_cannot_delay_pause(net, lib):
    net.replies["stop"] = [(429, 60)]
    key = Limit.concurrent("x", max_in_flight=2).by(1)
    ready, resume = asyncio.Event(), asyncio.Event()

    async def after(r):
        if r.status_code == 429:
            ready.set()
            await resume.wait()

    traces = []

    async def hook(r):
        async def trace(event, info):
            traces.append(event)

        r.extensions["trace"] = trace

    async def mw(req, handler):
        res = await handler(req)
        if res.status == 429:
            ready.set()
            await resume.wait()
        return res

    session = (
        aiohttp.ClientSession(middlewares=[mw])
        if lib is aiohttp
        else lib.AsyncClient(trust_env=False, event_hooks={"request": [hook], "response": [after]})
    )
    async with session, Client(http_client=session, config=cfg(lib.__name__)) as c:
        job = asyncio.create_task(c.fetch(net.ep, "stop", key))
        await ready.wait()
        try:
            async with asyncio.timeout(0.5):
                with pytest.raises(RetryAfterTooLong):
                    await c.fetch(net.ep, "peer", key)
        finally:
            resume.set()
            await asyncio.gather(job, return_exceptions=True)
    assert net.counts == Counter(stop=1)
    if not isinstance(session, aiohttp.ClientSession):
        assert session.event_hooks["request"] == [hook]
        assert any(name.endswith(".send_request_headers.complete") for name in traces)


@pytest.mark.parametrize("lib", [aiohttp, httpx, httpx2], ids=lambda lib: lib.__name__)
async def test_borrowed_404_is_not_transport_failure(net, lib):
    net.replies["fail"] = [(404, None)]
    key = Limit.adaptive("x", initial_seconds=0.04).by(1)

    async def check(r):
        r.raise_for_status()

    session = (
        aiohttp.ClientSession(raise_for_status=True)
        if lib is aiohttp
        else lib.AsyncClient(trust_env=False, event_hooks={"response": [check]})
    )
    async with session, Client(http_client=session, config=cfg(lib.__name__)) as c:
        error = aiohttp.ClientResponseError if lib is aiohttp else lib.HTTPStatusError
        with pytest.raises(error):
            await c.fetch(net.ep, "fail", key, retryable=False)
        interval = gate_of(c).states[key].interval
        await c.fetch(net.ep, "ok", key)
        assert interval == pytest.approx(0.04)
