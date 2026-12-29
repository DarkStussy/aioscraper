import asyncio
from typing import Never, assert_type

import pytest

from recadero import Call, Request, Response
from recadero.config import RateLimitConfig, RequestRetryConfig
from recadero.core.ticket import Ticket
from recadero.exceptions import HTTPException, RecaderoError
from recadero.types import RequestHandler
from tests.helpers import wait_for
from tests.test_backpressure import _manager
from tests.test_calls import API, RETRIES, Api, MemorySession, parse_nothing, parse_text
from tests.test_group_pause import PushbackSession
from tests.test_group_pause import _manager as grouped

pytestmark = pytest.mark.timeout(5)


def text(path: str, *, delay: float = 0) -> Call[str]:
    return Call(Request(f"{API}/{path}", delay=delay), parse_text)


@pytest.mark.parametrize("scheduled", [False, True])
async def test_task_factory_rejecting_a_pending_request_does_not_stall_the_fifo(scheduled: bool):
    session = PushbackSession(first="1")
    manager = _manager(
        max_pending=4,
        session_factory=lambda: session,
        rate_limit_config=RateLimitConfig(per_group=True, group_concurrency=3),
        concurrent_requests=1,
        concurrent_handlers=1,
        pending_requests=2,
    )
    manager.start_listening()
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()

    def reject_once(loop, coro, **kwargs):
        loop.set_task_factory(previous)
        raise RuntimeError("rejected task")

    try:
        first = await manager.submit(text, "first")
        await wait_for(lambda: bool(session.paths))
        rejected = None
        if scheduled:
            await manager.sender(Request(f"{API}/rejected"))
        else:
            rejected = await manager.submit(text, "rejected")
        last = await manager.submit(text, "last")
        await wait_for(manager._pending.full)
        loop.set_task_factory(reject_once)
        first.cancel()
        await manager.wait()
        if rejected is not None:
            with pytest.raises(RuntimeError, match="rejected task"):
                await rejected.result()
            assert not manager.error_collector
        else:
            assert manager.error_collector.counts == {"request": 1}
        await last.result()
        assert session.paths == ["first", "last"]
        assert manager._queue._available == 2
        assert not manager._tickets.live
    finally:
        loop.set_task_factory(previous)
        await manager.close()


async def test_one_ticket_across_retries_and_no_slot_held_on_return():
    api = Api()
    session = MemorySession(statuses={"x": [503]})
    manager = _manager(max_pending=1, session_factory=lambda: session, retry_config=RETRIES, concurrent_requests=1)
    manager.start_listening()
    try:
        ticket = await manager.submit(lambda: api.get_text("x"))
        assert_type(ticket, Ticket[str])
        assert assert_type(await ticket.result(), str) == "{}"
        assert not manager._running
        assert not ticket.cancel()
        assert session.tokens == ["token-2", "token-3"]
        assert manager._stats.requests_retried == 1
        assert manager._stats.requests_succeeded == 1
        empty = await manager.submit(lambda: Call(Request(API), parse_nothing))
        assert await empty.result() is None
        await manager.wait()
        assert not manager._tickets.live
    finally:
        await manager.close()


async def test_final_failure_goes_only_to_the_caller():
    session = MemorySession(statuses={"x": [401]})
    manager = _manager(max_pending=1, session_factory=lambda: session)
    manager.start_listening()
    try:
        ticket = await manager.submit(lambda: text("x"))
        with pytest.raises(HTTPException) as error:
            await ticket.result()
        assert error.value.status_code == 401
        assert not ticket.cancel()
        assert not manager.error_collector
        assert manager._stats.requests_failed == 1
        await manager.wait()
    finally:
        await manager.close()


@pytest.mark.parametrize("delay", [0, 60])
async def test_cancel_before_dispatch_returns_admission_slot(delay: int):
    session = MemorySession()
    manager = _manager(max_pending=1, session_factory=lambda: session)
    manager.start_listening()
    try:
        ticket = await manager.submit(lambda: text("x", delay=delay))
        assert ticket.cancel()
        assert not ticket.cancel()
        with pytest.raises(asyncio.CancelledError):
            await ticket.result()
        assert manager._admission_slots.count == 0
        await asyncio.sleep(0)
        assert not manager._queue
        assert not manager._queue.delayed
        other = await manager.submit(lambda: text("y"))
        await other.result()
        await manager.wait()
        assert session.paths == ["y"]
    finally:
        await manager.close()


async def test_cancel_retry_and_paused_peer_without_lifting_group_pause():
    session = PushbackSession(first="60")
    manager = grouped(session, retry=RequestRetryConfig())
    try:
        ticket = await manager.submit(lambda: text("first"))
        session.answer("first")
        await wait_for(lambda: bool(manager._queue.delayed))
        assert manager._queue.delayed.peek().ticket is ticket
        (group,) = manager._rate_limiter_manager._groups.values()
        assert group.paused
        other = await manager.submit(lambda: text("other"))
        await wait_for(lambda: len(group._queue) == 1)
        assert ticket.cancel()
        await asyncio.sleep(0)
        assert not manager._queue.delayed
        assert other.cancel()
        assert group.paused
        await manager.wait()
        assert manager._admission_slots.count == 0
        assert session.paths == ["first"]
    finally:
        await manager.close()


async def test_cancel_waiter_in_flight_preserves_other_call_with_same_request():
    session = PushbackSession(first="60")
    manager = grouped(session, group_concurrency=1)
    call = text("first")
    try:
        ticket = await manager.submit(lambda: call)
        other = await manager.submit(lambda: call)
        waiter = asyncio.create_task(ticket.result())
        await wait_for(lambda: session.paths == ["first"])
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        await other.result()
        await manager.wait()
        assert not ticket.cancel()
        assert session.paths == ["first", "first"]
        assert not manager._tickets.live
    finally:
        await manager.close()


@pytest.mark.parametrize("ceiling", [0, 1])
async def test_cancel_blocked_admission_keeps_group_listening(ceiling: int):
    session = PushbackSession(first="60")
    # Fixed, unpaced groups can fill the FIFO and block on the next put.
    manager = _manager(
        max_pending=4,
        concurrent_requests=1,
        session_factory=lambda: session,
        rate_limit_config=RateLimitConfig(per_group=True, group_concurrency=ceiling),
    )
    manager.start_listening()
    try:
        first = await manager.submit(lambda: text("first"))
        await wait_for(lambda: bool(session.paths))
        (group,) = manager._rate_limiter_manager._groups.values()
        pending = None
        if not ceiling:
            pending = await manager.submit(lambda: text("pending"))
            await wait_for(manager._pending.full)

        blocked = await manager.submit(lambda: text("blocked"))
        if ceiling:
            await wait_for(lambda: len(group._queue) == 1)
            assert group.in_flight == 1
        else:
            await wait_for(lambda: group.in_flight == 3)
        assert blocked.cancel()
        await wait_for(lambda: not group._queue and group.in_flight == (1 if ceiling else 2))
        if pending is not None:
            assert pending.cancel()
        assert group.listening
        assert group.in_flight == 1
        last = await manager.submit(lambda: text("last"))
        assert first.cancel()
        await last.result()
        await manager.wait()
        assert session.paths == ["first", "last"]
        assert group.in_flight == 0
    finally:
        await manager.close()


async def test_cancel_swallowed_by_middleware_prevents_dispatch():
    entered = asyncio.Event()

    async def middleware(handler: RequestHandler, request: Request) -> Response | None:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return await handler(request)

    session = PushbackSession()
    manager = grouped(session, middleware)
    try:
        ticket = await manager.submit(lambda: text("x"))
        await entered.wait()
        assert ticket.cancel()
        await manager.wait()
        assert not session.paths
    finally:
        await manager.close()


async def test_no_response_is_not_a_parsed_none():
    async def middleware(handler: RequestHandler, request: Request) -> None:
        return None

    manager = grouped(PushbackSession(), middleware)
    try:
        ticket = await manager.submit(lambda: text("x"))
        with pytest.raises(RecaderoError, match="without a response"):
            await ticket.result()
    finally:
        await manager.close()


async def test_close_cancels_active_and_delayed_and_rejects_blocked_submission():
    session = PushbackSession(first="60")
    manager = _manager(max_pending=1, session_factory=lambda: session)
    manager.start_listening()
    active = await manager.submit(lambda: text("first"))
    await wait_for(lambda: bool(session.paths))
    delayed = await manager.submit(lambda: text("delayed", delay=60))
    blocked = asyncio.create_task(manager.submit(lambda: text("blocked")))
    await asyncio.sleep(0)
    assert not blocked.done()
    await manager.close()
    with pytest.raises(RecaderoError, match="closed"):
        await blocked
    for ticket in (active, delayed):
        with pytest.raises(asyncio.CancelledError):
            await ticket.result()
    assert not manager._tickets.live
    assert session.paths == ["first"]


async def test_listener_failure_reaches_all_consumers():
    manager = _manager(max_pending=2, rate_limit_config=RateLimitConfig(per_group=True))

    def broken_group(request: Request) -> Never:
        raise ValueError("invalid group")

    manager._rate_limiter_manager._group_by = broken_group
    manager.start_listening()
    try:
        first = await manager.submit(lambda: text("first"))
        other = await manager.submit(lambda: text("other", delay=60))
        for ticket in (first, other):
            with pytest.raises(RecaderoError, match="group_by failed"):
                await ticket.result()
        assert not manager._tickets.live
    finally:
        await manager.close()


async def test_nested_submit_fails_before_waiting_for_a_slot():
    manager = _manager(max_pending=1, session_factory=MemorySession, concurrent_requests=1)
    manager.start_listening()

    async def parse(response: Response) -> str:
        inner = await manager.submit(lambda: text("inner"))
        return await inner.result()

    try:
        outer = await manager.submit(lambda: Call(Request(API), parse))
        with pytest.raises(RecaderoError, match="holding a request slot"):
            await outer.result()
    finally:
        await manager.close()


@pytest.mark.parametrize("handlers", [0, 1])
async def test_fetch_and_schedule_share_priority_and_fifo_order(handlers: int):
    session = MemorySession()
    manager = _manager(
        max_pending=0, session_factory=lambda: session, concurrent_requests=1, concurrent_handlers=handlers
    )
    manager.start_listening()
    try:
        # Admit everything before the listener runs. Both kinds of work are eligible.
        await manager.sender(Request(f"{API}/first"))
        direct = await manager.submit(lambda: text("second"))
        cancelled = await manager.submit(lambda: text("cancelled"))
        await manager.sender(Request(f"{API}/third"))
        urgent = await manager.submit(lambda: Call(Request(f"{API}/urgent", priority=-1), parse_text))
        assert cancelled.cancel()
        await manager.wait()
        assert await urgent.result() == await direct.result() == "{}"
        assert session.paths == ["urgent", "first", "second", "third"]
    finally:
        await manager.close()


async def test_batch_cancellation_preserves_priority_and_order_among_peers():
    session = MemorySession()
    manager = _manager(max_pending=0, session_factory=lambda: session, concurrent_requests=1)
    manager.start_listening()
    try:
        tickets = []
        for i in range(1000):
            call = Call(Request(f"{API}/{i}", priority=i % 3), parse_text)
            tickets.append(await manager.submit(lambda call=call: call))
        for ticket in tickets[5:]:
            assert ticket.cancel()
        await manager.wait()
        assert session.paths == ["0", "3", "1", "4", "2"]
        assert not manager._tickets.live
    finally:
        await manager.close()


async def test_cancel_during_parse_keeps_permit_until_cleanup_finishes():
    started = asyncio.Event()
    cleaning = asyncio.Event()
    finish = asyncio.Event()

    async def parse(response: Response) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await finish.wait()

    session = PushbackSession()
    manager = grouped(session, concurrent_requests=2, group_concurrency=1)
    try:
        first = await manager.submit(lambda: Call(Request(f"{API}/first"), parse))
        await started.wait()
        other = await manager.submit(lambda: text("other"))
        assert first.cancel()
        await cleaning.wait()
        (group,) = manager._rate_limiter_manager._groups.values()
        await wait_for(lambda: group.in_flight == 1 and len(group._queue) == 1)
        assert session.paths == ["first"]
        finish.set()
        await other.result()
        assert session.paths == ["first", "other"]
        assert group.in_flight == 0
    finally:
        finish.set()
        await manager.close()


@pytest.mark.parametrize("change", ["method", "group"])
async def test_rebuild_cannot_change_admitted_method_or_group(change: str):
    session = PushbackSession()
    manager = grouped(session)
    first = Request(API)
    second = Request(API, method="POST") if change == "method" else Request("https://other.test.com/")
    requests = iter((first, second))
    try:
        ticket = await manager.submit(lambda: Call(next(requests), parse_text))
        with pytest.raises(RecaderoError, match="changed"):
            await ticket.result()
        assert not session.paths
    finally:
        await manager.close()


async def test_submission_before_listener_start_creates_no_work():
    manager = _manager(max_pending=1, session_factory=MemorySession)
    try:
        with pytest.raises(RuntimeError, match="not listening"):
            await manager.submit(text, "early")
        assert not manager._tickets.live
        assert not manager._queue
    finally:
        await manager.close()


@pytest.mark.parametrize("per_group", [False, True])
async def test_timeout_from_pending_queue_reaches_caller_and_releases_capacity(
    monkeypatch: pytest.MonkeyPatch, per_group: bool
):
    session = PushbackSession(first="60")
    manager = _manager(
        max_pending=2,
        concurrent_requests=1,
        session_factory=lambda: session,
        rate_limit_config=RateLimitConfig(per_group=per_group),
    )
    manager.start_listening()

    async def timeout(attempt):
        raise TimeoutError("queue unavailable")

    try:
        first = await manager.submit(text, "first")
        await wait_for(lambda: bool(session.paths))
        pending = await manager.submit(text, "pending")
        await wait_for(manager._pending.full)
        with monkeypatch.context() as patch:
            patch.setattr(manager._pending, "put", timeout)
            rejected = await manager.submit(text, "rejected")
            with pytest.raises(TimeoutError if per_group else RecaderoError, match="queue unavailable"):
                await rejected.result()
        assert manager._admission_slots.count == 0
        if per_group:
            assert first.cancel()
            await pending.result()
            assert session.paths == ["first", "pending"]
        else:
            assert first.done
            assert pending.done
    finally:
        await manager.close()


@pytest.mark.parametrize("cancel", ["caller", "group"])
async def test_cancellation_between_group_selection_and_admission(cancel: str):
    session = MemorySession()
    manager = _manager(
        max_pending=1, session_factory=lambda: session, rate_limit_config=RateLimitConfig(per_group=True)
    )
    manager.start_listening()
    try:
        ticket = await manager.submit(text, "selected")
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        (group,) = manager._rate_limiter_manager._groups.values()
        assert group._admitting is not None
        if cancel == "caller":
            assert ticket.cancel()
        else:
            await group.close()
        with pytest.raises(asyncio.CancelledError):
            await ticket.result()
        await wait_for(lambda: not group.active)
        assert not session.paths
        assert manager._admission_slots.count == 0
        assert not manager._tickets.live
    finally:
        await manager.close()


async def test_cancellation_as_fifo_put_completes_leaves_room_for_the_next_request(monkeypatch: pytest.MonkeyPatch):
    session = MemorySession()
    manager = _manager(max_pending=1, session_factory=lambda: session)
    manager.start_listening()
    put = manager._pending.put

    async def cancel_after_put(attempt):
        await put(attempt)
        attempt.ticket.cancel()

    try:
        with monkeypatch.context() as patch:
            patch.setattr(manager._pending, "put", cancel_after_put)
            ticket = await manager.submit(text, "cancelled")
            with pytest.raises(asyncio.CancelledError):
                await ticket.result()
        assert not manager._pending.full()
        assert await manager.fetch(text, "next") == "{}"
        assert session.paths == ["next"]
    finally:
        await manager.close()
