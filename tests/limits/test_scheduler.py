import asyncio
import random
import time
from collections import Counter, defaultdict, deque
from time import perf_counter
from types import SimpleNamespace

import pytest

from recadero import Call, Client, Limit, LimitCapacity, Request, RetryAfterTooLong
from recadero.config import Config, SchedulerConfig
from recadero.core.limits import Gate, resolve
from recadero.types.session import Attempt
from tests.helpers import wait_for
from tests.limits.helpers import BACKENDS, cfg, check_spacing, clear, endpoint, gate_of, memory, pace
from tests.mocks import make_response
from tests.test_calls import API, MemorySession, parse_text

pytestmark = pytest.mark.timeout(15)


async def test_cancel_no_partial_spend_even_with_one_worker():
    s = MemorySession()
    cfg = Config(scheduler=SchedulerConfig(concurrent_requests=1, ready_queue_max_size=2))
    async with memory(s, config=cfg) as c:
        a, b = pace(period=60), pace(period=60, name="account")
        await c.fetch(endpoint, "a", a)
        t = asyncio.create_task(c.fetch(endpoint, "both", (b, a)))
        gate = gate_of(c)
        await wait_for(lambda: bool(gate.waiters))
        assert b not in gate.states
        await asyncio.wait_for(c.fetch(endpoint, "b", b), 0.5)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        assert not gate.waiters
        await c.fetch(endpoint, "ok", pace(key="other", period=60))
    assert s.paths == ["a", "b", "ok"]


async def test_crossed_order_duplicate_and_rule():
    s = MemorySession()
    a, b = pace(period=0.03), pace(period=0.04, name="B")
    async with memory(s, rule=lambda r: b) as c:
        start = perf_counter()
        await asyncio.gather(
            c.fetch(endpoint, "1", (a, b, a)), c.fetch(endpoint, "2", (b, a)), c.fetch(endpoint, "3", a)
        )
        assert perf_counter() - start >= 0.078
    assert len(s.sent) == 3


async def test_exact_build_count(net):
    counts = Counter()
    client = Client()
    x = Limit.every("items", seconds=0.01).by("a")

    def endpoint(i):
        counts["build"] += 1
        return net.ep("same", x)

    @client.middleware
    def factory():
        async def middleware(call_next, request):
            counts["middleware"] += 1
            return await call_next(request)

        return middleware

    async with client:
        await asyncio.gather(*(client.fetch(endpoint, i) for i in range(200)))
    assert (net.counts["same"], counts["build"], counts["middleware"]) == (200, 400, 200)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("width", [2, 3])
async def test_shifted_flood(net, backend, width, charge_times):
    # Keep every single-key queue full. Singles and joint requests have equal priority.
    period = 0.1
    keys = [Limit.every(str(i), seconds=period).by("a") for i in range(width)]
    async with Client(config=cfg(backend)) as c:

        async def singles(i):
            while True:
                await c.fetch(net.ep, str(i), keys[i], 0.001)

        floods = []
        try:
            for i in range(width):
                floods.extend(asyncio.create_task(singles(i)) for _ in range(2))
                await wait_for(lambda i=i: net.counts[str(i)])
                await asyncio.sleep(period / width - 0.005)
            await asyncio.sleep(0.2)
            await c.fetch(net.ep, "marker")
            # At most 2*width earlier singles plus three contenders.
            # 150ms grace + (2*width+3) rounds of 2T + 50ms local overhead.
            bound = 0.15 + (2 * width + 3) * (2 * period + 0.05)
            async with asyncio.timeout(bound):
                await asyncio.gather(*(c.fetch(net.ep, "joint", tuple(keys[:: (-1) ** i])) for i in range(3)))
            assert len(net.times("joint")) == 3
            assert net.times("joint")[-1] - net.times("marker")[0] < bound
            for i in range(width):
                assert len(charge_times[keys[i]]) >= net.counts[str(i)] + net.counts["joint"]
                check_spacing(charge_times[keys[i]], period)
                assert net.counts[str(i)] >= 3
        finally:
            for t in floods:
                t.cancel()
            outcomes = await asyncio.gather(*floods, return_exceptions=True)
            assert all(isinstance(exc, asyncio.CancelledError) for exc in outcomes)
        await wait_for(lambda: not gate_of(c).waiters)
        clear(gate_of(c))


async def test_short_work_fits_before_long_deadline(net):
    a = Limit.every("fast", seconds=0.035).by(1)
    b = Limit.every("slow", seconds=60).by(1)
    async with Client() as c:
        await c.fetch(net.ep, "slow", b)
        joint = asyncio.create_task(c.fetch(net.ep, "joint", (a, b)))
        await asyncio.sleep(0.2)
        async with asyncio.timeout(0.5):
            await asyncio.gather(*(c.fetch(net.ep, "fast", a) for _ in range(5)))
        joint.cancel()
        await asyncio.gather(joint, return_exceptions=True)
        assert not net.counts["joint"]
        clear(gate_of(c))


@pytest.mark.parametrize("backend", BACKENDS)
async def test_cancel_three_stages(net, backend):
    a = Limit.every("paced", seconds=0.25).by(1)
    b = Limit.concurrent("work", max_in_flight=1).by(1)
    c = Client(config=cfg(backend))
    entered = asyncio.Event()

    @c.middleware
    def mw():
        async def inner(call_next, request):
            if request.url.endswith("reserved"):
                entered.set()
                await asyncio.Event().wait()
            return await call_next(request)

        return inner

    async with c:
        g = gate_of(c)
        reserved = asyncio.create_task(c.fetch(net.ep, "reserved", (a, b)))
        await entered.wait()
        assert g.states[a].busy == g.states[b].busy == 1
        queued = asyncio.create_task(c.fetch(net.ep, "queued", (a, b)))
        await wait_for(lambda: bool(g.waiters))
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert not g.waiters
        assert g.states[a].busy == 1
        reserved.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reserved
        net.wait["sent"] = asyncio.Event()
        async with asyncio.timeout(0.15):
            sent = asyncio.create_task(c.fetch(net.ep, "sent", (a, b)))
            await wait_for(lambda: net.counts["sent"])
        sent.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sent
        net.wait["sent"].set()
        await c.fetch(net.ep, "next", (a, b))
        assert [k for k, t in net.log] == ["sent", "next"]
        check_spacing(net.times("sent", "next"), 0.25)
        clear(g)


@pytest.mark.parametrize("backend", ["aiohttp", "httpx"])
async def test_random_mix(net, backend, monkeypatch):
    from recadero.core.limits import Lease
    from recadero.core.request_manager import _TransportGuard

    # Pair each arrival with the transport's write boundary, independently
    # of the limiter's own timestamps. Retries of one URL are sequential.
    writes = []
    before_write = _TransportGuard.before_write

    def writing(guard, **kwargs):
        before_write(guard, **kwargs)
        name = guard.attempt.request.url.rsplit("/", 1)[-1]
        writes.append((name, perf_counter()))

    monkeypatch.setattr(_TransportGuard, "before_write", writing)
    charges = []
    sent = Lease.sent
    fallback = Lease.outcome
    missed_trace = []
    pauses = {}
    feedback = _TransportGuard.feedback

    def headers(guard, status, response_headers):
        if status == 429:
            name = guard.attempt.request.url.rsplit("/", 1)[-1]
            pauses[name] = perf_counter()
        feedback(guard, status, response_headers)

    monkeypatch.setattr(_TransportGuard, "feedback", headers)

    def observe(lease, status, delay):
        if status is not None and not lease.sent_at:
            missed_trace.append(status)
        return fallback(lease, status, delay)

    monkeypatch.setattr(Lease, "outcome", observe)

    def capture(lease):
        first = not lease.sent_at
        sent(lease)
        if first:
            charges.append((lease.sent_at, lease.contract.keys))

    monkeypatch.setattr(Lease, "sent", capture)
    rng = random.Random(137)  # noqa: S311 - fixed seed for the regression
    quotas = [Limit.every(f"rule{i}", seconds=0.025 + i * 0.006) for i in range(3)]
    payloads = {
        str(i): tuple(q.by(rng.randrange(7)) for q in rng.sample(quotas, rng.randint(1, 3))) for i in range(150)
    }
    failures = {}
    for k in payloads:
        if rng.random() < 0.35:
            status = rng.choice([429, 503])
            net.replies[k] = [(status, 0.065 if status == 429 else None)]
            failures[k] = status
    async with Client(config=cfg(backend, workers=12)) as c:
        calls = [asyncio.create_task(c.fetch(net.ep, k, x, 0.002)) for k, x in payloads.items()]
        for t in rng.sample(calls, 38):
            asyncio.get_running_loop().call_later(rng.random() * 0.25, t.cancel)
        async with asyncio.timeout(8):
            results = await asyncio.gather(*calls, return_exceptions=True)
        assert all(t.done() for t in calls)
        assert all(r == "ok" or isinstance(r, asyncio.CancelledError) for r in results)
        assert any(isinstance(r, asyncio.CancelledError) for r in results)
        assert {failures[k] for k in failures if net.counts[k] == 2} == {429, 503}
        exact = {}
        assert not missed_trace
        assert len(charges) >= len(net.log)
        for t, keys in charges:
            for b in keys:
                assert t >= exact.get(b, 0)
                exact[b] = t + b.spec.seconds
        # A late server callback can compress two observed arrivals. Check
        # each arrival against the previous write plus the full interval.
        by_path = defaultdict(deque)
        for name, write in writes:
            by_path[name].append(write)
        arrivals = []
        deadlines = {}
        for k, arrival in net.log:
            start = by_path[k].popleft()
            assert arrival >= start
            arrivals.append((k, start, arrival))
            for b in payloads[k]:
                assert arrival >= deadlines.get(b, 0), (k, start, arrival, deadlines.get(b))
                deadlines[b] = start + b.spec.seconds
        for k, status in failures.items():
            if status != 429 or not net.counts[k]:
                continue
            # The server logs arrivals before its response delay. Cancellation
            # in that gap spends the interval but delivers no pause to the client.
            if k not in pauses:
                assert isinstance(results[int(k)], asyncio.CancelledError)
                continue
            start = pauses[k]
            for b in payloads[k]:
                # HTTPX may report completion after the server already saw
                # an in-flight write. Only new writes are barred by a pause.
                for other, write in writes:
                    if write > start and b in payloads[other]:
                        assert write >= start + 0.065, (k, other, write - start)
                assert all(
                    arrival >= start + 0.065
                    for other, write, arrival in arrivals
                    if write > start and b in payloads[other]
                )
        clear(gate_of(c))


@pytest.mark.parametrize("backend", ["aiohttp", "httpx"])
async def test_server_34_cancel_concurrent_priority(net, backend, charge_times):
    p = Limit.every("pace", seconds=0.02).by(1)
    cap = Limit.concurrent("concurrent", max_in_flight=3).by(1)
    async with Client(config=cfg(backend)) as c:
        g = gate_of(c)
        await asyncio.gather(*(c.fetch(net.ep, str(i), p, priority=i) for i in reversed(range(6))))
        assert [k for k, t in net.log] == list("012345")
        ts = [asyncio.create_task(c.fetch(net.ep, "batch", p)) for _ in range(60)]
        await wait_for(lambda: len(g.waiters) >= 50)
        for task in ts[10:44]:
            task.cancel()
        results = await asyncio.gather(*ts, return_exceptions=True)
        assert sum(isinstance(x, asyncio.CancelledError) for x in results) == 34
        assert net.counts["batch"] == 26
        check_spacing(charge_times[p], 0.02)
        clear(g)
        # A reused connection can finish before the other TCP connections open.
        # Hold both groups until the free requests arrive alongside a full quota.
        release = net.wait["cap"] = net.wait["free"] = asyncio.Event()
        requests = asyncio.gather(
            *(c.fetch(net.ep, "cap", cap) for _ in range(12)),
            *(c.fetch(net.ep, "free") for _ in range(5)),
        )
        try:
            await wait_for(lambda: net.busy["cap"] >= 3 and net.busy["free"] == 5)
            assert net.counts["cap"] == 3
        finally:
            release.set()
            await requests
        assert net.counts["cap"] == 12
        assert (net.peak["cap"], net.peak["free"]) == (3, 5)
        clear(g)


@pytest.mark.parametrize("impossible", [False, True])
async def test_spare_window_capacity(net, impossible):
    a = Limit.window("A", requests=300, seconds=60).by(1)
    b = Limit.every("B", seconds=60).by(1)
    d = Limit.every("D", seconds=1).by(1)
    async with Client(max_live_keys=2) as client:
        await client.fetch(net.ep, "init", (a, b))
        joint = asyncio.create_task(client.fetch(net.ep, "joint", (a, b, d) if impossible else (a, b)))
        try:
            await asyncio.sleep(0.2)
            if impossible:
                assert joint.done(), "A+B+D cannot fit under max_live_keys=2"
                with pytest.raises(LimitCapacity):
                    await joint
            else:
                assert not joint.done()
            async with asyncio.timeout(0.5):
                assert await client.fetch(net.ep, "single", a) == "ok"
            assert net.counts["single"] == 1
            assert not net.counts["joint"]
        finally:
            joint.cancel()
            await asyncio.gather(joint, return_exceptions=True)


async def test_cached_parser_does_not_hold_lease(net):
    key = Limit.every("account", seconds=0.01).by(1)
    entered, finish = asyncio.Event(), asyncio.Event()
    client = Client()

    async def parse(response):
        entered.set()
        await finish.wait()
        return "cached"

    def cached():
        return Call(Request(str(net.server.make_url("/cache")), limit=key), parse)

    @client.middleware
    def factory():
        async def handler(call_next, request):
            if request.url.endswith("/cache"):
                return make_response(b"ok", url=request.url, method=request.method, status=200, headers={})
            return await call_next(request)

        return handler

    async with client:
        first = asyncio.create_task(client.fetch(cached))
        try:
            await entered.wait()
            async with asyncio.timeout(0.5):
                assert await client.fetch(net.ep, "other", key) == "ok"
        finally:
            finish.set()
            await first


@pytest.mark.parametrize("period", [0.05, 1.0])
async def test_urgent_request_passes_aged_backlog(net, period):
    key = Limit.every("reports", seconds=period).by(1)
    async with Client(config=cfg("aiohttp")) as client:
        gate = gate_of(client)
        backlog = [asyncio.create_task(client.fetch(net.ep, "regular", key)) for _ in range(40)]
        try:
            await wait_for(lambda: net.counts["regular"] > 0 and len(gate.waiters) >= 30)
            await wait_for(lambda: perf_counter() >= net.log[0][1] + 0.5)
            before = len(net.log)
            async with asyncio.timeout(period + 0.5):
                await client.fetch(net.ep, "urgent", key, priority=-10)
            order = [path for path, _ in net.log]
            # One request may already have left the limiter at the boundary.
            assert before <= order.index("urgent") <= before + 1, order
            assert gate.waiters
        finally:
            for task in backlog:
                task.cancel()
            await asyncio.gather(*backlog, return_exceptions=True)


async def test_priority_between_ready_and_parked():
    key = Limit.concurrent("account", max_in_flight=1).by(1)
    session = MemorySession()
    client = Client(sessionmaker_factory=lambda _: lambda: session)

    def endpoint(name, priority=0):
        return Call(Request(API + "/" + name, limit=key, priority=priority), parse_text)

    started, release = asyncio.Event(), asyncio.Event()

    @client.middleware
    def factory():
        async def handler(call_next, request):
            if request.url.endswith("/owner"):
                started.set()
                await release.wait()
            return await call_next(request)

        return handler

    async with client:
        owner = asyncio.create_task(client.fetch(endpoint, "owner"))
        await started.wait()
        low = asyncio.create_task(client.fetch(endpoint, "low", priority=100))
        try:
            await wait_for(lambda: len(gate_of(client).waiters) == 1)
            high = asyncio.create_task(client.fetch(endpoint, "high", priority=-100))
        finally:
            release.set()
        await asyncio.gather(owner, low, high)
    assert session.paths == ["owner", "high", "low"]


async def test_one_slot_many_overlapping_sets():
    count = 5000
    queue = SimpleNamespace(allows_scheduled=True, wake=asyncio.Event().set)
    gate = Gate(queue, 100000, 1000)
    shared = Limit.concurrent("shared", max_in_flight=1).by(1)
    other = Limit.every("method", seconds=1)

    def attempt(*keys):
        request = Request(API, limit=keys)
        return Attempt(0, request, contract=resolve(None, request))

    try:
        owner = attempt(shared)
        assert not gate.park(owner)
        for i in range(count):
            assert gate.park(attempt(shared, other.by(i)))
        assert gate.pop() is None
        before = gate.checks
        assert owner.lease is not None
        owner.lease.release()
        admitted = gate.pop()
        assert admitted is not None
        assert gate.pop() is None
        assert len(gate.waiters) == count - 1
        assert gate.checks - before < count, "one slot caused a full scan"
    finally:
        gate.close()


async def test_window_released_when_indefinite_reservation_becomes_timed(net):
    quick = Limit.every("quick", seconds=0.02).by(1)
    slow = Limit.every("slow", seconds=60).by(1)
    client = Client()
    reserved, release = asyncio.Event(), asyncio.Event()

    @client.middleware
    def factory():
        async def handler(call_next, request):
            if request.url.endswith("/owner"):
                reserved.set()
                await release.wait()
            return await call_next(request)

        return handler

    async with client:
        owner = asyncio.create_task(client.fetch(net.ep, "owner", slow))
        await reserved.wait()
        joint = asyncio.create_task(client.fetch(net.ep, "joint", (quick, slow)))
        await asyncio.sleep(0.2)
        fast = asyncio.create_task(client.fetch(net.ep, "quick", quick))
        try:
            await wait_for(lambda: len(gate_of(client).waiters) == 2)
            release.set()
            await owner
            assert await asyncio.wait_for(fast, 0.4) == "ok"
            assert not joint.done()
        finally:
            release.set()
            joint.cancel()
            await asyncio.gather(owner, joint, fast, return_exceptions=True)


async def test_shared_chain_spare_window():
    s = MemorySession()
    a = Limit.window("A", requests=300, seconds=0.02).by(1)
    b, d = [Limit.every(n, seconds=60).by(1) for n in ("B", "D")]
    async with memory(s) as c:
        await c.fetch(endpoint, "D", d)
        jobs = [asyncio.create_task(c.fetch(endpoint, "BD", (b, d)))]
        await wait_for(lambda: len(gate_of(c).waiters) == 1)
        await asyncio.sleep(0.2)
        jobs.append(asyncio.create_task(c.fetch(endpoint, "AB", (a, b))))
        await wait_for(lambda: len(gate_of(c).waiters) == 2)
        try:
            await asyncio.wait_for(c.fetch(endpoint, "quick", a), 0.3)
        finally:
            for t in jobs:
                t.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)


async def test_nonhead_gets_deadline_update():
    s = MemorySession()
    c = memory(s)
    a, b, d = [Limit.every(n, seconds=t).by(1) for n, t in [("A", 0.02), ("B", 60), ("D", 60)]]
    entered, go = asyncio.Event(), asyncio.Event()

    @c.middleware
    def mw():
        async def handler(call_next, request):
            if request.url.endswith("/B"):
                entered.set()
                await go.wait()
            return await call_next(request)

        return handler

    async with c:
        jobs = []

        def launch(path, *keys):
            jobs.append(asyncio.create_task(c.fetch(endpoint, path, keys)))

        launch("B", b)
        await entered.wait()
        launch("BD", b, d)
        launch("AB", a, b)
        await wait_for(lambda: len(gate_of(c).waiters) == 2)
        await asyncio.sleep(0.2)
        launch("quick", a)
        await wait_for(lambda: len(gate_of(c).waiters) == 3)
        go.set()
        try:
            await jobs[0]
            await asyncio.wait_for(jobs[-1], 0.3)
        finally:
            for t in jobs:
                t.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)


@pytest.mark.parametrize("places", [1, 4])
async def test_long_delay_not_lost_behind_full_fifo(places):
    class Pushback(MemorySession):
        def _answer(self, r):
            if r.url.endswith("/push"):
                return make_response(b"ok", url=r.url, method=r.method, status=429, headers={"Retry-After": "0.2"})
            return super()._answer(r)

    s = Pushback()
    c = memory(s, config=cfg("aiohttp", workers=1, cap=0.1))
    a = Limit.concurrent("key", max_in_flight=places).by(1)
    push, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @c.middleware
    def mw():
        async def handler(call_next, request):
            if request.url.endswith("/push"):
                await push.wait()
            try:
                return await call_next(request)
            except RetryAfterTooLong:
                entered.set()
                await release.wait()
                raise

        return handler

    async with c:
        # One place parks the peer at the gate. Four put three peers
        # in the FIFO, in a blocked put and in the ready queue respectively.
        paths = ["push", "first", "second", "third"]
        jobs = [asyncio.create_task(c.fetch(endpoint, path, a)) for path in paths]
        if places == 1:
            jobs.extend(asyncio.create_task(c.fetch(endpoint, path)) for path in ("one", "two"))
        manager = c._manager
        assert manager is not None
        await wait_for(lambda: manager._routing is not None and manager._pending.full())
        push.set()
        await entered.wait()
        try:
            async with asyncio.timeout(0.5):
                for peer in jobs[1:4]:
                    with pytest.raises(RetryAfterTooLong):
                        await asyncio.shield(peer)
        finally:
            release.set()
        results = await asyncio.gather(*jobs, return_exceptions=True)
        assert all(isinstance(exc, RetryAfterTooLong) for exc in results[:4])
        assert len({exc.until for exc in results if isinstance(exc, RetryAfterTooLong)}) == 1
        assert results[4:] == (["{}", "{}"] if places == 1 else [])
        clear(gate_of(c))


async def test_expired_key_not_counted():
    spec = Limit.every("x", seconds=0.01)
    async with memory(MemorySession(), max_live_keys=1) as c:
        await c.fetch(endpoint, "first", spec.by(1))
        time.sleep(0.025)  # noqa: ASYNC251 - simulate an overdue timer
        await c.fetch(endpoint, "second", spec.by(2))


async def test_handler_slot_does_not_rescan_every_method():
    from tests.manager import make_manager

    n = 5000
    s = MemorySession()
    m = make_manager(
        sessionmaker=lambda: s, scheduler_config=SchedulerConfig(concurrent_requests=1, concurrent_handlers=1)
    )
    m.start_listening()
    gate = m._gate
    shared = Limit.every("shared", seconds=60).by(1)
    other = Limit.every("method", seconds=1)
    stop, entered = asyncio.Event(), asyncio.Event()

    async def hold(response):
        entered.set()
        await stop.wait()

    try:
        await m.sender(Request(API + "/hold", limit=shared, callback=hold))
        await entered.wait()
        for i in range(n):
            await m.sender(Request(API + "/wait", limit=(shared, other.by(i))))
        await m.sender(Request(API + "/other"))
        await wait_for(lambda: len(gate.waiters) == n)
        before = gate.checks
        stop.set()
        await wait_for(lambda: len(s.paths) == 2)
        await asyncio.sleep(0.02)
        assert gate.checks - before < n
    finally:
        stop.set()
        await m.close()
