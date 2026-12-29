Request middleware
==================

Use request middleware to add headers, measure latency or inspect responses
before an :doc:`endpoint parser <endpoints>` or callback runs. Register
each factory with ``@client.middleware`` before entering the client. The
factory runs once on entry and returns an async function that runs on
each attempt, including retries.

.. code-block:: python

   from recadero import Client, Request, Response
   from recadero.exceptions import HTTPException
   from recadero.types import RequestHandler, RequestMiddleware

   client = Client()


   @client.middleware
   def log_requests() -> RequestMiddleware:
       async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
           print("Sending", request.url)
           try:
               response = await call_next(request)
           except HTTPException as exc:
               print("HTTP error", exc.status_code, request.url)
               raise
           if response is not None:
               print("Received", response.status, request.url)
           return response

       return middleware


   @client.middleware
   def identify_client() -> RequestMiddleware:
       async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
           request.headers = {**(request.headers or {}), "User-Agent": "catalog-sync"}
           return await call_next(request)

       return middleware

Use ``async with client:`` to run calls through both middleware functions.
In a :doc:`Recadero application </application>`, register the same factories
with ``@app.middleware``. An application can also supply factory arguments
as :doc:`dependencies <wiring>` by name.

Execution order
---------------

The first middleware you register wraps all the others. In this example,
``log_requests`` calls ``identify_client``, which sets the header and
passes the request to the HTTP client. The response travels back through
the same functions in reverse order.

- Call ``await call_next(request)`` to continue. You can read the response
  body before returning it to the caller. When streaming, remember that
  :ref:`a stream can only be consumed once <response-body>`.
- HTTP statuses of ``400`` and above and blocked redirects on writes raise
  :class:`HTTPException <recadero.exceptions.HTTPException>`.
  A :ref:`server delay above the wait policy <retry-after>` can raise
  ``RetryAfterTooLong`` before the status check. Catch it separately from
  ``HTTPException``. Recadero never retries ``LimitError`` or its subclasses.
  Other uncaught exceptions go through the :ref:`retry policy <retry-config>`
  before reaching the caller or error handler.
- Return a response to the parser or callback. If the outermost middleware
  returns ``None``, ``fetch`` raises ``RecaderoError``. A scheduled request skips
  both the callback and the errback.
- For a :doc:`call to an endpoint <endpoints>`, ``parse`` runs after the whole
  chain, on the response it returned. Middleware never sees a ``parse`` failure.
  Setting ``callback``, ``errback`` or ``cb_kwargs`` on its request has no effect.

.. _middleware-pause:

Server pauses
-------------

Preserve the request's limit bindings. A response to another request can
pause a shared key during middleware or a wait for a connection.
Recadero checks again before writing. If paused, it returns the reservation
and runs the chain again after the pause. Setup code must tolerate this.
If a pause intervenes while reading a streaming upload before the first
write, Recadero fails the call to avoid replaying a potentially exhausted
stream. Uploads whose headers have already gone out can finish.

Recadero signals the pause through ``call_next`` with an internal
``BaseException``. Let it propagate. An ``except Exception`` block leaves
it alone, and ``finally`` blocks and async context managers still run.
You can use ``asyncio.TaskGroup`` around ``call_next``. If cleanup raises a
new exception, the retry policy handles it as a failure.

Dispatch a limited attempt only once and await it inside the middleware.
A second dispatch or a saved ``call_next`` used after the reservation has
ended raises ``LimitError``. Schedule a separate request for a background
cache refresh. Use the retry policy to obtain capacity for a retry.

Sharing data with the callback
------------------------------

Middleware can store values in ``request.state`` for other middleware and
the callback. Recadero leaves this dictionary untouched. Retries and
repeated sends of the same ``Request`` object share it, even across runs.
Create a new request for each independent set of values.

A call to an endpoint gets a new request on each attempt, with its own copy
of ``state``. Values stored there reach the handlers of that attempt only.
