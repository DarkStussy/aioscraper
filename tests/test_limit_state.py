from types import SimpleNamespace

import pytest

from recadero import Limit, LimitConflict, Request
from recadero.core.limits import Gate, State, resolve


def test_window_has_an_open_left_boundary():
    state = State(expires=[1.0, 1.5, 2.0])
    state.prune(1.0)
    assert sorted(state.expires) == [1.5, 2.0]
    state.prune(2.0)
    assert not state.expires


def test_conflicting_registration_is_atomic():
    gate = Gate(None, 100, 10)
    a = Limit.every("items", seconds=1).by(1)
    b = Limit.every("items", seconds=2).by(2)
    extra = Limit.every("extra", seconds=1).by(1)
    gate.register(resolve(None, Request("https://example.org/", limit=a)))
    with pytest.raises(LimitConflict):
        gate.register(resolve(None, Request("https://example.org/", limit=(extra, b))))
    assert gate.names == {"items": a.spec}


def test_request_and_rule_share_capacity_but_retain_origins():
    a = Limit.every("items", seconds=1).by(1)
    host = Limit.concurrent("host", max_in_flight=2).by("api")
    contract = resolve(lambda _: (a, host), Request("https://example.org/", limit=(a, a)))
    assert contract.own == {a}
    assert contract.keys == {a, host}


@pytest.mark.asyncio
async def test_stale_responses_cannot_undo_or_repeat_a_slowdown(monkeypatch):
    from recadero.core import limits
    from recadero.types.session import Attempt

    now = 10.0
    monkeypatch.setattr(limits, "time", SimpleNamespace(perf_counter=lambda: now))
    gate = Gate(None, 100, 10)
    spec = Limit.adaptive("unknown", initial_seconds=1, success_threshold=1)
    account = spec.by(1)

    def start(key):
        request = Request("https://example.org/", limit=key)
        item = Attempt(0, request, contract=resolve(None, request))
        assert not gate.park(item)
        assert item.lease
        item.lease.sent()
        return item.lease

    try:
        first = start(account)
        now += 1
        second = start(account)
        now += 1
        third = start(account)
        independent = start(spec.by(2))
        first.outcome(429, 1)
        second.outcome(503, 1)
        third.outcome(200, None)
        independent.outcome(200, None)
        for lease in (first, second, third, independent):
            lease.release()
        assert gate.states[account].interval == 2
        assert gate.states[account].pause == 14
        assert gate.states[spec.by(2)].interval == 0.5
        assert gate.states[spec.by(2)].expires == [13]
    finally:
        gate.close()


@pytest.mark.asyncio
async def test_early_timer_does_not_forget_a_live_window(monkeypatch):
    from recadero.core import limits
    from recadero.types.session import Attempt

    now = 10.0
    monkeypatch.setattr(limits, "time", SimpleNamespace(perf_counter=lambda: now))
    gate = Gate(None, 1, 10)
    key = Limit.every("report", seconds=300).by(1)
    request = Request("https://example.org/", limit=key)
    attempt = Attempt(0, request, contract=resolve(None, request))
    try:
        assert not gate.park(attempt)
        assert attempt.lease
        attempt.lease.sent()
        attempt.release_permit()
        for now in (70.0, 309.999, 310.0):
            assert gate.timer is not None
            gate.timer.cancel()
            gate._tick()
            assert (key in gate.states) == (now < 310)
    finally:
        gate.close()


@pytest.mark.asyncio
async def test_window_does_not_open_on_an_early_coarse_tick(monkeypatch):
    from recadero.core import limits
    from recadero.types.session import Attempt

    # A send just before the tick at 10.015625. Two ticks later the
    # low-resolution clock reports 31 ms, but only 17 ms have elapsed.
    now = 10.015
    clock = SimpleNamespace(monotonic=lambda: int(now * 64) / 64, perf_counter=lambda: now)
    monkeypatch.setattr(limits, "time", clock)
    gate = Gate(SimpleNamespace(allows_scheduled=True, wake=lambda: None), 1, 10)
    request = Request("https://example.org/", limit=Limit.every("items", seconds=0.025).by(1))
    first = Attempt(0, request, contract=resolve(None, request))
    second = Attempt(0, request, contract=first.contract)
    try:
        assert not gate.park(first)
        assert first.lease
        first.lease.sent()
        first.release_permit()
        now = 10.032
        assert gate.park(second)
        now = 10.041
        assert gate.timer
        gate.timer.cancel()
        gate._tick()
        assert gate.pop() is second
        second.release_permit()
    finally:
        gate.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("after_pause", [0.01, 0.21])
async def test_server_pause_keeps_priority_across_overlapping_keys(monkeypatch, after_pause):
    from recadero.core import limits
    from recadero.types.session import Attempt

    now = 10.0
    monkeypatch.setattr(limits, "time", SimpleNamespace(monotonic=lambda: now, perf_counter=lambda: now))
    gate = Gate(SimpleNamespace(allows_scheduled=True, wake=lambda: None), 2, 10)
    account = Limit.concurrent("account", max_in_flight=1).by(1)
    method = Limit.concurrent("method", max_in_flight=1).by(1)

    def attempt(priority):
        # Only the account pauses, but both lanes must agree on the order.
        request = Request("https://example.org/", limit=account)
        return Attempt(priority, request, contract=resolve(lambda _: method, request))

    owner, normal, urgent = attempt(0), attempt(2), attempt(1)
    try:
        assert not gate.park(owner)
        assert gate.park(normal)
        now += 0.01
        assert gate.park(urgent)
        assert owner.lease
        owner.lease.outcome(429, 1)
        owner.release_permit()
        now += 1 + after_pause
        assert gate.pop() is urgent
        urgent.release_permit()
        assert gate.pop() is normal
        normal.release_permit()
    finally:
        gate.close()


def test_joint_protection_yields_only_to_higher_priority(monkeypatch):
    from recadero.core import limits
    from recadero.types.session import Attempt

    now = 10.0
    monkeypatch.setattr(limits, "time", SimpleNamespace(perf_counter=lambda: now))
    gate = Gate(SimpleNamespace(allows_scheduled=True, wake=lambda: None), 2, 10)
    a, b = (Limit.concurrent(name, max_in_flight=1).by(1) for name in ("A", "B"))

    def attempt(keys, priority=0):
        request = Request("https://example.org/", limit=keys)
        return Attempt(priority, request, contract=resolve(None, request))

    owner, joint = attempt(b), attempt((a, b))
    try:
        assert not gate.park(owner)
        assert gate.park(joint)
        now += 0.5
        # The joint waiter protects A while B is occupied.
        low, equal, urgent = attempt(a, 1), attempt(a), attempt(a, -10)
        assert gate.park(low)
        assert gate.park(equal)
        assert not gate.park(urgent)
        assert urgent.lease
        urgent.release_permit()
        owner.release_permit()

        # Both keys are now free. Compare with the ready queue before dispatch.
        ready = attempt(a, -10)
        assert gate.pop(before=ready) is None
        assert not gate.park(ready)
        ready.release_permit()
        for expected in (joint, equal, low):
            assert gate.pop() is expected
            expected.release_permit()
    finally:
        gate.close()
