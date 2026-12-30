"""One token exchange per account identity for overlapping operations on one client."""

import asyncio
from weakref import WeakValueDictionary

from recadero import Client

from ._models import Auth

_flights: WeakValueDictionary[tuple[int, int], "Flight"] = WeakValueDictionary()
# Keep the generation alive even if every waiter is cancelled during renewal.
_running: dict[asyncio.Task[None], "Flight"] = {}


def _finished(task: asyncio.Task[None]) -> None:
    _running.pop(task)
    if not task.cancelled():
        task.exception()  # A cancelled caller may have been the last waiter.


class Flight:
    """Requests built before the exchange ends share its result, including late 401s."""

    def __init__(self) -> None:
        self.task: asyncio.Task[None] | None = None

    async def refresh(self, client: Client, account: Auth) -> None:
        if self.task is None:

            async def start() -> None:
                # Publish before running user code, even under an eager task factory.
                try:
                    await asyncio.sleep(0)
                    await account.renew(client)
                finally:
                    # Later operations may try again even if the previous exchange failed.
                    _flights.pop((id(client), id(account)), None)

            self.task = asyncio.create_task(start())
            _running[self.task] = self
            self.task.add_done_callback(_finished)
        await asyncio.shield(self.task)


def flight(client: Client, account: Auth) -> Flight:
    # No account hashing, equality or weak-reference support is required.
    key = (id(client), id(account))
    current = _flights.get(key)
    if current is None:
        current = _flights[key] = Flight()
    return current
