Callbacks and Error Handling
============================

A callback handles a successful response; an errback handles a terminal failure, including one raised by the callback. Depending on the outcome, either, both, or neither may run.

.. rubric:: Key points

- ``callback`` runs on a response with a status below ``400``.
- ``errback`` handles statuses ``>=400``, transport failures, and anything a callback or middleware raised.
- Neither runs when the attempt was retried, when a middleware returned ``None``, or when the request set no handler for what happened.
- A failure with no ``errback`` is logged and recorded in :ref:`RunResult <unhandled-errors>` instead.
- Both receive ``Request.cb_kwargs`` and the run's dependencies (``schedule_request``, ``pipeline``, ...), matched by parameter name.
- An ``errback`` that raises turns both exceptions into an ``ExceptionGroup``, which is then recorded.


.. code-block:: python

    import logging

    from aioscraper import AIOScraper, Request, Response, ScheduleRequest, Pipeline
    from aioscraper.exceptions import HTTPException

    scraper = AIOScraper()


    @scraper
    async def scrape(schedule_request: ScheduleRequest):
        await schedule_request(
            Request(
                url="https://example.com/api/article",
                callback=handle_response,
                errback=handle_error,
            )
        )


    async def handle_response(response: Response, pipeline: Pipeline):
        # process data
        ...


    async def handle_error(exc: Exception, request: Request):
        if isinstance(exc, HTTPException):
            logging.warning("HTTP %s for %s", exc.status_code, request.url)
        else:
            logging.exception("Unhandled error for %s", request.url)


.. _response-body:

Reading the response body
-------------------------

The body is read into memory before the callback runs, stays on the
:class:`Response <aioscraper.types.session.Response>` and can be read again at any time. A request with
:ref:`buffer_body <body-buffering>` off leaves it on the open connection instead, which the backend
closes once the middleware chain and the callback return. **Reading from the connection has to happen
inside the callback**: a body that was never read has nothing left to read from afterwards.

- :meth:`read() <aioscraper.types.session.Response.read>` buffers the whole body, so ``read()``,
  :meth:`text() <aioscraper.types.session.Response.text>` and
  :meth:`json() <aioscraper.types.session.Response.json>` can be called repeatedly.
- :meth:`iter_bytes() <aioscraper.types.session.Response.iter_bytes>` streams an unbuffered body chunk
  by chunk and keeps nothing. Breaking out of the loop early is allowed; the rest of the body is
  discarded when the request context closes. A buffered body is replayed from memory.
- Mixing the two on an unbuffered body raises :class:`StreamConsumed
  <aioscraper.exceptions.StreamConsumed>`: after streaming, ``read()`` has nothing left to return.

.. code-block:: python

    import hashlib

    from aioscraper import Request, Response


    async def checksum(response: Response):
        digest = hashlib.sha256()
        async for chunk in response.iter_bytes():
            digest.update(chunk)

        print(response.url, digest.hexdigest())


    request = Request("https://example.com/archive.zip", callback=checksum, buffer_body=False)

The callback runs on the event loop, so a sink that blocks - a file, a socket, a database driver
without async support - has to be pushed off it, for example with ``asyncio.to_thread``.

:ref:`max_response_body_size <body-limits>` applies either way. An oversized body raises
:class:`ResponseTooLarge <aioscraper.exceptions.ResponseTooLarge>`, before the callback runs or, unbuffered,
inside it, and reaches ``errback``.

.. autoclass:: aioscraper.types.session.Request
   :members:
   :no-index:
