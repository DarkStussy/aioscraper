import asyncio
from collections import Counter, defaultdict
from time import perf_counter
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from recadero import Bound, Call, Request
from recadero.core.limits import Lease
from tests.test_calls import parse_text


@pytest.fixture
def charge_times(monkeypatch):
    # A slow server handler can compress observed arrival intervals. Record the
    # first send of each lease, ignoring duplicate hooks for the same redirect.
    times: dict[Bound, list[float]] = defaultdict(list)
    sent = Lease.sent

    def capture(lease: Lease):
        first = not lease.sent_at
        sent(lease)
        if first and lease.sent_at:
            for key in lease.contract.keys:
                times[key].append(lease.sent_at)

    monkeypatch.setattr(Lease, "sent", capture)
    return times


@pytest.fixture
async def origin():
    events = []
    release = asyncio.Event()
    entered = asyncio.Event()

    async def handler(req):
        path = req.path
        events.append((path, perf_counter()))
        if path == "/429":
            resp = web.StreamResponse(status=429, headers={"Retry-After": "1"})
            await resp.prepare(req)
            entered.set()
            await release.wait()
            await resp.write_eof()
            return resp
        if path == "/retry" and len([p for p, t in events if p == path]) == 1:
            return web.Response(status=500)
        if path == "/hold":
            entered.set()
            await release.wait()
        if path == "/go":
            raise web.HTTPFound("/escaped")
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/{path:.*}", handler)
    async with TestServer(app, host="127.0.0.1") as server:

        def get(path, x, **kw):
            return Call(Request(str(server.make_url("/" + path)), limit=x, **kw), parse_text)

        try:
            yield get, events, entered, release
        finally:
            release.set()


@pytest.fixture
async def net():
    log = []
    replies = {}
    counts = Counter()
    busy = Counter()
    peak = Counter()
    wait = {}

    async def handler(r):
        k = r.path[1:]
        log.append((k, perf_counter()))
        counts[k] += 1
        busy[k] += 1
        peak[k] = max(peak[k], busy[k])
        try:
            if r.method == "POST":
                await r.read()
            if k in wait:
                await wait[k].wait()
            if "delay" in r.query:
                await asyncio.sleep(float(r.query["delay"]))
            if k == "redirect":
                raise web.HTTPFound("/dest")
            if replies.get(k):
                status, delay = replies[k].pop(0)
                return web.Response(status=status, headers={"Retry-After": str(delay)} if delay is not None else {})
            if k == "vendor":
                return web.Response(
                    text="ok", headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "9999999999"}
                )
            return web.Response(text="ok")
        finally:
            busy[k] -= 1

    app = web.Application()
    app.router.add_get("/{x:.*}", handler)
    app.router.add_post("/{x:.*}", handler)
    async with TestServer(app, host="127.0.0.1") as server:

        def ep(path, limits=(), delay=0, **opts):
            return Call(
                Request(
                    str(server.make_url("/" + path)), limit=limits, params={"delay": delay} if delay else None, **opts
                ),
                parse_text,
            )

        def times(*keys):
            return [t for k, t in log if k in keys]

        try:
            yield SimpleNamespace(
                server=server,
                ep=ep,
                counts=counts,
                times=times,
                log=log,
                wait=wait,
                peak=peak,
                replies=replies,
                busy=busy,
            )
        finally:
            for ev in wait.values():
                ev.set()
