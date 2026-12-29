import asyncio
import logging
from typing import Any, cast, get_type_hints

import pytest

from recadero import Client, Limit, LimitCapacity, LimitConflict, LimitError, Recadero
from tests.helpers import wait_for
from tests.limits.helpers import CFG, cfg, check_spacing, endpoint, gate_of, memory, pace
from tests.mocks import make_response
from tests.test_calls import MemorySession

pytestmark = pytest.mark.timeout(15)


def test_invalid_limit_description_fails_at_declaration():
    with pytest.raises(LimitError, match="static rule name"):
        Limit.every("  ", seconds=1)
    with pytest.raises(LimitError, match="unknown rule"):
        Limit("reports", "unknown", 1, 1)


async def test_key_budget_rechecked_when_waiter_can_run(net):
    account = Limit.concurrent("slot", max_in_flight=1).by(1)
    method = Limit.every("reports", seconds=60).by(1)
    other = Limit.every("other", seconds=60).by(1)
    net.wait["owner"] = asyncio.Event()
    async with Client(max_live_keys=2) as client:
        gate = gate_of(client)
        owner = asyncio.create_task(client.fetch(net.ep, "owner", account))
        await wait_for(lambda: net.counts["owner"])
        waiting = asyncio.create_task(client.fetch(net.ep, "waiting", (account, method)))
        await wait_for(lambda: len(gate.waiters) == 1)
        # Another live window claims the spare key while the account is busy.
        await client.fetch(net.ep, "other", other)
        net.wait["owner"].set()
        await owner
        with pytest.raises(LimitCapacity):
            await waiting
        assert not gate.waiters
        assert set(gate.states) == {other}
        assert await client.fetch(net.ep, "next", account) == "ok"
    assert [path for path, _ in net.log] == ["owner", "other", "next"]


async def test_conflict_after_gc_and_private_logs(caplog):
    caplog.set_level(logging.DEBUG)
    s = MemorySession()
    key = "token-not-for-logs"
    async with memory(s) as c:
        await c.fetch(endpoint, "first", pace(key, 0.01))
        await wait_for(lambda: not gate_of(c).states)
        for other in (key, "other"):
            with pytest.raises(LimitConflict) as e:
                await c.fetch(endpoint, "conflict", pace(other, 0.5))
            assert key not in str(e.value)
        with pytest.raises(LimitConflict):
            await c.fetch(endpoint, "both", (pace(name="new"), pace(period=0.5, name="new")))
        await c.fetch(endpoint, "fine", pace(key, 0.01))
    assert key not in caplog.text
    assert key not in repr(pace(key))
    assert s.paths == ["first", "fine"]


async def test_invalid_rules_local():
    s = MemorySession()

    def rule(r):
        if r.url.endswith("raise"):
            raise KeyError("private")
        if r.url.endswith("missing"):
            return None
        return ()

    async with memory(s, rule=rule) as c:
        for path, x in (
            ("bad", None),
            ("bad", False),
            ("bad", []),
            ("bad", Limit.every("a", seconds=1)),
            ("raise", ()),
            ("missing", ()),
        ):
            with pytest.raises(LimitError):
                await c.fetch(endpoint, path, x)
        for period in (True, 0, -1, float("nan"), float("inf"), "20"):
            with pytest.raises(LimitError):
                await c.fetch(lambda value=period: endpoint("bad", pace(period=cast(Any, value))))
        await c.fetch(endpoint, "ok")
    assert s.paths == ["ok"]


async def test_middleware_change_and_second_dispatch():
    s = MemorySession()
    c = memory(s, should_retry=lambda *_: True)

    @c.middleware
    def factory():
        async def middleware(call_next, request):
            if request.url.endswith("change"):
                request.limit = ()
            if request.url.endswith("twice"):
                await call_next(request)
            return await call_next(request)

        return middleware

    async with c:
        for path in ("change", "twice"):
            with pytest.raises(LimitError):
                await c.fetch(endpoint, path, pace())
        await c.fetch(endpoint, "ok")
    assert s.paths == ["twice", "ok"]


async def test_fetch_rebuild_same_key_different_interval():
    s = MemorySession()
    periods = iter([0.05, 0.5])
    async with memory(s, should_retry=lambda *_: True) as c:
        with pytest.raises(LimitError):
            await c.fetch(lambda: endpoint("changed", pace(period=next(periods))))
        await c.fetch(endpoint, "ok")
    assert s.paths == ["ok"]


async def test_two_clients_reuse_description_only():
    x = pace(period=60)
    s = MemorySession()
    async with memory(s) as one, memory(s) as two:
        await one.fetch(endpoint, "one", x)
        await two.fetch(endpoint, "two", x)
    assert s.paths == ["one", "two"]


async def test_counterexample_key_changes_on_every_page(origin):
    """Expected vulnerability of the model. Distinct valid strings bypass an account quota."""
    get, events, *_ = origin
    quota = Limit.every("pages", seconds=20)
    async with Client(config=CFG) as c:
        await asyncio.gather(*(c.fetch(get, "page", quota.by(f"customer:{page}")) for page in range(3)))
    assert len(events) == 3
    assert events[-1][1] - events[0][1] < 20


async def test_rule_cannot_be_removed_by_explicit_override():
    s = MemorySession()

    def rule(r):
        return () if r.url.endswith("except") else pace(period=60, name="host")

    async with memory(s, rule=rule) as c:
        await c.fetch(endpoint, "first")
        t = asyncio.create_task(c.fetch(endpoint, "second", pace()))
        await wait_for(lambda: bool(gate_of(c).waiters))
        await c.fetch(endpoint, "except")
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
    assert s.paths == ["first", "except"]


async def test_retry_rebuild_cannot_swap_rule():
    s = MemorySession(statuses={"retry": [500]})
    keys = iter(["A", "A", "B"])
    async with memory(s, config=CFG) as c:
        with pytest.raises(LimitError):
            await c.fetch(lambda: endpoint("retry", pace(next(keys))))
        await c.fetch(endpoint, "ok")
    assert s.paths == ["retry", "ok"]


async def test_key_conflict_cause_and_capacity(net, caplog):
    account_key = "account_key-account-id"
    caplog.set_level(logging.DEBUG)

    def rule(r):
        if r.url.endswith("bad"):
            raise KeyError(account_key)
        return ()

    a = Limit.every("sku", seconds=0.12)
    assert a.by(1) == a.by("1")
    for value in (True, False, None, 1.0, [], "", " "):
        with pytest.raises(LimitError):
            a.by(cast(Any, value))
    async with Client(rule=rule, max_live_keys=1) as c:
        with pytest.raises(LimitError) as err:
            await c.fetch(net.ep, "bad")
        assert isinstance(err.value.__cause__, KeyError)
        assert account_key not in str(err.value)
        await c.fetch(net.ep, "first", a.by(account_key))
        with pytest.raises(LimitConflict) as exc:
            await c.fetch(net.ep, "conflict", Limit.every("sku", seconds=0.5).by(account_key))
        assert all(x in str(exc.value) for x in ("sku", "0.12", "0.5"))
        with pytest.raises(LimitCapacity) as full:
            await c.fetch(net.ep, "overflow", a.by(2))
        assert all(account_key not in str(x) for x in (exc.value, full.value, repr(a.by(account_key))))
        assert a.by(account_key) in gate_of(c).states
        await c.fetch(net.ep, "second", a.by(account_key))
        check_spacing(net.times("first", "second"), 0.12)
        await wait_for(lambda: not gate_of(c).states)
        await c.fetch(net.ep, "after", a.by(2))
        assert [p for p, t in net.log] == ["first", "second", "after"]
    assert account_key not in caplog.text


async def test_callbacks_and_retries(net):
    x = Limit.every("callback", seconds=0.045).by(1)
    net.replies["cb"] = [(503, None)]
    got = []

    async def on(value):
        got.append(value)

    async def produce(schedule):
        for _ in range(6):
            await schedule.options(on=on)(net.ep, "cb", x)

    async with Recadero(produce, config=cfg("aiohttp")) as app:
        result = await app.wait()
    assert result.ok
    assert got == ["ok"] * 6
    assert net.counts["cb"] == 7
    check_spacing(net.times("cb"), 0.045)


async def test_async_rule_is_rejected_without_leaking_a_coroutine():
    async def rule(_):
        return ()

    session = MemorySession()
    async with memory(session, rule=rule) as client:
        with pytest.raises(LimitError, match="synchronous"):
            await client.fetch(endpoint, "bad")
    assert not session.paths


@pytest.mark.parametrize("backend", ["aiohttp", "httpx", "httpx2"])
async def test_cache_background_must_not_bypass_limit(net, backend):
    key = Limit.every("report", seconds=10).by(42)
    jobs = []
    finished, resume = asyncio.Event(), asyncio.Event()

    async def cache_callback():
        finished.set()

    async def produce(schedule_request, fetch):
        r = net.ep("background", key).request
        r.callback = cache_callback
        await schedule_request(r)
        await finished.wait()
        await fetch(net.ep, "other", key)
        resume.set()
        await asyncio.gather(*jobs, return_exceptions=True)

    a = Recadero(produce, config=cfg(backend))

    @a.middleware
    def cache():
        async def cached(call_next, request):
            if request.url.endswith("background"):

                async def refresh():
                    await resume.wait()
                    return await call_next(request)

                jobs.append(asyncio.create_task(refresh()))
                return make_response(b"cached")
            return await call_next(request)

        return cached

    async with a:
        await a.wait(timeout=2)
    assert [p for p, _ in net.log] == ["other"]
    assert len(jobs) == 1
    assert isinstance(jobs[0].exception(), LimitError)


async def test_rule_cannot_mutate_limit_silently(net):
    key = Limit.every("report", seconds=10).by(42)

    def rule(r):
        r.limit = key
        return ()

    async with Client(config=cfg("aiohttp"), rule=rule) as c:
        with pytest.raises(LimitError):
            await c.fetch(net.ep, "r1")
        assert not net.log


@pytest.mark.parametrize("kind", [Client, Recadero])
def test_type_hints(kind):
    get_type_hints(kind.__init__)
