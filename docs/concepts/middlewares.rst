Request middleware
==================

Use request middleware to add headers, measure latency or inspect responses
before callbacks or :doc:`endpoint handlers <endpoints>` run. Recadero calls
each ``@app.middleware`` factory once at startup and supplies its
:doc:`dependencies <wiring>` by name. The factory returns an async function
that runs on each attempt, including retries.

.. code-block:: python

   from recadero import Recadero, Request, Response
   from recadero.exceptions import HTTPException
   from recadero.types import RequestHandler, RequestMiddleware

   app = Recadero()
   app.add_dependencies(client_name="catalog-sync")


   @app.middleware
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


   @app.middleware
   def identify_client(client_name: str) -> RequestMiddleware:
       async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
           request.headers = {**(request.headers or {}), "User-Agent": client_name}
           return await call_next(request)

Execution order
---------------

The first middleware you register wraps all the others. In this example,
``log_requests`` calls ``identify_client``, which sets the header and
passes the request to the HTTP client. The response travels back through
the same functions in reverse order.

- Call ``await call_next(request)`` to continue. You can read the response
  body before returning it to the caller. When streaming, remember that
  :ref:`a stream can only be consumed once <response-body>`.
- HTTP statuses of ``400`` and above raise
  :class:`HTTPException <recadero.exceptions.HTTPException>`.
  Uncaught exceptions go through the :ref:`retry policy <retry-config>`
  before reaching the errback.
- Return a response to invoke the callback, or return ``None`` from the
  outermost middleware to skip both the callback and the errback.
- For a :doc:`call to an endpoint <endpoints>`, ``parse`` runs after the whole
  chain, on the response it returned. Middleware never sees a ``parse`` failure.
  Setting ``callback``, ``errback`` or ``cb_kwargs`` on its request has no effect.

.. _middleware-pause:

Paused groups
-------------

With :ref:`adaptive rate limiting <adaptive-rate-limiting>`, another request
can receive a ``Retry-After`` while your middleware is still preparing a
request for the same group. If the HTTP client has yet to receive the
request, Recadero releases the scheduler slot and reruns the entire chain
after the pause. Make sure setup code can run more than once.

Recadero signals the pause through ``call_next`` with an internal
``BaseException``. Let it propagate. An ``except Exception`` block leaves
it alone, and ``finally`` blocks and async context managers still run.
You can use ``asyncio.TaskGroup`` around ``call_next``. If cleanup raises a
new exception, the retry policy handles it as a failure.

Once a request has reached the client, calling ``call_next`` a second
time in the same attempt bypasses the pause. To respect the pause, raise
an exception that the retry policy handles.

Sharing data with the callback
------------------------------

Middleware can store values in ``request.state`` for other middleware and
the callback. Recadero leaves this dictionary untouched. Retries and
repeated sends of the same ``Request`` object share it, even across runs.
Create a new request for each independent set of values.

A call to an endpoint gets a new request on each attempt, with its own copy
of ``state``. Values stored there reach the handlers of that attempt only.
