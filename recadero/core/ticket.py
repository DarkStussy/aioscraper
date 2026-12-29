import asyncio
from contextvars import copy_context
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Generic, TypeVar

from recadero.exceptions import RecaderoError
from recadero.types import Call
from recadero.types.session import Attempt

T = TypeVar("T")


@dataclass(slots=True)
class _Failure:
    error: BaseException


class Tickets:
    """Track callers independently of which queue or worker owns their current attempt."""

    def __init__(self, release: Callable[[Attempt], None]):
        self.release = release
        self.live: set[Ticket[Any]] = set()

    def close(self, error: BaseException | None = None):
        for ticket in tuple(self.live):
            if error is None:
                ticket.abandon()
            else:
                # Raising one exception in many tasks would chain their tracebacks together.
                failure = RecaderoError(str(error))
                failure.__cause__ = error
                ticket.abort(failure)


class Ticket(Generic[T]):
    """One consumer and one cancellation target across all attempts of a submitted call."""

    def __init__(self, build: Callable[[], Call[T]], owner: Tickets):
        # Attempts are launched by shared workers. Keep the caller's context across retries.
        self.context = copy_context()
        self.build = build
        self._owner: Tickets | None = owner
        self._future: asyncio.Future[T | _Failure] = asyncio.get_running_loop().create_future()
        self._attempt: Attempt | None = None
        self.method: str | None = None
        self._withdraw: Callable[[Attempt], None] | None = None
        self._interrupt: Callable[[], object] | None = None

    @property
    def done(self) -> bool:
        return self._future.done()

    async def result(self) -> T:
        try:
            # A single caller owns this future. Task.cancel() marks it synchronously,
            # before an already scheduled HTTP task can run its first step.
            outcome = await self._future
        except asyncio.CancelledError:
            self.cancel()
            raise

        if isinstance(outcome, _Failure):
            raise outcome.error

        return outcome

    def finish(self, value: T):
        if not self.done:
            self._future.set_result(value)
            self._detach()

    def fail(self, exc: BaseException):
        if not self.done:
            # Store a value even if the consumer disappears just as the failure arrives.
            self._future.set_result(_Failure(exc))
            self._detach()

    def _detach(self):
        if self._owner is not None:
            if self._attempt is not None:
                self._owner.release(self._attempt)
            self._owner.live.discard(self)
        self._owner = self._interrupt = self._attempt = self._withdraw = None

    def abandon(self):
        # The manager drops all queues and cancels the tasks during shutdown.
        self._future.cancel()
        self._detach()

    def abort(self, error: BaseException):
        if not self.done:
            self._future.set_result(_Failure(error))
        self._stop_work()

    def cancel(self) -> bool:
        if self._owner is None:
            return False
        self._future.cancel()
        self._stop_work()
        return True

    def _stop_work(self):
        if self._withdraw is not None and self._attempt is not None:
            self._withdraw(self._attempt)
            self._attempt.release_permit()
        if self._interrupt is not None:
            self._interrupt()
        self._detach()

    def queued(self, attempt: Attempt, withdraw: Callable[[Attempt], None]):
        self._attempt = attempt
        self._withdraw = withdraw
        self._interrupt = None

    async def wait_for(self, admission: Awaitable[Any]) -> bool:
        """Interrupt just this blocked put/acquire, leaving the shared worker alive."""
        self._withdraw = None
        try:
            async with asyncio.timeout(None) as timer:
                self._interrupt = lambda: timer.reschedule(0)
                await admission
        except TimeoutError:
            if not timer.expired():
                raise
            return False
        finally:
            self._interrupt = None

        return True

    def running(self, interrupt: Callable[[], None]):
        self._withdraw = None
        self._interrupt = interrupt
