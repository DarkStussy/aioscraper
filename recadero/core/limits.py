"""Single-loop rate and concurrency accounting. Admission never awaits.

Use perf_counter for deadlines and elapsed time. On Windows before Python
3.13 monotonic may advance in 15.6 ms steps. The event loop only wakes
the gate, which always rechecks the deadline on the precise clock.
"""

from __future__ import annotations

import asyncio
import heapq
import inspect
import time
from contextvars import Context
from dataclasses import dataclass, field
from http import HTTPStatus
from itertools import count
from typing import TYPE_CHECKING, Callable

from recadero.limits import Bound, Limit, LimitCapacity, LimitConflict, LimitError, RetryAfterTooLong, Rule, _positive

if TYPE_CHECKING:
    from recadero.types.session import Attempt, Request


@dataclass(frozen=True, slots=True)
class Contract:
    own: frozenset[Bound]
    common: frozenset[Bound]
    keys: frozenset[Bound]

    def __bool__(self) -> bool:
        return bool(self.keys)


def _normal(value) -> frozenset[Bound]:
    items = value if type(value) is tuple else (value,)
    if any(type(x) is not Bound for x in items):
        raise LimitError("expected .by(key) or a tuple of bound limits")
    return frozenset(items)


def resolve(rule: Rule | None, request: Request) -> Contract:
    original = request.limit
    own = _normal(original)
    common: frozenset[Bound] = frozenset()
    if rule is not None:
        try:
            extra = rule(request)
        except Exception as exc:
            raise LimitError("client rule failed") from exc
        if inspect.iscoroutine(extra):
            extra.close()
            raise LimitError("client rule must be synchronous")
        if request.limit is not original:
            raise LimitError("client rule changed Request.limit")
        common = _normal(extra)
    return Contract(own, common, own | common)


@dataclass(slots=True)
class State:
    busy: int = 0  # unsent reservations, or open parallel permits
    active: int = 0  # retain state for feedback even after the period expires
    pause: float = 0
    reject_until: float = 0
    expires: list[float] = field(default_factory=list)
    interval: float = 0
    last: float = 0
    successes: int = 0
    backed_off: float = 0
    idle: float = 0
    alarm: float = 0

    def prune(self, now: float):
        while self.expires and self.expires[0] <= now:
            heapq.heappop(self.expires)


@dataclass(slots=True)
class Lease:
    gate: Gate
    contract: Contract
    sent_at: float = 0
    released: bool = False

    def sent(self):
        # The same hook may fire again for a redirect or on context cleanup.
        if self.sent_at or self.released:
            return
        self.sent_at = now = time.perf_counter()
        for binding in self.contract.keys:
            if binding.spec.kind == "parallel":
                continue
            state = self.gate.states[binding]
            state.busy -= 1
            state.last = now
            heapq.heappush(state.expires, now + state.interval)
            self.gate.refresh(binding, state, now)

    def outcome(self, status: int | None, delay: float | None):
        self.sent()  # missing trace: response headers, exception or cancellation
        now = time.perf_counter()
        rejection = RetryAfterTooLong.if_excessive(delay, self.gate.max_retry_after, now)
        for binding in self.contract.keys:
            state = self.gate.states[binding]
            if binding in self.contract.own and (status == HTTPStatus.TOO_MANY_REQUESTS or delay):
                state.pause = max(state.pause, now + (delay or 1.0))
                self.gate.unprotect(binding, state.pause)
                if rejection is not None:
                    state.reject_until = max(state.reject_until, rejection.until)
                    if self.gate.on_rejection is not None:
                        self.gate.on_rejection(binding, state.reject_until)
            spec = binding.spec
            if (
                spec.kind == "adaptive"
                and self.sent_at > state.backed_off
                and not (status in (429, 503) and binding not in self.contract.own)
            ):
                if (
                    status is None
                    or status == HTTPStatus.TOO_MANY_REQUESTS
                    or status >= HTTPStatus.INTERNAL_SERVER_ERROR
                ):
                    state.interval = min(spec.max_seconds, state.interval * spec.increase_factor)
                    state.successes = 0
                    state.backed_off = now
                    state.pause = max(state.pause, state.last + state.interval)
                elif HTTPStatus.OK <= status < HTTPStatus.BAD_REQUEST:
                    state.successes += 1
                    if state.successes >= spec.success_threshold:
                        state.interval = max(spec.min_seconds, state.interval / spec.decrease_factor)
                        state.successes = 0
                else:
                    state.successes = 0
                state.idle = now + 60
            self.gate.refresh(binding, state, now)
        if rejection is not None:
            raise rejection

    def release(self):
        if self.released:
            return
        self.released = True
        now = time.perf_counter()
        for binding in self.contract.keys:
            state = self.gate.states[binding]
            state.active -= 1
            if not self.sent_at or binding.spec.kind == "parallel":
                state.busy -= 1
            assert 0 <= state.busy <= state.active
            self.gate.refresh(binding, state, now)


# Each key orders its direct and scheduled callers independently.
GRACE = 0.15


class Lane:
    """A cancellable queue for one key, ordered by priority until the oldest entry ages."""

    def __init__(self):
        self.items: dict[int, tuple[Attempt, float]] = {}
        self.priority: list[tuple[float, int]] = []
        self.age: list[tuple[float, int, int]] = []

    def add(self, attempt, now):
        self.items[attempt.seq] = (attempt, now)
        heapq.heappush(self.priority, (attempt.priority, attempt.seq))
        heapq.heappush(self.age, (now, attempt.priority, attempt.seq))

    def postpone(self, attempt, until):
        # A later pause supersedes the old timestamp. Leave its heap entry
        # for lazy removal so a shared lane needs no rebuild per waiter.
        if self.items[attempt.seq][1] < until:
            self.items[attempt.seq] = (attempt, until)
            heapq.heappush(self.age, (until, attempt.priority, attempt.seq))
            self._compact()

    def remove(self, attempt):
        self.items.pop(attempt.seq)
        self._compact()

    def _compact(self):
        if max(len(self.priority), len(self.age)) > 2 * len(self.items) + 8:
            self.priority = [(x.priority, x.seq) for x, t in self.items.values()]
            self.age = [(t, x.priority, x.seq) for x, t in self.items.values()]
            heapq.heapify(self.priority)
            heapq.heapify(self.age)

    def head(self, now):
        while self.priority[0][1] not in self.items:
            heapq.heappop(self.priority)
        while True:
            t, p, seq = self.age[0]
            if seq in self.items and self.items[seq][1] == t:
                break
            heapq.heappop(self.age)
        if now >= t + GRACE:
            return (0, t, p, seq), self.items[seq][0]
        p, seq = self.priority[0]
        return (1, p, seq), self.items[seq][0]

    @staticmethod
    def _ordered(heap):
        # Walk a prefix in rank order, leaving the heap intact on an early return.
        if not heap:
            return
        fringe = [(heap[0], 0)]
        while fringe:
            item, pos = heapq.heappop(fringe)
            yield item
            for child in (2 * pos + 1, 2 * pos + 2):
                if child < len(heap):
                    heapq.heappush(fringe, (heap[child], child))

    def candidates(self, now):
        for t, priority, seq in self._ordered(self.age):
            if t + GRACE > now:
                break
            if seq in self.items and self.items[seq][1] == t:
                yield (0, t, priority, seq), self.items[seq][0]
        for priority, seq in self._ordered(self.priority):
            if seq in self.items and self.items[seq][1] + GRACE > now:
                yield (1, priority, seq), self.items[seq][0]


class Gate:
    """Reserve a whole contract in one event-loop turn, or index it under every key.

    Only affected keys become dirty. The listener examines their heads on demand.
    One deadline heap and timer cover all expiring windows and server pauses.
    """

    def __init__(self, queue, cap: int, max_retry_after: float):
        _positive(cap, integer=True)
        self.queue = queue
        self.cap = cap
        self.max_retry_after = max_retry_after
        self.names: dict[str, Limit] = {}
        self.states: dict[Bound, State] = {}
        self.waiters: dict[int, Attempt] = {}
        self.lanes: dict[tuple[Bound, bool], Lane] = {}
        self.index: dict[Bound, dict[bool, Lane]] = {}
        self.targets: dict[int, float] = {}
        self.on_rejection: Callable[[Bound, float], None] | None = None
        self.deferred: set[Bound] = set()
        # A waiter can protect A while waiting for B, even behind B's head.
        # Index only protections which actually turned away a competitor.
        self.dependencies: dict[Bound, dict[int, set[Bound]]] = {}
        self.dirty: dict[Bound, None] = {}
        self.heap: list[tuple[float, int, Bound]] = []
        self.turn = count()
        self.timer: asyncio.TimerHandle | None = None
        self.checks = 0

    def register(self, contract: Contract):
        staged = {}
        for binding in contract.keys:
            spec = binding.spec
            previous = self.names.get(spec.name, staged.setdefault(spec.name, spec))
            if previous != spec:
                raise LimitConflict(f"limit {spec.name!r}: {previous!r} conflicts with {spec!r}")
        self.names.update(staged)

    def resume(self):
        for key in self.deferred:
            self._notify(key)
        self.deferred.clear()

    def unprotect(self, binding, until):
        # Existing waiters and attempts held back in the FIFO resume ageing
        # together. Keep each attempt's rank identical across all its keys.
        for scheduled, lane in self.index.get(binding, {}).items():
            for seq, (attempt, _) in lane.items.items():
                self.targets.pop(seq, None)
                assert attempt.contract
                for key in attempt.contract.keys:
                    self.lanes[key, scheduled].postpone(attempt, until)
                    if key != binding and self._has_competition(key):
                        self._notify(key)

    def _has_competition(self, key):
        return sum(len(lane.items) for lane in self.index[key].values()) > 1

    def _notify(self, binding):
        if binding in self.index:
            self.dirty[binding] = None
            self.queue.wake()

    def _eligible(self, binding):
        for scheduled, lane in self.index.get(binding, {}).items():
            if not scheduled or self.queue.allows_scheduled:
                yield lane

    def _head(self, binding, now):
        return min((lane.head(now) for lane in self._eligible(binding)), default=None)

    def refresh(self, binding: Bound, state: State, now: float):
        state.prune(now)
        self._notify(binding)
        for peers in self.dependencies.pop(binding, {}).values():
            for peer in peers:
                self._notify(peer)
        due = min(
            (
                t
                for t in (state.expires[0] if state.expires else 0, state.pause, state.reject_until, state.idle)
                if t > now
            ),
            default=0,
        )
        if not due and not state.active:
            del self.states[binding]
        elif due and (not state.alarm or due < state.alarm):
            state.alarm = due
            heapq.heappush(self.heap, (due, next(self.turn), binding))
            self._arm()

    def _arm(self):
        if not self.heap:
            return
        loop = asyncio.get_running_loop()
        when = loop.time() + min(86400, max(0, self.heap[0][0] - time.perf_counter()))
        if self.timer:
            if self.timer.when() <= when:
                return
            self.timer.cancel()
        self.timer = loop.call_at(when, self._tick, context=Context())

    def _tick(self):
        self.timer = None
        self._expire(time.perf_counter())
        self._arm()

    def _expire(self, now: float):
        while self.heap and self.heap[0][0] <= now:
            t, _, binding = heapq.heappop(self.heap)
            state = self.states.get(binding)
            if state and state.alarm == t:
                state.alarm = 0
                self.refresh(binding, state, now)

    def check_pause(self, contract: Contract, now: float) -> bool:
        blocked = False
        for binding in contract.keys:
            state = self.states.get(binding)
            if state and state.reject_until > now:
                raise RetryAfterTooLong(state.reject_until - now, state.reject_until)
            if state and state.pause > now:
                blocked = True
        return blocked

    def _due(self, keys, now: float) -> float:
        due = now
        for binding in keys:
            state = self.states.get(binding)
            if state:
                state.prune(now)
                if state.busy + len(state.expires) >= binding.spec.n:
                    if not state.expires:
                        return float("inf")
                    due = max(due, state.expires[0])
        return due

    def _protects(self, key, other, head, now):
        keys = head.contract.keys
        if any(self.states[k].pause > now for k in keys if k in self.states):
            return False
        # Even a transitively blocked head can only claim the last place.
        state = self.states.get(key)
        occupied = state.busy + len(state.expires) if state else 0
        if key.spec.n - occupied > 1:
            return False
        when = self._due(keys, now)
        if when > now:
            if other[0] != 0:
                return False
            if when != float("inf"):
                target = self.targets.setdefault(head.seq, when)
                cost = GRACE if key.spec.kind == "parallel" else (state.interval if state else key.spec.seconds)
                if now + cost < target:
                    return False
        for source in keys:
            if source != key:
                self.dependencies.setdefault(source, {}).setdefault(head.seq, set()).add(key)
        return True

    def _capacity(self, keys, now):
        if len(self.states) + len(keys) <= self.cap:
            return
        # The listener can reach admission before an overdue timer callback.
        self._expire(now)
        if len(self.states) + sum(binding not in self.states for binding in keys) > self.cap:
            raise LimitCapacity(f"max_live_keys={self.cap} reached")

    def _can_enter(self, attempt: Attempt, rank, now: float) -> bool:
        assert attempt.contract
        self.checks += 1
        keys = attempt.contract.keys
        self._capacity(keys, now)
        if self.check_pause(attempt.contract, now):
            return False
        if self._due(keys, now) > now:
            return False
        for binding in keys:
            if binding in self.index and (leader := self._head(binding, now)):
                other, head = leader
                if head is not attempt and other < rank and self._protects(binding, other, head, now):
                    return False
        return True

    def _acquire(self, attempt: Attempt):
        assert attempt.contract
        keys = attempt.contract.keys
        lease = Lease(self, attempt.contract)
        for binding in keys:
            state = self.states.get(binding)
            if state is None:
                state = self.states[binding] = State(interval=binding.spec.seconds)
            state.active += 1
            state.busy += 1
        attempt.lease = lease

    def park(self, attempt: Attempt) -> bool:
        """Return True only when queued. Otherwise the attempt owns a lease or an error."""
        assert attempt.contract
        now = time.perf_counter()
        try:
            if self._can_enter(attempt, (1, attempt.priority, attempt.seq), now):
                self._acquire(attempt)
                return False
        except LimitError as exc:
            attempt.limit_error = exc
            return False
        scheduled = attempt.ticket is None
        # A server pause can send several pending attempts back in a different
        # order. Give them the same starting time for priority ageing.
        waiting_since = max(
            (self.states[binding].pause for binding in attempt.contract.keys if binding in self.states),
            default=0,
        )
        self.waiters[attempt.seq] = attempt
        for key in attempt.contract.keys:
            lane = self.lanes.get((key, scheduled))
            if lane is None:
                lane = self.lanes[key, scheduled] = Lane()
                self.index.setdefault(key, {})[scheduled] = lane
            lane.add(attempt, max(now, waiting_since))
        if attempt.ticket:
            attempt.ticket.queued(attempt, self.withdraw)
        return True

    def take_waiting(self, binding: Bound) -> list[Attempt]:
        """Remove both kinds of waiters before publishing a refusal."""
        waiting = [a for lane in self.index.get(binding, {}).values() for a, _ in lane.items.values()]
        for attempt in waiting:
            self.withdraw(attempt)
        return waiting

    def withdraw(self, attempt: Attempt):
        if self.waiters.pop(attempt.seq, None) is None:
            return
        self.targets.pop(attempt.seq, None)
        assert attempt.contract
        scheduled = attempt.ticket is None
        now = time.perf_counter()
        for key in attempt.contract.keys:
            if dependencies := self.dependencies.get(key):
                dependencies.pop(attempt.seq, None)
                if not dependencies:
                    del self.dependencies[key]
            lane = self.lanes[key, scheduled]
            first = lane.head(now)[1] is attempt
            lane.remove(attempt)
            if not lane.items:
                del self.lanes[key, scheduled]
                if scheduled:
                    self.deferred.discard(key)
                del self.index[key][scheduled]
                if not self.index[key]:
                    del self.index[key]
                    self.dirty.pop(key, None)
            if first:
                self._notify(key)

    def pop(self, before: Attempt | None = None) -> Attempt | None:
        while self.dirty:
            key = next(iter(self.dirty))
            del self.dirty[key]
            now = time.perf_counter()
            state = self.states.get(key)
            rejecting = state and state.reject_until > now
            if not rejecting and ((state and state.pause > now) or self._due((key,), now) > now):
                continue
            if not self.queue.allows_scheduled and True in self.index[key]:
                self.deferred.add(key)
            candidates = heapq.merge(*(lane.candidates(now) for lane in self._eligible(key)))
            for rank, attempt in candidates:
                if attempt.cancelled:
                    self.withdraw(attempt)
                    break
                if before is not None and rank > (1, before.priority, before.seq):
                    self._notify(key)
                    return None
                try:
                    if not self._can_enter(attempt, rank, now):
                        if self._protects(key, rank, attempt, now):
                            break
                        continue
                    self._acquire(attempt)
                except LimitError as exc:
                    attempt.limit_error = exc
                self.withdraw(attempt)
                return attempt
        return None

    def close(self):
        if self.timer:
            self.timer.cancel()
        for data in (
            self.heap,
            self.waiters,
            self.names,
            self.states,
            self.index,
            self.dirty,
            self.lanes,
            self.targets,
            self.deferred,
            self.dependencies,
        ):
            data.clear()
