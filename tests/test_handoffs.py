import asyncio
from time import monotonic

import pytest

from recadero.config import RateLimitConfig, RequestRetryConfig
from recadero.core.rate_limiter import Handoffs, RateLimitManager, RequestGroup
from recadero.types.session import Attempt, Request
from tests.helpers import wait_for


def item(key: str, priority: int) -> Attempt:
    return Attempt(priority=priority, request=Request(f"https://{key}.example.com/{priority}"))


@pytest.mark.parametrize("cancel", [True, False])
async def test_ready_priority_updates_before_the_next_release(cancel: bool):
    window = Handoffs(1)
    gate = asyncio.Event()
    sent: list[float] = []

    async def schedule(attempt: Attempt):
        sent.append(attempt.priority)
        await gate.wait()
        attempt.release_permit()

    groups = [RequestGroup(k, 0, 60, schedule, lambda *_: None, window=window) for k in ("busy", "a", "b")]
    busy, a, b = groups
    try:
        for group in groups:
            group.start_listening()
        busy.put(item("busy", 0))
        await wait_for(lambda: len(sent) == 1)
        a.put(item("a", 5))
        b.put(item("b", 2))
        await wait_for(lambda: len(window.waiting) == 2)
        gate.set()
        await asyncio.sleep(0)
        head = item("a", 1)
        a.put(head)
        if cancel:
            a._discard(head)
        await wait_for(lambda: not window.busy)
        assert sent == ([0, 2, 5] if cancel else [0, 1, 2, 5])
    finally:
        for group in groups:
            await group.close()


async def test_oldest_ready_group_gets_the_eighth_contested_grant():
    gate = asyncio.Event()
    sent: list[float] = []

    async def schedule(attempt: Attempt):
        sent.append(attempt.priority)
        await gate.wait()
        attempt.release_permit()

    async with RateLimitManager(RateLimitConfig(per_group=True), RequestRetryConfig(), schedule) as manager:
        await manager(item("busy", 0))
        await manager(item("old", 10))
        for i in range(10):
            await manager(item(f"new{i}", 1))
        await wait_for(lambda: len(manager._window.waiting) == 11)
        gate.set()
        await wait_for(lambda: not manager.active)
        assert sent == [0] + [1] * 7 + [10] + [1] * 3


class AdmissionError(BaseException):
    pass


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError, AdmissionError])
async def test_task_factory_failure_returns_capacity(error):
    sent = []

    async def schedule(attempt: Attempt):
        sent.append(attempt.priority)
        attempt.release_permit()

    def reject(loop, coro, **kwargs):
        raise error("no tasks")

    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    async with RateLimitManager(RateLimitConfig(per_group=True), RequestRetryConfig(), schedule) as manager:
        try:
            loop.set_task_factory(reject)
            await manager(item("failed", 1))
        finally:
            loop.set_task_factory(previous)
        await manager(item("other", 2))
        await wait_for(lambda: not manager.active)
        assert sent == [2]
        assert manager._error_collector.counts == {"rate_limiter": 1}
        assert manager._window.busy == 0


async def test_admission_error_is_collected_and_does_not_strand_its_group():
    sent = []

    async def schedule(attempt: Attempt):
        if attempt.priority == 1:
            raise AdmissionError
        sent.append(attempt.priority)
        attempt.release_permit()

    config = RateLimitConfig(per_group=True, group_concurrency=1)
    async with RateLimitManager(config, RequestRetryConfig(), schedule) as manager:
        await manager(item("a", 1))
        await manager(item("a", 2))
        await wait_for(lambda: not manager.active)
        assert sent == [2]
        assert manager._error_collector.counts == {"rate_limiter": 1}


async def test_close_accounts_for_an_already_finished_admission():
    failed = asyncio.Event()

    async def schedule(attempt: Attempt):
        failed.set()
        raise RuntimeError("no tasks")

    manager = RateLimitManager(RateLimitConfig(per_group=True), RequestRetryConfig(), schedule)
    await manager(item("a", 0))
    await failed.wait()
    await manager.close()
    assert manager._window.busy == 0
    assert manager._error_collector.counts == {"rate_limiter": 1}


async def test_shorter_interval_does_not_erase_outstanding_deadline():
    sent = []
    retired = []

    async def schedule(attempt: Attempt):
        sent.append(monotonic())
        attempt.release_permit()

    group = RequestGroup("a", 0.3, 0.05, schedule, lambda *_: retired.append(monotonic()))
    group.start_listening()
    try:
        group.put(item("a", 1))
        await wait_for(lambda: not group.active)
        group.set_interval(0.01)
        # Re-evaluate the idle timeout after a short pause.
        group.pause(0.02)
        await wait_for(lambda: bool(retired))
        assert retired[0] - sent[0] >= 0.299
    finally:
        await group.close()


@pytest.mark.parametrize("pause", [0, 120])
async def test_early_idle_timer_keeps_the_group_until_its_deadline(monkeypatch: pytest.MonkeyPatch, pause: int):
    """An asyncio timer may run up to one clock tick early."""
    loop = asyncio.get_running_loop()
    call_at = loop.call_at
    retired = []
    deadlines = []

    async def schedule(attempt: Attempt):
        attempt.release_permit()

    group = RequestGroup("idle", 30, 1, schedule, lambda *_: retired.append(True))

    def early(when, callback, *args, context=None):
        if callback != group._retire:
            return call_at(when, callback, *args, context=context)
        deadlines.append(when)
        if len(deadlines) == 1:
            return loop.call_soon(callback, *args, context=context)
        return call_at(when, callback, *args, context=context)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(loop, "call_at", early)
            group.start_listening()
            if pause:
                group.pause(pause)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        assert not retired
        assert len(deadlines) == 2
        assert deadlines[0] == deadlines[1]
        group.stop()
        await wait_for(lambda: bool(retired))
    finally:
        await group.close()


async def test_pause_between_selection_and_admission_preserves_order():
    sent = []

    async def schedule(attempt: Attempt):
        sent.append(attempt.priority)
        attempt.release_permit()

    group = RequestGroup("a", 0, 60, schedule, lambda *_: None)
    group.put(item("a", 2))
    group.start_listening()
    try:
        # The first tick has selected the head. Its admission task runs next.
        await asyncio.sleep(0)
        assert group._admitting is not None
        group.pause(0.05)
        group.put(item("a", 1))
        await wait_for(lambda: not group.active)
        assert sent == [1, 2]
    finally:
        await group.close()


async def test_cancelling_the_only_waiting_request_withdraws_its_group():
    gate = asyncio.Event()
    sent = []

    async def schedule(attempt: Attempt):
        sent.append(attempt.priority)
        await gate.wait()
        attempt.release_permit()

    window = Handoffs(1)
    busy, waiting = [RequestGroup(k, 0, 60, schedule, lambda *_: None, window=window) for k in ("busy", "waiting")]
    try:
        busy.start_listening()
        busy.put(item("busy", 1))
        await wait_for(lambda: bool(sent))
        waiting.start_listening()
        request = item("waiting", 2)
        waiting.put(request)
        await wait_for(lambda: bool(window.waiting))
        waiting._discard(request)
        assert not window.waiting
        gate.set()
        await wait_for(lambda: not window.busy)
        assert sent == [1]
    finally:
        await busy.close()
        await waiting.close()
