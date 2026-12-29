from dataclasses import FrozenInstanceError
from typing import Any

import pytest

from recadero import Bound, Limit, LimitError


def test_bind_stable_account_id():
    policy = Limit.every("items", seconds=20)
    assert policy.by(1) == Limit.window("items", requests=1, seconds=20).by("1")
    assert policy.by(1) != policy.by("01")
    assert "private-id" not in repr(policy.by("private-id"))
    with pytest.raises(FrozenInstanceError):
        setattr(policy.by(1), "key", "changed")  # noqa: B010


@pytest.mark.parametrize("key", [None, "", "  ", False, True, 1.0, [], {}])
def test_bad_keys(key: Any):
    policy = Limit.concurrent("export", max_in_flight=2)
    with pytest.raises(LimitError):
        policy.by(key)
    with pytest.raises(LimitError):
        Bound(policy, key)


@pytest.mark.parametrize("value", [True, 0, -1, float("inf"), float("nan"), "1", None])
def test_bad_parameters(value: Any):
    with pytest.raises(LimitError):
        Limit.every("x", seconds=value)
    with pytest.raises(LimitError):
        Limit.window("x", requests=value, seconds=1)
    with pytest.raises(LimitError):
        Limit.concurrent("x", max_in_flight=value)
