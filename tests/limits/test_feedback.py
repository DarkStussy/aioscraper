import asyncio
import itertools
from time import perf_counter
from typing import Any, cast

import pytest

from recadero import Client, Limit, LimitError, Recadero, RetryAfterTooLong
from recadero.exceptions import HTTPException
from tests.helpers import wait_for
from tests.limits.helpers import BACKENDS, CFG, cfg, check_spacing, clear, endpoint, gate_of, memory, pace
from tests.test_calls import MemorySession

pytestmark = pytest.mark.timeout(15)


async def test_429_before_body_pauses_both_even_without_retry(origin):
    get, events, entered, release = origin
    a = Limit.window("method", requests=10, seconds=0.1).by("a")
    b = Limit.concurrent("account", max_in_flight=5).by("b")
    async with Client(config=CFG) as c:
        t = asyncio.create_task(c.fetch(get, "429", (a, b), retryable=False))
        await entered.wait()
        await wait_for(lambda: gate_of(c).states[a].pause > perf_counter())
        peers = [asyncio.create_task(c.fetch(get, "peer", x)) for x in (a, b)]
        await c.fetch(get, "other", a.spec.by("independent"))
        await asyncio.sleep(0.05)
        assert [p for p, t0 in events] == ["/429", "/other"]
        release.set()
        with pytest.raises(HTTPException):
            await t
        await asyncio.gather(*peers)
    assert len(events) == 4
    assert events[2][1] - events[0][1] >= 1


async def test_adaptive_is_local():
    s = MemorySession(statuses={"bad": [500]})
    x = Limit.adaptive("unknown", initial_seconds=0.02).by("a")
    async with memory(s) as c:
        with pytest.raises(HTTPException):
            await c.fetch(endpoint, "bad", x, retryable=False)
        assert gate_of(c).states[x].interval == 0.04
        await c.fetch(endpoint, "known", pace())
        await c.fetch(endpoint, "ok", x)
    assert s.paths == ["bad", "known", "ok"]


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("status", [429, 503])
async def test_scope(net, backend, status):
    host = Limit.every("host", seconds=0.01).by("shared")
    account = Limit.every("account", seconds=0.01)
    method = Limit.every("method", seconds=0.01).by(1)
    net.replies["limited"] = [(status, 0.35)]
    async with Client(config=cfg(backend), rule=lambda r: host) as c:
        with pytest.raises(HTTPException):
            await c.fetch(net.ep, "limited", (account.by(1), method), retryable=False)
        await asyncio.gather(
            c.fetch(net.ep, "own", account.by("1")),
            c.fetch(net.ep, "same", method),
            c.fetch(net.ep, "other", account.by(2)),
        )
        t = net.times("limited")[0]
        assert net.times("other")[0] - t < 0.2
        assert min(net.times("own", "same")) - t >= 0.35
        clear(gate_of(c))


@pytest.mark.parametrize("backend", BACKENDS)
async def test_long_retry_after_and_peers(net, backend):
    x = Limit.concurrent("slots", max_in_flight=1).by(1)
    net.replies["busy"] = [(429, 0.6)]
    net.wait["busy"] = asyncio.Event()
    async with Client(config=cfg(backend, 0.1), should_retry=lambda *_: True) as c:
        t = asyncio.create_task(c.fetch(net.ep, "busy", x))
        await wait_for(lambda: net.counts["busy"])
        peers = [asyncio.create_task(c.fetch(net.ep, "queued", x)) for _ in range(4)]
        await wait_for(lambda: len(gate_of(c).waiters) == 4)
        released = perf_counter()
        net.wait["busy"].set()
        async with asyncio.timeout(0.3):
            excs = await asyncio.gather(t, *peers, return_exceptions=True)
            assert all(isinstance(exc, RetryAfterTooLong) for exc in excs)
            assert isinstance(excs[0], RetryAfterTooLong)
            assert excs[0].retry_after == 0.6
            assert "0.6" in str(excs[0])
            assert len({exc.until for exc in excs if isinstance(exc, RetryAfterTooLong)}) == 1
            with pytest.raises(RetryAfterTooLong):
                await c.fetch(net.ep, "another", x)
            await c.fetch(net.ep, "free", x.spec.by(2))
        assert excs[0].until >= released + 0.6
        await asyncio.sleep(0.22)
        with pytest.raises(RetryAfterTooLong) as midway:
            await c.fetch(net.ep, "midway", x)
        assert midway.value.until == excs[0].until
        # A Windows loop timer can fire before the precise quota deadline.
        until = midway.value.until
        await wait_for(lambda: perf_counter() >= until)
        await c.fetch(net.ep, "resumed", x)
        assert [p for p, t in net.log] == ["busy", "free", "resumed"]
        assert net.times("resumed")[0] >= until
        clear(gate_of(c))


@pytest.mark.parametrize("backend", BACKENDS)
async def test_excessive_retry_after_without_bindings_is_local(net, backend):
    net.replies["busy"] = [(503, 60)]
    async with Client(config=cfg(backend, cap=1), should_retry=lambda *_: True) as client:
        with pytest.raises(RetryAfterTooLong) as refusal:
            await client.fetch(net.ep, "busy")
        assert refusal.value.retry_after == 60
        assert refusal.value.until >= net.times("busy")[0] + 60
        assert await client.fetch(net.ep, "next") == "ok"
        assert not gate_of(client).states
    assert [path for path, _ in net.log] == ["busy", "next"]


async def test_adaptive_bounds_and_ratio(net):
    s = Limit.adaptive(
        "learn",
        initial_seconds=0.08,
        min_seconds=0.02,
        max_seconds=0.1,
        success_threshold=1,
        increase_factor=3,
        decrease_factor=2,
    )
    a = s.by(1)
    for opts in ({"min_seconds": 0.2}, {"max_seconds": 0.01}, {"success_threshold": 0}, {"decrease_factor": 1}):
        with pytest.raises(LimitError):
            Limit.adaptive("learn", initial_seconds=0.08, **cast(Any, opts))
    net.replies["learn"] = [(500, None), (500, None)]
    async with Client() as c:
        for expected in (0.10, 0.10):
            with pytest.raises(HTTPException):
                await c.fetch(net.ep, "learn", a, retryable=False)
            assert gate_of(c).states[a].interval == pytest.approx(expected)
        for expected in (0.05, 0.025, 0.02, 0.02, 0.02):
            await c.fetch(net.ep, "learn", a)
            assert gate_of(c).states[a].interval == pytest.approx(expected)
        ts = net.times("learn")
        check_spacing(ts[:3], 0.1)
        assert 0.017 < ts[-1] - ts[-2] < 0.045
        clear(gate_of(c))


async def test_pause_between_reservation_and_send(net):
    shared = Limit.concurrent("all", max_in_flight=2).by(1)
    peer = Limit.every("one", seconds=5).by(1)
    started = asyncio.Event()
    release = asyncio.Event()
    net.replies["push"] = [(429, 0.21)]
    c = Client()

    @c.middleware
    def mw():
        async def inner(call_next, request):
            if request.url.endswith("held"):
                started.set()
                await release.wait()
            return await call_next(request)

        return inner

    async with c:
        t = asyncio.create_task(c.fetch(net.ep, "held", (peer, shared)))
        await started.wait()
        with pytest.raises(HTTPException):
            await c.fetch(net.ep, "push", shared, retryable=False)
        release.set()
        await wait_for(lambda: bool(gate_of(c).waiters))
        assert peer not in gate_of(c).states
        await asyncio.wait_for(t, 1)
        assert net.counts["held"] == 1
        assert net.times("held")[0] - net.times("push")[0] >= 0.21
        clear(gate_of(c))


async def test_ignore_vendor_headers(net):
    quota = Limit.concurrent("vendor", max_in_flight=1).by(1)
    async with Client() as client:
        async with asyncio.timeout(0.5):
            for _ in range(2):
                assert await client.fetch(net.ep, "vendor", quota) == "ok"
    assert net.counts["vendor"] == 2


async def test_known_rejection_does_not_wait_for_network_slot(net):
    key = Limit.every("items", seconds=0.005).by(1)
    net.replies["paused"] = [(429, 60)]
    net.wait["busy"] = asyncio.Event()
    async with Client(config=cfg("aiohttp", workers=1)) as client:
        with pytest.raises(RetryAfterTooLong):
            await client.fetch(net.ep, "paused", key)
        busy = asyncio.create_task(client.fetch(net.ep, "busy"))
        try:
            await wait_for(lambda: net.counts["busy"] == 1)
            async with asyncio.timeout(0.5):
                with pytest.raises(RetryAfterTooLong):
                    await client.fetch(net.ep, "rejected", key)
        finally:
            net.wait["busy"].set()
            await busy
        assert not net.counts["rejected"]


async def test_scheduled_rejection_without_network_slot(net):
    key = Limit.concurrent("slot", max_in_flight=1).by(1)
    net.replies["paused"] = [(429, 60)]
    net.wait["busy"] = asyncio.Event()
    rejected = asyncio.Event()
    errors = []

    async def on_error(exc):
        errors.append(exc)
        rejected.set()

    async def on(result):
        pass

    async def produce(schedule):
        submit = schedule.options(on=on, on_error=on_error)
        await submit(net.ep, "paused", key)
        await rejected.wait()
        rejected.clear()
        await submit(net.ep, "busy")
        await wait_for(lambda: net.counts["busy"] == 1)
        try:
            await submit(net.ep, "rejected", key)
            await asyncio.wait_for(rejected.wait(), 0.4)
        finally:
            net.wait["busy"].set()

    async with Recadero(produce, config=cfg("aiohttp", workers=1)) as app:
        result = await app.wait()
    assert result.ok, app.errors
    assert len(errors) == 2
    assert all(isinstance(exc, RetryAfterTooLong) for exc in errors)
    assert not net.counts["rejected"]


async def test_adaptive_multiplier_and_interrupted_streak(net):
    rule = Limit.adaptive("learn", initial_seconds=0.02, increase_factor=3, success_threshold=2)
    a, b = rule.by(1), rule.by(2)
    net.replies["error"] = [(500, None), (400, None)]
    async with Client(config=cfg("aiohttp")) as client:
        await client.fetch(net.ep, "other", b)
        for status in (500, 400):
            with pytest.raises(HTTPException) as exc:
                await client.fetch(net.ep, "error", a, retryable=False)
            assert exc.value.status_code == status
            await client.fetch(net.ep, "success", a)
            assert gate_of(client).states[a].interval == pytest.approx(0.06)
            assert gate_of(client).states[b].interval == pytest.approx(0.02)
        await client.fetch(net.ep, "success", a)
        assert gate_of(client).states[a].interval == pytest.approx(0.03)
    times = net.times("error", "success")
    assert min(y - x for x, y in itertools.pairwise(times)) >= 0.057


@pytest.mark.parametrize("handlers", [0, 2])
async def test_scheduled_refusals_cross_full_fifo_once(net, handlers):
    from recadero.config import SchedulerConfig
    from recadero.core.session.aiohttp import AiohttpSession
    from tests.manager import make_manager

    manager = make_manager(
        sessionmaker=AiohttpSession,
        scheduler_config=SchedulerConfig(concurrent_requests=1, concurrent_handlers=handlers),
    )
    net.wait["busy"] = asyncio.Event()
    net.replies["busy"] = [(503, 900)]
    key = Limit.concurrent("slot", max_in_flight=4).by(1)
    errors = []

    async def failed(exc):
        errors.append(exc)

    manager.start_listening()
    try:
        for path in ("busy", "pending", "routing", "queued"):
            request = net.ep(path, key).request
            request.errback = failed
            await manager.sender(request)
        await wait_for(lambda: net.counts["busy"] and manager._routing is not None)
        net.wait["busy"].set()
        await asyncio.wait_for(manager.wait(), 1)
        assert [path for path, _ in net.log] == ["busy"]
        assert len(errors) == 4
        assert all(isinstance(exc, RetryAfterTooLong) for exc in errors)
        assert len({exc.until for exc in errors}) == 1
        assert manager._queue._available == (handlers + 1 if handlers else None)
        clear(manager._gate)
    finally:
        await manager.close()
