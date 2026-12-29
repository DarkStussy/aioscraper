import asyncio
from collections import Counter
from typing import Any, cast

import pytest

from recadero import Client, Limit, LimitCapacity, LimitError, Recadero, Request
from tests.limits.helpers import cfg, clear, endpoint, gate_of, pace
from tests.test_calls import API, MemorySession

pytestmark = pytest.mark.timeout(15)


async def test_scheduled_and_raw_isolation():
    s = MemorySession()
    failures = []
    keys = iter(["A", "B"])

    def shifting():
        return endpoint("drift", pace(next(keys)))

    async def failed(exc):
        failures.append(type(exc))

    async def ignore(result):
        pass

    async def produce(schedule, schedule_request):
        with pytest.raises(LimitError):
            await schedule.options(on=ignore)(endpoint, "bad", None)
        with pytest.raises(LimitError):
            await schedule_request(Request(API + "/raw", limit=cast(Any, 42)))
        await schedule.options(on=ignore, on_error=failed)(shifting)
        await schedule_request(Request(API + "/valid", limit=pace("a")))
        await schedule.options(on=ignore)(endpoint, "ok", pace("b"))

    async with Recadero(produce, sessionmaker_factory=lambda _: lambda: s, rule=lambda r: ()) as app:
        await app.wait()
    assert failures == [LimitError]
    assert sorted(s.paths) == ["ok", "valid"]


async def test_scheduled_rule_failure_keeps_cause_out_of_logs(net, caplog):
    account_key = "key-from-callback"
    seen = Counter()

    def rule(r):
        seen[r.url] += 1
        if r.url.endswith("changed") and seen[r.url] > 1:
            raise ValueError(account_key)
        return ()

    async def on(result):
        pass

    async def produce(schedule):
        await schedule.options(on=on)(net.ep, "changed")
        await schedule.options(on=on)(net.ep, "good")

    async with Recadero(produce, rule=rule) as app:
        await app.wait()
    assert net.counts == Counter(good=1)
    assert isinstance(app.errors[0].exception.__cause__, ValueError)
    assert account_key not in caplog.text


async def test_broken_build_or_middleware_returns_every_permit(net):
    keys = (Limit.every("once", seconds=60).by(1), Limit.concurrent("open", max_in_flight=1).by(1))
    first = True

    def broken():
        nonlocal first
        if not first:
            raise ValueError("broken build")
        first = False
        return net.ep("broken", keys)

    c = Client()

    @c.middleware
    def mw():
        async def middleware(call_next, request):
            if request.url.endswith("fail"):
                raise ValueError("middleware")
            return await call_next(request)

        return middleware

    async with c:
        with pytest.raises(ValueError, match="broken build"):
            await c.fetch(broken)
        with pytest.raises(ValueError, match="middleware"):
            await c.fetch(net.ep, "fail", keys)
        assert not gate_of(c).states
        await asyncio.wait_for(c.fetch(net.ep, "live", keys), 0.5)
        assert net.counts == Counter(live=1)
        clear(gate_of(c))


async def test_callback_failure_redacts_rule_cause(net, caplog):
    account_id = "private-account-key"
    calls = 0

    def rule(request):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise KeyError(request.limit.key)
        return ()

    async def on(result):
        pass

    async def on_error(exc):
        raise RuntimeError("handler failed")

    async def produce(schedule):
        await schedule.options(on=on, on_error=on_error)(
            net.ep, "items", Limit.every("items", seconds=1).by(account_id)
        )

    async with Recadero(produce, rule=rule) as app:
        await app.wait()
    assert calls == 2
    assert app.errors
    assert not net.log
    assert account_id not in caplog.text


async def test_grouped_limit_error_never_retries(net):
    client = Client(config=cfg("aiohttp"), should_retry=lambda *_: True)

    @client.middleware
    def factory():
        async def handler(call_next, request):
            async with asyncio.TaskGroup() as group:
                first = group.create_task(call_next(request))
                await first
                await call_next(request)
            return first.result()

        return handler

    async with client:
        with pytest.raises((ExceptionGroup, LimitError)) as caught:
            await client.fetch(net.ep, "items", Limit.every("items", seconds=0.005).by(1))
        if isinstance(caught.value, ExceptionGroup):
            assert caught.value.subgroup(LimitError) is not None
    assert net.counts["items"] == 1


async def test_capacity_is_atomic_for_recadero(net):
    quota = Limit.every("quota", seconds=60)
    failures = []
    done = asyncio.Event()

    async def on_error(exc):
        failures.append(exc)
        done.set()

    async def on(result):
        done.set()

    async def produce(schedule):
        run = schedule.options(on=on, on_error=on_error)
        for path, keys in (("one", quota.by(1)), ("too-many", (quota.by(2), quota.by(3))), ("last", quota.by(4))):
            done.clear()
            await run(net.ep, path, keys)
            await done.wait()

    async with Recadero(produce, max_live_keys=2) as app:
        await app.wait()
    assert len(failures) == 1
    assert isinstance(failures[0], LimitCapacity)
    assert [path for path, _ in net.log] == ["one", "last"]
