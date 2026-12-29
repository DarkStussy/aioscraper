Callbacks and error handling
============================

A request can have two async handlers. Recadero passes the response to
``callback`` and any final error to ``errback``. Both can ask for the
original ``request``, values from ``cb_kwargs`` and :doc:`dependencies
<wiring>` by name. For an API with several endpoints or typed results, see
:doc:`endpoints`.

.. code-block:: python

   from recadero import Recadero, Request, Response, ScheduleRequest

   app = Recadero()


   @app.entrypoint
   async def fetch_repos(schedule_request: ScheduleRequest):
       for name in ("python/cpython", "django/django"):
           await schedule_request(
               Request(
                   f"https://api.github.com/repos/{name}",
                   callback=print_stars,
                   errback=record_failure,
                   cb_kwargs={"name": name},
               )
           )


   async def print_stars(response: Response, name: str):
       repo = await response.json()
       print(name, repo["stargazers_count"])


   async def record_failure(exc: Exception, name: str):
       print(f"Skipped {name}: {exc}")

Which handler runs?
-------------------

- A response with a status below ``400`` goes to ``callback``.
- An HTTP error, transport failure or exception from :doc:`request middleware
  <middlewares>` goes through the :ref:`retry policy <retry-config>` first.
  If Recadero schedules a retry, it skips both handlers for that attempt.
  Otherwise it calls ``errback``.
- If ``callback`` raises, Recadero calls ``errback`` directly. This includes
  JSON decoding errors and failures in a pipeline that the callback awaits.
- If middleware returns ``None``, neither handler runs.

When ``record_failure`` returns normally, Recadero counts the failed request
in ``requests_failed`` and treats the error as handled. The command can still
exit with code ``0``. Omit ``errback`` to have Recadero log the failure and
record it in :ref:`RunResult <unhandled-errors>`. If the errback itself raises,
Recadero records an ``ExceptionGroup`` containing both errors.

A limit error during admission raises on ``await schedule_request(...)``.
After admission, a refusal such as ``LimitCapacity`` or ``RetryAfterTooLong``
reaches the errback. Limit errors bypass automatic retries.

.. _pagination:

Request the next page
---------------------

A callback can use ``schedule_request`` just like an entrypoint. Suppose a
catalog returns an ``items`` array and a ``next_cursor`` field. Queue another
request only when the server supplies a cursor.

.. code-block:: python

   from recadero import Recadero, Request, Response, ScheduleRequest

   app = Recadero()
   catalog = "https://api.example.com/products"


   @app.entrypoint
   async def fetch_catalog(schedule_request: ScheduleRequest):
       await schedule_request(Request(catalog, callback=parse_page))


   async def parse_page(response: Response, schedule_request: ScheduleRequest):
       page = await response.json()
       for product in page["items"]:
           print(product["id"], product["name"])

       if cursor := page.get("next_cursor"):
           await schedule_request(
               Request(catalog, params={"cursor": cursor}, callback=parse_page)
           )

The run stays active until the last page and any retries finish. A callback can
also queue a separate detail request for each product. Keep in mind that the
:ref:`queue size limit <scheduler-config>` only blocks entrypoints.

.. _response-body:

Reading the response body
-------------------------

By default, Recadero reads the entire body before calling ``callback``. You
can call ``read()``, ``text()``, ``json()`` and ``iter_bytes()`` repeatedly
on the buffered response.

To process a large download one chunk at a time, set
:ref:`buffer_body=False <body-buffering>` and consume the stream inside the
callback. The connection closes when the request finishes.

.. code-block:: python

   import hashlib

   from recadero import Request, Response


   async def checksum(response: Response):
       digest = hashlib.sha256()
       async for chunk in response.iter_bytes():
           digest.update(chunk)
       print(response.url, digest.hexdigest())


   request = Request("https://example.com/archive.zip", callback=checksum, buffer_body=False)

On an unbuffered response, ``read()`` without a limit still caches the whole
body. Streaming with ``iter_bytes()`` or reading a prefix with ``read(limit=n)``
consumes the stream. A second read raises
:class:`StreamConsumed <recadero.exceptions.StreamConsumed>`, even if you
stopped iterating early.

The :ref:`body size limit <body-limits>` applies to both modes. An oversized
body raises :class:`ResponseTooLarge <recadero.exceptions.ResponseTooLarge>`
during buffering or as the callback reads the stream. Move blocking work such
as synchronous file writes off the event loop with ``asyncio.to_thread``.

See :class:`Request <recadero.types.session.Request>` and
:class:`Response <recadero.types.session.Response>` for the full list of
options and methods.
