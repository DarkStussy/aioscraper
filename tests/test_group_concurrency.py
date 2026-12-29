import asyncio
import gc
import warnings

import pytest

from recadero.config import RequestRetryConfig, SchedulerConfig
from recadero.core.request_manager import RequestManager
from recadero.core.session import BaseRequestContextManager, BaseSession
from recadero.core.stats import RunStats
from recadero.exceptions import TransportTimeout
from recadero.limits import Limit
from recadero.types import Request, Response
from tests.helpers import wait_and_settle, wait_for
from tests.manager import by_host, make_manager
from tests.mocks import make_response


class _FlakyRequestContextManager(BaseRequestContextManager):
    def __init__(self, request: Request, seen: set[str]):
        super().__init__(request)
        self._seen = seen

    async def __aenter__(self) -> Response:
        if self._request.url not in self._seen:
            self._seen.add(self._request.url)
            raise TransportTimeout(self._request.url, self._request.method, "timed out")

        return make_response(url=self._request.url, method=self._request.method, headers={})


class FlakySession(BaseSession):
    "Fails every URL once with a retryable transport error, then serves it."

    def __init__(self):
        self.attempts = 0
        self._seen: set[str] = set()

    def make_request(self, request: Request) -> BaseRequestContextManager:
        self.attempts += 1
        return _FlakyRequestContextManager(request, self._seen)

    async def _close_client(self): ...


class _GatedRequestContextManager(BaseRequestContextManager):
    def __init__(self, request: Request, gate: asyncio.Event, started: list[Request]):
        super().__init__(request)
        self._gate = gate
        self._started = started

    async def __aenter__(self) -> Response:
        self._started.append(self._request)
        await self._gate.wait()
        return make_response(url=self._request.url, method=self._request.method, headers={})


class GatedSession(BaseSession):
    "Holds each request open until the test lets it through, so a group can be pinned at its ceiling."

    def __init__(self):
        self.in_flight: list[Request] = []
        self._gates: list[asyncio.Event] = []
        self._open = False

    def make_request(self, request: Request) -> BaseRequestContextManager:
        gate = asyncio.Event()
        if self._open:
            gate.set()

        self._gates.append(gate)
        return _GatedRequestContextManager(request, gate, self.in_flight)

    def release_all(self):
        self._open = True
        for gate in self._gates:
            gate.set()

    def release_next(self):
        "Let the oldest request still being held finish, and no other."
        for gate in self._gates:
            if not gate.is_set():
                gate.set()
                return

    async def _close_client(self): ...


def _manager(session: GatedSession, *, ceiling: int, concurrent_requests: int = 64) -> RequestManager:
    return make_manager(
        scheduler_config=SchedulerConfig(concurrent_requests=concurrent_requests),
        rule=by_host(Limit.concurrent("test", max_in_flight=ceiling or 64)),
        sessionmaker=lambda: session,
    )


async def test_group_never_exceeds_its_ceiling():
    """A capped group must not hold more scheduler slots than its ceiling."""
    session = GatedSession()
    manager = _manager(session, ceiling=3)
    manager.start_listening()

    for i in range(10):
        await manager.sender(Request(url=f"https://api.test.com/{i}"))

    await wait_and_settle(lambda: len(session.in_flight) == 3)

    session.release_all()
    await manager.wait()
    assert len(session.in_flight) == 10

    await manager.close()


async def test_a_capped_group_does_not_starve_another():
    """The bug the ceiling exists for: a saturated group must leave slots for everyone else."""
    session = GatedSession()
    manager = make_manager(
        scheduler_config=SchedulerConfig(concurrent_requests=4),
        rule=by_host(Limit.concurrent("test", max_in_flight=2)),
        sessionmaker=lambda: session,
    )
    manager.start_listening()

    for i in range(10):
        await manager.sender(Request(url=f"https://slow.test.com/{i}"))

    await wait_and_settle(lambda: len(session.in_flight) == 2)
    await manager.sender(Request(url="https://fast.test.com/1"))
    await wait_for(lambda: any("fast" in request.url for request in session.in_flight))

    hosts = [Request(url=request.url).url.split("/")[2] for request in session.in_flight]
    assert hosts.count("slow.test.com") == 2
    assert "fast.test.com" in hosts

    session.release_all()
    await manager.wait()
    await manager.close()


async def test_a_group_holding_an_unqueued_attempt_counts_as_active():
    """A running attempt keeps the listener alive after the last waiter leaves."""
    session = GatedSession()
    manager = _manager(session, ceiling=1)
    manager.start_listening()

    for i in range(2):
        await manager.sender(Request(url=f"https://api.test.com/{i}"))

    await wait_and_settle(lambda: len(session.in_flight) == 1)

    listener = asyncio.ensure_future(manager.wait())

    session.release_next()
    await wait_and_settle(lambda: len(session.in_flight) == 2)

    assert not listener.done(), "the run completed with a request still to send"
    assert len(session.in_flight) == 2

    assert not manager._gate.waiters
    assert sum(state.active for state in manager._gate.states.values()) == 1

    session.release_all()
    await asyncio.wait_for(listener, timeout=2.0)

    await manager.close()


async def test_shutdown_while_a_group_is_saturated():
    """Closing a saturated group drops the backlog without waiting for a permit."""
    session = GatedSession()
    manager = _manager(session, ceiling=1)
    manager.start_listening()

    for i in range(5):
        await manager.sender(Request(url=f"https://api.test.com/{i}"))

    await wait_for(lambda: len(session.in_flight) == 1)

    await asyncio.wait_for(manager.close(), timeout=2.0)


async def test_independent_ceilings_from_rule():
    """Each group is held to the ceiling its own policy named."""
    session = GatedSession()
    manager = make_manager(
        scheduler_config=SchedulerConfig(concurrent_requests=64),
        sessionmaker=lambda: session,
        rule=lambda r: (
            Limit.concurrent("wide", max_in_flight=3).by(1)
            if "wide" in r.url
            else Limit.concurrent("narrow", max_in_flight=1).by(1)
        ),
    )
    manager.start_listening()

    for i in range(5):
        await manager.sender(Request(url=f"https://api.test.com/wide/{i}"))
        await manager.sender(Request(url=f"https://api.test.com/narrow/{i}"))

    def dispatched(group: str) -> list[Request]:
        return [request for request in session.in_flight if group in request.url]

    await wait_and_settle(lambda: len(dispatched("wide")) == 3 and len(dispatched("narrow")) == 1)

    session.release_all()
    await manager.wait()
    await manager.close()


@pytest.mark.parametrize("ceiling", [0, 2])
async def test_retries_do_not_leak_permits(ceiling: int):
    """A retried attempt gives its permit back and the group keeps making progress."""
    session = FlakySession()
    stats = RunStats()
    manager = make_manager(
        scheduler_config=SchedulerConfig(concurrent_requests=64),
        rule=by_host(Limit.concurrent("test", max_in_flight=ceiling or 64)),
        retry_config=RequestRetryConfig(attempts=2, base_delay=0.001, max_delay=0.01),
        sessionmaker=lambda: session,
        stats=stats,
    )
    manager.start_listening()

    for i in range(6):
        await manager.sender(Request(url=f"https://api.test.com/{i}"))

    await asyncio.wait_for(manager.wait(), timeout=5.0)

    assert stats.requests_retried == 6
    assert stats.requests_succeeded == 6
    assert session.attempts == 12

    assert not manager._gate.states

    await manager.close()


@pytest.mark.parametrize("paced", [True, False])
async def test_close_gives_back_every_permit(paced: bool):
    session = GatedSession()
    quota = Limit.concurrent("test", max_in_flight=3).by(1)
    limits = (quota, Limit.every("paced", seconds=10).by(1)) if paced else (quota,)
    manager = make_manager(
        scheduler_config=SchedulerConfig(concurrent_requests=1, pending_requests=1),
        rule=lambda _: limits,
        sessionmaker=lambda: session,
    )
    manager.start_listening()

    for i in range(5):
        await manager.sender(Request(url=f"https://api.test.com/{i}"))

    await wait_and_settle(
        lambda: quota in manager._gate.states and manager._gate.states[quota].active == (1 if paced else 3)
    )
    group = manager._gate.states[quota]
    assert len(manager._queue) + len(manager._gate.waiters) == 5 - group.active

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await manager.close()
        gc.collect()

    assert group.busy == 0
    assert not group.active
    unawaited = [str(warning.message) for warning in caught if "never awaited" in str(warning.message)]
    assert unawaited == []


async def test_close_frees_a_group_stuck_at_its_ceiling():
    """Closing a saturated group clears its queue and releases its permits."""
    session = GatedSession()
    manager = _manager(session, ceiling=1)
    manager.start_listening()

    for i in range(4):
        await manager.sender(Request(url=f"https://api.test.com/{i}"))

    await wait_and_settle(lambda: len(manager._gate.waiters) == 3)
    (group,) = manager._gate.states.values()
    assert group.active == 1

    await asyncio.wait_for(manager.close(), timeout=2.0)

    assert group.busy == 0
    assert not group.active


@pytest.mark.parametrize("handlers", [0, 5])
async def test_close_returns_handler_and_admission_capacity_across_hosts(handlers: int):
    session = GatedSession()
    manager = make_manager(
        scheduler_config=SchedulerConfig(
            concurrent_requests=1, pending_requests=1, ready_queue_max_size=50, concurrent_handlers=handlers
        ),
        rule=by_host(Limit.concurrent("test", max_in_flight=1)),
        sessionmaker=lambda: session,
    )
    manager.start_listening()
    for i in range(50):
        await manager.sender(Request(f"https://h{i}.example.com/item"))
    await wait_and_settle(lambda: len(manager._gate.states) == 3)
    states = list(manager._gate.states.values())
    await manager.close()
    assert all(not state.active for state in states)
    assert manager._pending.empty()
    assert manager._admission_slots.count == 0
    if handlers:
        assert manager._queue._available == handlers + 1
    assert len(session.in_flight) == 1
