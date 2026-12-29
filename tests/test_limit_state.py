from types import SimpleNamespace

import pytest

from recadero import Limit, LimitConflict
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
    gate.register(resolve(None, SimpleNamespace(limit=a)))
    with pytest.raises(LimitConflict):
        gate.register(resolve(None, SimpleNamespace(limit=(extra, b))))
    assert gate.names == {"items": a.spec}


def test_request_and_rule_share_capacity_but_retain_origins():
    a = Limit.every("items", seconds=1).by(1)
    host = Limit.concurrent("host", max_in_flight=2).by("api")
    contract = resolve(lambda _: (a, host), SimpleNamespace(limit=(a, a)))
    assert contract.own == {a}
    assert contract.keys == {a, host}
