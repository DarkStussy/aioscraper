import asyncio
import heapq
from collections import OrderedDict
from time import perf_counter
from typing import Callable, Iterator

from recadero.config import SchedulerConfig
from recadero.types.session import Attempt


class AttemptHeap:
    """A cancellable priority queue. Only small ordering keys survive a withdrawal."""

    def __init__(self):
        self._keys: list[tuple[float, int]] = []
        self._items: dict[int, Attempt] = {}

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self) -> Iterator[Attempt]:
        return iter(self._items.values())

    def clear(self):
        self._keys.clear()
        self._items.clear()

    def put(self, attempt: Attempt, *, deadline: float | None = None):
        self._items[attempt.seq] = attempt
        heapq.heappush(self._keys, (attempt.priority if deadline is None else deadline, attempt.seq))
        if attempt.ticket is not None:
            attempt.ticket.queued(attempt, self.discard)

    def discard(self, attempt: Attempt):
        self._items.pop(attempt.seq, None)
        self._compact()

    def _compact(self):
        # A cancelled tail can outlive every earlier item. Check after both pops and
        # withdrawals so even an idle, long-lived queue releases its high-water storage.
        if not self._items:
            self.clear()
        elif len(self._keys) > 2 * len(self._items):
            self._keys = [key for key in self._keys if key[1] in self._items]
            heapq.heapify(self._keys)

    def first_key(self) -> tuple[float, int]:
        while self._keys[0][1] not in self._items:
            heapq.heappop(self._keys)
        return self._keys[0]

    def peek(self) -> Attempt:
        return self._items[self.first_key()[1]]

    def pop(self) -> Attempt:
        while True:
            _, seq = heapq.heappop(self._keys)
            if (attempt := self._items.pop(seq, None)) is not None:
                self._compact()
                return attempt


class PendingQueue:
    """Bounded FIFO with immediate withdrawal, even for an attempt in the middle."""

    def __init__(self, size: int):
        self._items: OrderedDict[int, Attempt] = OrderedDict()
        self._space = asyncio.Semaphore(size)

    def __iter__(self) -> Iterator[Attempt]:
        return iter(self._items.values())

    def full(self) -> bool:
        return self._space.locked()

    def empty(self) -> bool:
        return not self._items

    def qsize(self) -> int:
        return len(self._items)

    async def put(self, attempt: Attempt):
        await self._space.acquire()
        self._items[attempt.seq] = attempt

    def get_nowait(self) -> Attempt:
        _, attempt = self._items.popitem(last=False)
        self._space.release()
        return attempt

    def discard(self, attempt: Attempt):
        if self._items.pop(attempt.seq, None) is not None:
            self._space.release()


class ReadyQueue:
    """Compare two heap heads so a nested fetch can pass blocked handlers.

    Allocate a heap for each kind of work on first use.
    """

    __slots__ = ("_direct", "_scheduled")

    def __init__(self):
        self._direct: AttemptHeap | None = None
        self._scheduled: AttemptHeap | None = None

    def __len__(self) -> int:
        return (len(self._direct) if self._direct else 0) + (len(self._scheduled) if self._scheduled else 0)

    def __iter__(self) -> Iterator[Attempt]:
        for heap in (self._scheduled, self._direct):
            if heap:
                yield from heap

    def discard(self, attempt: Attempt):
        heap = self._scheduled if attempt.ticket is None else self._direct
        if heap:
            heap.discard(attempt)

    def put(self, attempt: Attempt) -> bool:
        if attempt.ticket is None:
            if self._scheduled is None:
                self._scheduled = AttemptHeap()
            heap = self._scheduled
        else:
            if self._direct is None:
                self._direct = AttemptHeap()
            heap = self._direct
        heap.put(attempt)
        return heap.peek() is attempt

    def _select(self, allow_scheduled: bool) -> AttemptHeap | None:
        if allow_scheduled and self._scheduled:
            scheduled = self._scheduled.peek()
            if not self._direct or scheduled < self._direct.peek():
                return self._scheduled
        return self._direct

    def peek(self, *, allow_scheduled: bool) -> Attempt | None:
        heap = self._select(allow_scheduled)
        return heap.peek() if heap else None

    def pop(self, *, allow_scheduled: bool) -> Attempt | None:
        heap = self._select(allow_scheduled)
        return heap.pop() if heap else None

    def clear(self, release: Callable[[Attempt], None]):
        for heap in (self._scheduled, self._direct):
            if heap:
                for attempt in heap:
                    release(attempt)
                heap.clear()


class RequestQueue:
    """One listener, ordered by deadline until ready, then by priority and admission order.

    With separate handlers a full response window blocks scheduled work, but never a fetch.
    Keep the two heads available so a nested fetch need not scan or move the blocked backlog.
    """

    def __init__(self, config: SchedulerConfig, shutdown_check_interval: float):
        self.on_capacity: Callable[[], None] | None = None
        self._interval = shutdown_check_interval
        self._changed = asyncio.Event()
        self.delayed = AttemptHeap()
        self._ready = ReadyQueue()
        # Allow one extra network batch to finish behind the handlers.
        self._available = (
            config.concurrent_handlers + config.concurrent_requests if config.concurrent_handlers else None
        )

    def __len__(self) -> int:
        return len(self.delayed) + len(self._ready)

    def put(self, attempt: Attempt, *, deadline: float | None = None):
        if deadline is not None:
            self.delayed.put(attempt, deadline=deadline)
            first = self.delayed.peek() is attempt
        else:
            first = self._ready.put(attempt)
        if first:
            self._changed.set()

    @property
    def allows_scheduled(self) -> bool:
        return self._available != 0

    def wake(self):
        self._changed.set()

    def _promote(self):
        now = perf_counter()
        while self.delayed and self.delayed.first_key()[0] <= now:
            attempt = self.delayed.pop()
            if not attempt.cancelled:
                self.put(attempt)

    def take_matching(self, binding) -> list[Attempt]:
        self._promote()
        matches = [a for a in self._ready if a.contract and binding in a.contract.keys]
        for attempt in matches:
            self._ready.discard(attempt)
        return matches

    def peek_ready(self) -> Attempt | None:
        self._promote()
        return self._ready.peek(allow_scheduled=self._available != 0)

    def pop_ready(self) -> Attempt | None:
        self._promote()
        return self._ready.pop(allow_scheduled=self._available != 0)

    def reserve(self, attempt: Attempt) -> bool:
        """Reserve a handler slot without blocking a limit permit."""
        if self._available is None or attempt.ticket is not None:
            return True
        if self._available:
            self._available -= 1
            return True

        return False

    def release(self):
        if self._available is not None:
            self._available += 1
            if self._available == 1 and self.on_capacity is not None:
                self.on_capacity()
            if self._available == 1 and self._ready:
                self._changed.set()

    def next_timeout(self) -> float:
        if not self.delayed:
            return self._interval
        return max(0.0, min(self.delayed.first_key()[0] - perf_counter(), self._interval))

    async def wait(self):
        # The single listener goes straight from pop_ready() to here without yielding.
        self._changed.clear()
        try:
            async with asyncio.timeout(self.next_timeout()):
                await self._changed.wait()
        except TimeoutError:
            pass

    def clear(self, release: Callable[[Attempt], None]):
        self._ready.clear(release)
        for attempt in self.delayed:
            release(attempt)
        self.delayed.clear()
