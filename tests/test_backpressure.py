import asyncio
from typing import Callable

import pytest

from recadero.config import BackoffStrategy, RequestRetryConfig, SchedulerConfig
from recadero.core.limits import resolve
from recadero.core.request_manager import RequestManager
from recadero.core.session import BaseSession
from recadero.holders import MiddlewareHolder
from recadero.limits import Limit, Rule
from recadero.types import Request, ScheduleRequest
from tests.helpers import wait_and_settle
from tests.manager import by_host, make_manager
from tests.test_request_manager import FakeSession, FixedStatusSession, attempt


def _manager(
    *,
    max_pending: int,
    session_factory: Callable[[], BaseSession] = FakeSession,
    middleware_holder: MiddlewareHolder | None = None,
    retry_config: RequestRetryConfig | None = None,
    rule: Rule | None = None,
    concurrent_requests: int = 64,
    concurrent_handlers: int = 0,
    pending_requests: int = 1,
) -> RequestManager:
    return make_manager(
        scheduler_config=SchedulerConfig(
            ready_queue_max_size=max_pending,
            concurrent_requests=concurrent_requests,
            concurrent_handlers=concurrent_handlers,
            pending_requests=pending_requests,
        ),
        rule=rule,
        retry_config=retry_config or RequestRetryConfig(),
        sessionmaker=session_factory,
        middleware_holder=middleware_holder,
    )


async def test_sender_blocks_when_pending_is_full():
    """Without a consumer the second request must not be accepted."""
    manager = _manager(max_pending=1)

    await manager.sender(Request(url="https://api.test.com/1"))

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(manager.sender(Request(url="https://api.test.com/2")), timeout=0.1)

    await manager.close()


async def test_delayed_requests_count_towards_the_limit():
    """The bug: delayed retries went into an unbounded heap and bypassed the limit."""
    manager = _manager(max_pending=1)

    await manager.sender(Request(url="https://api.test.com/1", delay=30.0))

    assert len(manager._queue.delayed) == 1
    assert manager._queue.pop_ready() is None

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(manager.sender(Request(url="https://api.test.com/2")), timeout=0.1)

    await manager.close()


async def test_consuming_a_request_frees_a_slot():
    manager = _manager(max_pending=1)

    await manager.sender(Request(url="https://api.test.com/1"))

    async def send_second() -> Request:
        return await manager.sender(Request(url="https://api.test.com/2"))

    blocked = asyncio.create_task(send_second())
    await asyncio.sleep(0.05)
    assert not blocked.done()

    manager.start_listening()

    await asyncio.wait_for(blocked, timeout=5.0)
    await asyncio.wait_for(manager.shutdown(), timeout=5.0)
    await manager.close()


async def test_unlimited_by_default():
    manager = _manager(max_pending=0)

    for i in range(50):
        await asyncio.wait_for(manager.sender(Request(url=f"https://api.test.com/{i}")), timeout=1.0)

    assert len(manager._queue) == 50

    await manager.close()


async def test_retry_storm_does_not_deadlock():
    """Retries are enqueued from inside a request job, so a full pending set blocks a
    worker. The listener must still drain and let everything finish."""
    retry_config = RequestRetryConfig(
        enabled=True,
        attempts=2,
        backoff=BackoffStrategy.CONSTANT,
        base_delay=0.01,
    )
    manager = _manager(
        max_pending=2,
        session_factory=lambda: FixedStatusSession(status=503, body="unavailable"),
        retry_config=retry_config,
    )
    manager.start_listening()

    for i in range(10):
        await asyncio.wait_for(manager.sender(Request(url=f"https://api.test.com/{i}")), timeout=10.0)

    await asyncio.wait_for(manager.shutdown(), timeout=30.0)

    assert not manager._queue
    assert not manager._queue.delayed

    await manager.close()


async def test_rate_limited_group_does_not_bypass_the_limit():
    """The rate limiter group queue is unbounded, so the slot must be held until the
    request reaches the scheduler, not released when it leaves the ready queue."""
    # A long interval keeps the group holding requests instead of draining them.
    manager = _manager(max_pending=1, rule=lambda _: Limit.every("all", seconds=5).by(1))
    manager.start_listening()

    accepted = 0
    try:
        for i in range(20):
            await asyncio.wait_for(manager.sender(Request(url=f"https://api.test.com/{i}")), timeout=0.2)
            accepted += 1
    except TimeoutError:
        pass

    # One in the scheduler plus one parked in the group; the rest must not be accepted.
    assert accepted <= 3, f"{accepted} requests were accepted despite max_pending=1"

    await manager.close()


async def test_retry_does_not_deadlock_with_a_single_worker():
    """The tightest configuration: one worker, one pending job, one pending slot."""
    retry_config = RequestRetryConfig(
        enabled=True,
        attempts=2,
        backoff=BackoffStrategy.CONSTANT,
        base_delay=0.01,
    )
    manager = _manager(
        max_pending=1,
        concurrent_requests=1,
        pending_requests=1,
        session_factory=lambda: FixedStatusSession(status=503, body="unavailable"),
        retry_config=retry_config,
    )
    manager.start_listening()

    for i in range(4):
        await asyncio.wait_for(manager.sender(Request(url=f"https://api.test.com/{i}")), timeout=10.0)

    await asyncio.wait_for(manager.shutdown(), timeout=15.0)
    await manager.close()


async def test_send_from_inside_a_job_does_not_wait_for_a_slot():
    """A job occupies a scheduler slot, and slots are freed by the listener, which needs
    the scheduler to accept the next request. Blocking here deadlocks both."""
    manager = _manager(max_pending=1, concurrent_requests=1, pending_requests=1)
    sent = 0
    finished = asyncio.Event()

    async def callback(schedule_request: ScheduleRequest):
        nonlocal sent
        # More follow-ups than the scheduler can take, so the listener stops releasing
        # slots partway through and a waiting sender would never resume.
        for i in range(5):
            await schedule_request(Request(url=f"https://api.test.com/followup-{i}"))
            sent += 1

        finished.set()

    manager.start_listening()
    await manager.sender(Request(url="https://api.test.com/1", callback=callback))

    await asyncio.wait_for(finished.wait(), timeout=2.0)
    assert sent == 5

    await manager.close()


async def test_resending_the_same_request_object_frees_both_slots():
    """The reservation lives on the queue entry: one Request object can be queued twice."""
    manager = _manager(max_pending=2)
    request = Request(url="https://api.test.com/1")

    await manager.sender(request)
    await manager.sender(request)
    assert manager._admission_slots.count == 2

    manager.start_listening()
    await asyncio.wait_for(manager.shutdown(), timeout=5.0)

    assert manager._admission_slots.count == 0

    await manager.close()


async def test_job_sends_are_counted_although_they_do_not_wait():
    """Skipping the wait must not skip the accounting, or the entrypoint stops throttling."""
    manager = _manager(max_pending=1)

    await manager._job_sender(Request(url="https://api.test.com/1", delay=30.0))
    assert manager._admission_slots.count == 1

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(manager.sender(Request(url="https://api.test.com/2")), timeout=0.1)

    await manager.close()


@pytest.mark.parametrize("limited", [False, True])
async def test_pending_requests_bound_the_fifo_and_pass_backpressure_to_the_producer(limited: bool):
    manager = _manager(
        max_pending=1,
        concurrent_requests=2,
        pending_requests=2,
        rule=by_host(Limit.concurrent("test", max_in_flight=64)) if limited else None,
    )
    release = asyncio.Event()
    started: list[int] = []

    async def hold(index: int):
        started.append(index)
        await release.wait()

    async def produce():
        for i in range(10):
            await manager.sender(Request("https://api.test.com", callback=hold, cb_kwargs={"index": i}))

    manager.start_listening()
    producer = asyncio.create_task(produce())
    try:
        # Two callbacks run, two attempts have left the priority queues, one waits for admission.
        await wait_and_settle(lambda: len(started) == 2 and manager._pending.full())
        assert not producer.done()
        assert len(manager._running) == 2
        assert manager._admission_slots.count == 1

        # Both slots open together while the next put is blocked.
        release.set()
        async with asyncio.timeout(5):
            await producer
            await manager.wait()
        assert started == list(range(10))
        assert not manager._running
        assert manager._pending.empty()
        assert manager._admission_slots.count == 0
    finally:
        await manager.close()
        await producer


async def test_cancel_before_first_step_returns_the_permit_and_starts_the_next_attempt():
    manager = _manager(max_pending=1, concurrent_requests=1)
    sent: list[str] = []

    async def record(request: Request):
        sent.append(request.url)

    first = attempt(Request("https://api.test.com/first", callback=record))
    first.request.limit = Limit.concurrent("test", max_in_flight=1).by(1)
    first.contract = resolve(None, first.request)
    assert not manager._gate.park(first)
    assert manager._gate.states
    second = attempt(Request("https://api.test.com/second", callback=record))
    await manager._schedule(first)
    await manager._schedule(second)
    (task,) = manager._running
    task.cancel()

    manager.start_listening()
    try:
        await asyncio.wait_for(manager.wait(), timeout=2.0)
        assert not manager._gate.states
        assert sent == [second.request.url]
    finally:
        await manager.close()


async def test_admission_reserves_the_next_slot_in_fifo_order():
    manager = _manager(max_pending=1)
    first, second, third = (Request(f"https://api.test.com/{i}") for i in range(3))
    await manager.sender(first)
    waiting = [asyncio.ensure_future(manager.sender(request)) for request in (second, third)]
    try:
        await asyncio.sleep(0)
        for index, expected in enumerate((first, second, third)):
            queued = manager._queue.pop_ready()
            assert queued is not None
            assert queued.request is expected
            manager._admission_slots.release(queued)
            if index < 2:
                # The next producer owns the slot even before its task resumes.
                assert manager._admission_slots.count == 1
                await waiting[index]
        assert manager._admission_slots.count == 0
    finally:
        await manager.close()
        await asyncio.gather(*waiting)


@pytest.mark.parametrize("after_grant", [False, True])
async def test_cancelled_producer_passes_its_turn_to_the_next(after_grant: bool):
    manager = _manager(max_pending=1)
    await manager.sender(Request("https://api.test.com/first"))
    cancelled = asyncio.ensure_future(manager.sender(Request("https://api.test.com/cancel")))
    last = asyncio.ensure_future(manager.sender(Request("https://api.test.com/last")))
    try:
        await asyncio.sleep(0)
        first = manager._queue.pop_ready()
        assert first is not None
        if after_grant:
            manager._admission_slots.release(first)
        cancelled.cancel()
        if not after_grant:
            manager._admission_slots.release(first)
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        async with asyncio.timeout(1):
            await last
        remaining = manager._queue.pop_ready()
        assert remaining is not None
        assert remaining.request.url.endswith("/last")
        manager._admission_slots.release(remaining)
        assert not manager._queue
        assert manager._admission_slots.count == 0
    finally:
        await manager.close()
        await asyncio.gather(cancelled, last, return_exceptions=True)


async def test_stop_accepting_reclaims_granted_slots_and_wakes_all_waiters():
    manager = _manager(max_pending=1)
    await manager.sender(Request("https://api.test.com/first"))
    waiting = [asyncio.ensure_future(manager.sender(Request(f"https://api.test.com/{i}"))) for i in range(10)]
    try:
        await asyncio.sleep(0)
        first = manager._queue.pop_ready()
        assert first is not None
        manager._admission_slots.release(first)
        manager.stop_accepting()
        async with asyncio.timeout(1):
            await asyncio.gather(*waiting)
        assert not manager._queue
        assert manager._admission_slots.count == 0
        await manager._job_sender(Request("https://api.test.com/follow-up"))
        assert manager._admission_slots.count == 1
    finally:
        await manager.close()


async def test_follow_up_above_the_cap_does_not_wake_a_waiting_producer():
    manager = _manager(max_pending=1)
    await manager.sender(Request("https://api.test.com/first"))
    waiting = asyncio.ensure_future(manager.sender(Request("https://api.test.com/last")))
    try:
        await asyncio.sleep(0)
        await manager._job_sender(Request("https://api.test.com/follow-up"))
        first = manager._queue.pop_ready()
        assert first is not None
        manager._admission_slots.release(first)
        await asyncio.sleep(0)
        assert not waiting.done()
        follow_up = manager._queue.pop_ready()
        assert follow_up is not None
        manager._admission_slots.release(follow_up)
        async with asyncio.timeout(1):
            await waiting
        assert manager._admission_slots.count == 1
    finally:
        await manager.close()
        await waiting


@pytest.mark.parametrize("pending", [1, 16])
async def test_full_http_window_gives_callback_priority_over_the_backlog(pending: int):
    manager = _manager(max_pending=0, concurrent_requests=1, pending_requests=pending)
    sent = []

    async def record(request: Request):
        sent.append(request.url)

    async def first(schedule_request: ScheduleRequest):
        await schedule_request(Request("https://api.test.com/urgent", priority=-1, callback=record))

    manager.start_listening()
    try:
        await manager.sender(Request("https://api.test.com/first", callback=first))
        backlog = [f"https://api.test.com/{i}" for i in range(20)]
        for url in backlog:
            await manager.sender(Request(url, callback=record))
        await manager.wait()
        assert sent == ["https://api.test.com/urgent", *backlog]
    finally:
        await manager.close()
