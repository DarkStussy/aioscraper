"""Single-loop rate and concurrency accounting. Admission never awaits."""

import asyncio
import heapq
import time
from contextvars import Context
from dataclasses import dataclass, field
from http import HTTPStatus
from itertools import count

from recadero.limits import Bound, LimitCapacity, LimitConflict, LimitError, RetryAfterTooLong, _positive


@dataclass(frozen=True, slots=True)
class Contract:
    own: frozenset[Bound]
    common: frozenset[Bound]
    keys: frozenset[Bound]

    def __bool__(self):
        return bool(self.keys)


def _normal(value):
    items = value if type(value) is tuple else (value,)
    if any(type(x) is not Bound for x in items):
        raise LimitError("expected .by(key) or a tuple of bound limits")
    return frozenset(items)


def resolve(rule, request):
    own = _normal(request.limit)
    common = frozenset()
    if rule is not None:
        try:
            extra = rule(request)
        except Exception as exc:
            raise LimitError("client rule failed") from exc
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

    def prune(self, now):
        while self.expires and self.expires[0] <= now:
            heapq.heappop(self.expires)


@dataclass(slots=True)
class Lease:
    gate: "Gate"
    contract: Contract
    sent_at: float = 0
    released: bool = False

    def sent(self):
        # The same hook may fire again for a redirect or on context cleanup.
        if self.sent_at or self.released:
            return
        self.sent_at = now = time.monotonic()
        for b in self.contract.keys:
            if b.spec.kind == "parallel":
                continue
            s = self.gate.states[b]
            s.busy -= 1
            s.last = now
            heapq.heappush(s.expires, now + s.interval)
            self.gate.refresh(b, s, now)

    def outcome(self, status, delay):
        self.sent()  # missing trace: response headers, exception or cancellation
        now = time.monotonic()
        long = delay and delay > self.gate.max_retry_after
        for b in self.contract.keys:
            s = self.gate.states[b]
            if b in self.contract.own and (status == HTTPStatus.TOO_MANY_REQUESTS or delay):
                self.gate.unprotect(b)
                s.pause = max(s.pause, now + (delay or 1.0))
                if long:
                    s.reject_until = max(s.reject_until, now + delay)
            spec = b.spec
            if (
                spec.kind == "adaptive"
                and self.sent_at > s.backed_off
                and not (status in (429, 503) and b not in self.contract.own)
            ):
                if (
                    status is None
                    or status == HTTPStatus.TOO_MANY_REQUESTS
                    or status >= HTTPStatus.INTERNAL_SERVER_ERROR
                ):
                    s.interval = min(spec.max_seconds, s.interval * spec.increase_factor)
                    s.successes = 0
                    s.backed_off = now
                    s.pause = max(s.pause, s.last + s.interval)
                elif HTTPStatus.OK <= status < HTTPStatus.BAD_REQUEST:
                    s.successes += 1
                    if s.successes >= spec.success_threshold:
                        s.interval = max(spec.min_seconds, s.interval / spec.decrease_factor)
                        s.successes = 0
                else:
                    s.successes = 0
                s.idle = now + 60
            self.gate.refresh(b, s, now)
        if long:
            raise RetryAfterTooLong(delay, now + delay)

    def release(self):
        if self.released:
            return
        self.released = True
        now = time.monotonic()
        for b in self.contract.keys:
            s = self.gate.states[b]
            s.active -= 1
            if not self.sent_at or b.spec.kind == "parallel":
                s.busy -= 1
            assert 0 <= s.busy <= s.active
            self.gate.refresh(b, s, now)


# Each key orders its direct and scheduled callers independently.
GRACE = 0.15


class Lane:
    """A cancellable queue for one key, ordered by priority until the oldest entry ages."""

    def __init__(self):
        self.items = {}
        self.priority = []
        self.age = []

    def add(self, a, now):
        self.items[a.seq] = (a, now)
        heapq.heappush(self.priority, (a.priority, a.seq))
        heapq.heappush(self.age, (now, a.seq))

    def remove(self, a):
        self.items.pop(a.seq)
        if max(len(self.priority), len(self.age)) > 2 * len(self.items) + 8:
            self.priority = [(x.priority, x.seq) for x, t in self.items.values()]
            self.age = [(t, x.seq) for x, t in self.items.values()]
            heapq.heapify(self.priority)
            heapq.heapify(self.age)

    def head(self, now):
        for heap in (self.priority, self.age):
            while heap[0][1] not in self.items:
                heapq.heappop(heap)
        t, seq = self.age[0]
        if now >= t + GRACE:
            return (0, t, seq), self.items[seq][0]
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
        for t, seq in self._ordered(self.age):
            if t + GRACE > now:
                break
            if seq in self.items:
                yield (0, t, seq), self.items[seq][0]
        for priority, seq in self._ordered(self.priority):
            if seq in self.items and self.items[seq][1] + GRACE > now:
                yield (1, priority, seq), self.items[seq][0]


class Gate:
    """Reserve a whole contract in one event-loop turn, or index it under every key.

    Only affected keys become dirty. The listener examines their heads on demand.
    One deadline heap and timer cover all expiring windows and server pauses.
    """

    def __init__(self, queue, cap, max_retry_after):
        _positive(cap, integer=True)
        self.queue = queue
        self.cap = cap
        self.max_retry_after = max_retry_after
        self.names = {}
        self.states = {}
        self.waiters = {}
        self.lanes = {}
        self.index = {}
        self.targets = {}
        self.dirty = {}
        self.heap = []
        self.turn = count()
        self.timer = None
        self.checks = 0

    def register(self, contract):
        staged = {}
        for b in contract.keys:
            spec = b.spec
            previous = self.names.get(spec.name, staged.setdefault(spec.name, spec))
            if previous != spec:
                raise LimitConflict(f"limit {spec.name!r}: {previous!r} conflicts with {spec!r}")
        self.names.update(staged)

    def resume(self):
        for key, scheduled in self.lanes:
            if scheduled:
                self._notify(key)

    def unprotect(self, b):
        # One pause can invalidate several reservations, but never expand
        # the same shared key into its entire waiter list inside the loop.
        for lane in self.index.get(b, {}).values():
            for seq, (attempt, _) in lane.items.items():
                self.targets.pop(seq, None)
                for key in attempt.contract.keys:
                    if key != b and self._has_competition(key):
                        self._notify(key)

    def _has_competition(self, key):
        return sum(len(lane.items) for lane in self.index[key].values()) > 1

    def _notify(self, b):
        if b in self.index:
            self.dirty[b] = None
            self.queue.wake()

    def _eligible(self, b):
        for scheduled, lane in self.index.get(b, {}).items():
            if not scheduled or self.queue.allows_scheduled:
                yield lane

    def _head(self, b, now):
        return min((lane.head(now) for lane in self._eligible(b)), default=None)

    def refresh(self, b, s, now):
        s.prune(now)
        self._notify(b)
        if b in self.index and (head := self._head(b, now)):
            # An indefinite reservation may now have a finite deadline.
            for peer in head[1].contract.keys:
                if peer != b and self._has_competition(peer):
                    self._notify(peer)
        due = min(
            (t for t in (s.expires[0] if s.expires else 0, s.pause, s.reject_until, s.idle) if t > now), default=0
        )
        if not due and not s.active:
            del self.states[b]
        elif due and (not s.alarm or due < s.alarm):
            s.alarm = due
            heapq.heappush(self.heap, (due, next(self.turn), b))
            self._arm()

    def _arm(self):
        if not self.heap:
            return
        loop = asyncio.get_running_loop()
        when = loop.time() + min(86400, max(0, self.heap[0][0] - time.monotonic()))
        if self.timer:
            if self.timer.when() <= when:
                return
            self.timer.cancel()
        self.timer = loop.call_at(when, self._tick, context=Context())

    def _tick(self):
        self.timer = None
        now = time.monotonic()
        while self.heap and self.heap[0][0] <= now:
            t, _, b = heapq.heappop(self.heap)
            s = self.states.get(b)
            if s and s.alarm == t:
                s.alarm = 0
                self.refresh(b, s, now)
        self._arm()

    def check_pause(self, contract, now):
        blocked = False
        for b in contract.keys:
            s = self.states.get(b)
            if s and s.reject_until > now:
                raise RetryAfterTooLong(s.reject_until - now, s.reject_until)
            if s and s.pause > now:
                blocked = True
        return blocked

    def _due(self, keys, now):
        due = now
        for b in keys:
            s = self.states.get(b)
            if s:
                s.prune(now)
                if s.busy + len(s.expires) >= b.spec.n:
                    if not s.expires:
                        return float("inf")
                    due = max(due, s.expires[0])
        return due

    def _protects(self, key, other, head, now):
        keys = head.contract.keys
        if any(self.states[k].pause > now for k in keys if k in self.states):
            return False
        when = self._due(keys, now)
        if when <= now:
            return True
        if other[0] == 0:
            # Preserve one unit for the oldest caller, never the entire window.
            state = self.states.get(key)
            occupied = state.busy + len(state.expires) if state else 0
            if key.spec.n - occupied > 1:
                return False
            if when == float("inf"):
                # No release time yet. Recheck when another holder writes or releases.
                return True
            target = self.targets.setdefault(head.seq, when)
            cost = GRACE if key.spec.kind == "parallel" else (state.interval if state else key.spec.seconds)
            return now + cost >= target
        return False

    def _capacity(self, keys):
        if len(self.states) + sum(b not in self.states for b in keys) > self.cap:
            raise LimitCapacity(f"max_live_keys={self.cap} reached")

    def _can_enter(self, a, rank, now):
        self.checks += 1
        keys = a.contract.keys
        self._capacity(keys)
        if self.check_pause(a.contract, now):
            return False
        if self._due(keys, now) > now:
            return False
        for b in keys:
            if b in self.index and (leader := self._head(b, now)):
                other, head = leader
                if head is not a and other < rank and self._protects(b, other, head, now):
                    return False
        return True

    def _acquire(self, a):
        keys = a.contract.keys
        lease = Lease(self, a.contract)
        for b in keys:
            s = self.states.get(b)
            if s is None:
                s = self.states[b] = State(interval=b.spec.seconds)
            s.active += 1
            s.busy += 1
        a.lease = lease
        a.permit_release = lease.release

    def park(self, a):
        now = time.monotonic()
        try:
            if self._can_enter(a, (1, a.priority, a.seq), now):
                self._acquire(a)
                return False
        except LimitError as exc:
            a.limit_error = exc
            return False
        scheduled = a.ticket is None
        self.waiters[a.seq] = a
        for key in a.contract.keys:
            lane = self.lanes.get((key, scheduled))
            if lane is None:
                lane = self.lanes[key, scheduled] = Lane()
                self.index.setdefault(key, {})[scheduled] = lane
            lane.add(a, now)
        if a.ticket:
            a.ticket.queued(a, self.withdraw)
        return True

    def withdraw(self, a):
        if self.waiters.pop(a.seq, None) is None:
            return
        self.targets.pop(a.seq, None)
        scheduled = a.ticket is None
        now = time.monotonic()
        for key in a.contract.keys:
            lane = self.lanes[key, scheduled]
            first = lane.head(now)[1] is a
            lane.remove(a)
            if not lane.items:
                del self.lanes[key, scheduled]
                del self.index[key][scheduled]
                if not self.index[key]:
                    del self.index[key]
                    self.dirty.pop(key, None)
            if first:
                self._notify(key)

    def pop(self, before=None):
        while self.dirty:
            key = next(iter(self.dirty))
            del self.dirty[key]
            now = time.monotonic()
            state = self.states.get(key)
            rejecting = state and state.reject_until > now
            if not rejecting and ((state and state.pause > now) or self._due((key,), now) > now):
                continue
            candidates = heapq.merge(*(lane.candidates(now) for lane in self._eligible(key)))
            for rank, a in candidates:
                if a.cancelled:
                    self.withdraw(a)
                    break
                if before is not None and rank > (1, before.priority, before.seq):
                    self._notify(key)
                    return None
                try:
                    if not self._can_enter(a, rank, now):
                        if self._protects(key, rank, a, now):
                            break
                        continue
                    self._acquire(a)
                except LimitError as exc:
                    a.limit_error = exc
                self.withdraw(a)
                return a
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
        ):
            data.clear()
