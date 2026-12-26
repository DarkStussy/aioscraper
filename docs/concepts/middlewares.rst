Middlewares
===========

Middlewares wrap the whole request lifecycle as a chain of ``call_next`` calls. Each middleware is a factory that receives any dependencies registered on the scraper (e.g. ``schedule_request``) and returns the actual middleware callable.

The middleware signature is ``async def middleware(call_next, request) -> Response | None``:

- Modify ``request`` before invoking ``call_next`` to influence dispatch (headers, auth, tracing).
- Inspect or transform the ``Response`` returned by ``call_next`` before the callback runs.
- Wrap ``call_next`` in ``try/except`` to handle exceptions; re-raise to route them to the request's errback.
- Return ``None`` (with or without calling ``call_next``) to signal that the middleware handled the request itself - the orchestrator will skip both the callback and the errback for this attempt.

.. code-block:: python

    from aioscraper import AIOScraper, Request, Response
    from aioscraper.exceptions import HTTPException
    from aioscraper.types import RequestHandler, RequestMiddleware, ScheduleRequest

    scraper = AIOScraper()


    @scraper.middleware
    def logging_middleware() -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            print("dispatching", request.url)
            try:
                response = await call_next(request)
            except HTTPException as exc:
                print("error", exc.status_code, request.url)
                raise
            if response is not None:
                print("response", response.status, "for", request.url)
            return response

        return middleware


    @scraper.middleware
    def auth_middleware(api_token: str) -> RequestMiddleware:
        async def middleware(call_next: RequestHandler, request: Request) -> Response | None:
            request.headers = {**(request.headers or {}), "Authorization": f"Bearer {api_token}"}
            return await call_next(request)

        return middleware

Factories receive injected dependencies via parameter names (same convention as callbacks and pipeline global middlewares). ``schedule_request`` is always available; user-registered ``scraper.add_dependencies(...)`` values are matched by parameter name.

Flow
----

Middlewares are composed in *registration order*: the first registered factory becomes the outermost wrapper, the last registered becomes the innermost (closest to dispatch). If you need one middleware to wrap another, register it first.

Each middleware wraps the next one, and the innermost one wraps dispatch. A middleware receives ``call_next`` and must ``await call_next(request)`` for the request to be sent at all.

.. code-block:: text

   middleware 1
      middleware 2
         middleware 3
            dispatch (HTTP request) -> Response
         middleware 3
      middleware 2
   middleware 1
      callback (on success) / errback (on raise)

When a queued request is dispatched:

- Middlewares run outer-to-inner. Each can mutate the request before awaiting ``call_next``.
- Dispatch issues the HTTP request. On a status of ``400`` or above it raises :class:`HTTPException <aioscraper.exceptions.HTTPException>`.
- If the request's group is waiting out a ``Retry-After`` by then, nothing is sent and the chain runs again later: see :ref:`middleware-pause`.
- The chain unwinds back outer-ward; each middleware can inspect the returned ``Response`` (or ``None``) or catch the propagating exception.
- The request's ``callback`` runs on a non-``None`` ``Response``; ``errback`` runs if an exception reaches the top. Returning ``None`` from a middleware signals the request was handled internally — neither callback nor errback fires.
- The response body stays readable through the entire chain and the callback, so any layer can lazily call ``await response.json()`` / ``.text()`` / ``.read()``.

.. _middleware-pause:

Paused groups
-------------

Under :ref:`adaptive rate limiting <adaptive-rate-limiting>` a ``Retry-After`` pauses the request's group. If that happens while a middleware is still at work, before anything was sent, ``call_next`` raises an internal signal instead of sending. The chain unwinds, the request goes back to its group without holding a scheduler slot, and the whole chain runs again once the pause is over.

- The signal is a ``BaseException``: ``except Exception`` does not see it, ``finally`` and ``__aexit__`` do. Let it through. An ``asyncio.TaskGroup`` around ``call_next`` is fine.
- An exception a middleware raises while the chain unwinds is an ordinary failure. It goes to the retry policy and the ``errback``, and the request does not come back after the pause.
- The pause holds a request back only until it is first sent. A middleware that awaits ``call_next`` again after that, to retry on its own or to repeat the request with a fresh token, sends at once, pause or not: running the chain anew would repeat what was already sent. Raise instead, and the retry policy repeats the request after the pause.

Passing data along the chain
----------------------------

``Request.state`` is a free-form dict a middleware can use to hand something to the layers below it and to the callback. The framework never writes to it.

It belongs to the request **object**: sending the same ``Request`` twice, or sending it again in a later run, shares the same dict between those sends. Anything that must not be shared has to be keyed accordingly, or built from ``request`` and the response instead.
