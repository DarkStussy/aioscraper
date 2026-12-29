Awaiting endpoints
==================

Use one :class:`Client <recadero.core.client.Client>` for the lifetime of a
worker or an async service. Every task using that client shares its session,
rate limits and concurrency budget. ``client.fetch(...)`` returns a coroutine
that you can await directly or pass to ``asyncio.create_task``. Awaiting it
gives you the value parsed by the :doc:`endpoint <endpoints>` or raises the
final exception in the calling task.

On Python 3.12 and later, ``inspect.iscoroutinefunction`` recognizes both
``client.fetch`` and the :ref:`injected fetch <entrypoint-fetch>`. On Python
3.11 it returns ``False`` for both. You can await either on all supported versions.

The `FastAPI example <https://github.com/darkstussy/recadero/blob/main/examples/web_client.py>`_
opens the client in the service's lifespan. Each worker process has its own limits.

Paginate by account
-------------------

Here each account has its own quota. One task fetches its pages in order.
A 401 stops that task while the others continue.

.. code-block:: python

   import asyncio

   from recadero import Call, Client, Limit, Request, Response, each
   from recadero.exceptions import HTTPException

   pages = Limit.every("pages", seconds=0.1)
   accounts = Limit.concurrent("accounts", max_in_flight=1)


   async def parse_ids(response: Response) -> list[int]:
       return [int(item["id"]) for item in await response.json()]


   def list_items(account: str, page: int) -> Call[list[int]]:
       request = Request(
           f"https://api.example.com/accounts/{account}/items",
           params={"page": page},
           limit=(pages.by(account), accounts.by(account)),
       )
       return Call(request, parse_ids)


   async def collect(client: Client, account: str) -> None:
       page = 1
       while True:
           async with asyncio.timeout(30):
               ids = await client.fetch(list_items, account, page)
           if not ids:
               return
           print(account, ids)
           page += 1


   async def main() -> None:
       async with Client() as client:
           async def sync_account(account: str) -> None:
               try:
                   await collect(client, account)
               except HTTPException as error:
                   if error.status_code != 401:
                       raise
                   print("Skipped", account)

           await each(("north", "south"), sync_account, limit=2)


   if __name__ == "__main__":
       asyncio.run(main())

Inside a ``Recadero`` application, ask the entrypoint for
:ref:`fetch <entrypoint-fetch>` to share limits with scheduled requests.
Opening another client creates an independent scheduler.

.. _bounded-each:

Processing large inputs
-----------------------

Use :func:`each <recadero.core.each.each>` with a lazy iterable or an async
cursor. In the example above, a slot covers all pages for one account.
If you also await a database write inside ``sync_account``, that write
finishes before the slot is available again.

For a million IDs, pass a range or a cursor directly. Creating a task for
every ID with ``asyncio.gather`` uses memory even while those tasks wait
for the client's queue.

.. code-block:: python

   async def sync_all(client: Client) -> None:
       async def sync_one(account_id: int) -> None:
           await collect(client, str(account_id))

       await each(range(1_000_000), sync_one, limit=32)

- Each call to ``each`` has its own limit. It reads another item when a
  slot is free. Every item runs in a fresh task. Completion order can
  vary. Save results inside the operation, since ``each`` returns ``None``.
- The limit covers the operations you pass in. Tasks an operation starts
  itself and work queued with ``schedule`` have their own lifetimes.
  Use ``fetch`` to keep a request inside the operation.
- Choose the unit of work carefully. If the first 32 items belong to one
  slow account, other accounts can wait for a free slot. Processing one
  account per item lets several accounts make progress together.
- Failure and cancellation follow ``asyncio.TaskGroup``. An unhandled
  exception cancels siblings and normally reaches the caller as an
  ``ExceptionGroup``. Cancelling ``each`` cancels outstanding operations
  and waits for cleanup. A child raising ``CancelledError`` on its own
  leaves the other operations running.
- The caller owns the source. Keep a database cursor's context open
  around ``await each(...)`` and close it on exit.

Shared limits
-------------

Bind a named limit to the account that owns the quota. In the example,
other methods can use ``accounts.by(account)`` without sharing the page
interval. A tuple requires every limit to admit the attempt at once.
A client-wide ``rule`` adds limits to the endpoint's own bindings.
See :ref:`rate-limit-config` for windows, server pauses and migration.

Descriptions carry no counters. You can reuse them across event loops,
but each client needs its own loop and keeps independent counters.
Sharing one account across processes is unsupported in this beta.

The client reads :doc:`configuration <config>` from the environment by
default. Pass ``config=Config(...)`` to set it directly. Session and scheduler
settings apply to every call. Each client owns a separate scheduler, even
when two clients borrow the same HTTP client via ``http_client=``.
The borrowed HTTP client stays open on exit.

Attempts and failures
---------------------

- The endpoint runs once before admission and again before each attempt.
  Keep the method, request limits and rule bindings stable. Recadero checks
  them again before each send, including requests passed by middleware.
  A retry can refresh headers or a signature. Keep ``rule`` free of side effects.
- Each attempt starts with a copy of the calling task's context. Middleware
  factories registered with ``@client.middleware`` run once at entry.
  Consume a streaming body inside the parser while the connection is open.
- Parsing failures follow the same retry policy as transport failures.
  POST is excluded by default. Set ``retryable=False`` to forbid automatic
  replay even when the configured methods include POST. A blocked redirect
  raises ``HTTPException``. To inspect the 3xx response yourself, set
  ``allow_redirects=False`` and check its status in the parser.
  See :doc:`endpoints` for idempotency keys.
- After ``fetch`` returns, the next call can run even with a single slot.
  Calling the same client from its middleware or parser raises
  ``RecaderoError`` while that code holds a slot. Recadero checks the worker
  that created the ``fetch`` coroutine and the context in which it runs.
  Passing that coroutine to ``create_task`` with a fresh context still
  triggers the check. Avoid delegating the call to an unrelated worker or
  a helper that creates the coroutine inside an isolated context. Recadero
  cannot detect that dependency and both tasks may wait for the same slot.
- Catch ``HTTPException`` inside an account task to handle a 401 locally.
  An uncaught exception in a ``TaskGroup`` cancels its siblings.
- A failed rule raises ``LimitError`` on that call. Its ``__cause__`` holds
  the original exception. The client continues serving other calls.
  A limit error skips automatic retries.

Timeouts and shutdown
---------------------

``asyncio.timeout()`` around ``fetch`` bounds admission, queueing, retries,
backoff and parsing together. ``Request.timeout`` and ``SessionConfig.timeout``
bound HTTP I/O per attempt. All keyword arguments of ``fetch`` go to the
endpoint, including a keyword named ``timeout``.

Cancelling a caller removes its pending work or interrupts its active attempt.
A server may already have applied a write. Cancelling one retry leaves any
shared server pause in effect.

Enter a client once on one event loop. Keep the task group inside the client
block to wait for all results. On exit, the client cancels accepted calls,
waits for cleanup and closes its session. New calls and callers still waiting
for admission receive ``ClientClosed`` from ``recadero.exceptions``.
