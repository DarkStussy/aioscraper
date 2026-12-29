Configuration
=============

``Client()`` and ``Recadero()`` read :ref:`environment variables <cli-configuration>`
when you create them. To set values in Python, pass a
:class:`Config <recadero.config.models.Config>` instance. Unspecified fields
then use their dataclass defaults. When running an application from the CLI,
explicit flags take precedence.

For example, this configuration allows up to 32 simultaneous requests
across all hosts, with up to four per host and a 250 ms interval between
requests to the same host.

.. code-block:: python

   from urllib.parse import urlsplit
   from recadero import Client, Limit, Request
   from recadero.config import Config, SchedulerConfig, SessionConfig

   gap = Limit.every("host-gap", seconds=0.25)
   slots = Limit.concurrent("host-slots", max_in_flight=4)

   def by_host(request: Request):
       host = urlsplit(request.url).hostname
       if host is None:
           raise ValueError("Expected an absolute URL")
       return gap.by(host), slots.by(host)

   config = Config(
       session=SessionConfig(timeout=20),
       scheduler=SchedulerConfig(concurrent_requests=32, ready_queue_max_size=1000),
   )
   client = Client(config=config, rule=by_host)

Use ``async with client:`` around calls. The same rule works with
``Recadero(config=config, rule=by_host)``. Return ``()`` for exempt hosts.

.. _scheduler-config:

Concurrency and queue size
--------------------------

``SchedulerConfig`` controls how much work the scheduler can accept and run.

- ``concurrent_requests`` (default ``64``) limits active attempts across
  all requests. A ``fetch`` call holds its slot through parsing and releases
  it before the caller resumes. By default a scheduled request also holds
  its slot through the callback or errback and any pipeline work it awaits.
- ``concurrent_handlers`` (default ``0``) enables a separate limit for
  :ref:`buffered handlers <handler-fetch>` when positive. Set it in Python or
  through ``SCHEDULER_CONCURRENT_HANDLERS``. The limit includes the time
  a handler spends awaiting a child call or writing to a pipeline.
  Streaming handlers use their HTTP slots throughout.
- ``pending_requests`` (default ``1``) limits attempts waiting inside the
  scheduler for an active slot. They wait in arrival order. A larger
  value lets more attempts leave the priority queue before a later,
  higher-priority request arrives.
- ``ready_queue_max_size`` (default ``0``, unlimited) controls how far
  ``Client.fetch`` and entrypoints can get ahead of the scheduler. At the
  threshold, callers wait for space in arrival order. Once admitted,
  their requests compete by priority.
  Delayed requests and requests waiting for limits also count.
  Handlers, middleware and retries can still add work above the threshold.
  This includes a handler's own ``fetch``. To bound the number of tasks
  created by the caller, use :ref:`each <bounded-each>` on the input.

For sessions created by Recadero, each connection pool allows at least
``concurrent_requests`` connections. This includes aiohttp connectors with
custom SSL settings and separate HTTPX and HTTPX2 proxy transports.
Connections open on demand. The scheduler still limits attempts across
all hosts and transports together.

With separate handlers, at most ``concurrent_requests + concurrent_handlers``
scheduled attempts can occupy the network and handler stages together.
When full, the scheduler holds further requests in priority order before
sending them. This bounds the number of buffered responses awaiting a
handler. Direct ``fetch`` calls still use the same HTTP and request limits
and can proceed while every handler is busy.

Use an integer for ``Request.priority``. Strings, floats and booleans raise
``InvalidRequestData`` before admission. Each attempt keeps its admitted
priority throughout its delay.

Among eligible requests, the ready queue processes lower
``Request.priority`` values first across both scheduled and direct calls. Equal
priorities follow scheduling order. A delayed request or retry joins the
ready queue with its original priority when its delay expires. Rate limits
and response times can still change the order in which requests finish.

The limiter compares priority first, however long a request has waited.
A request with priority ``-10`` can take the next available place ahead of
waiters with priority ``0``. It cannot displace an attempt that already holds
a place. A continuous stream of higher-priority requests can keep a
lower-priority request waiting indefinitely.

After 150 ms, a request waiting for several keys can protect the last
place on each key as their release times approach. This keeps later
requests of equal or lower priority from repeatedly taking turns on
different keys and blocking the joint request. A server pause on any
key releases this protection and restarts the 150 ms wait when the
pause ends. Use an overall timeout around ``fetch`` if the caller has a
deadline.

.. _rate-limit-config:

Rate limiting
-------------

Set ``Request.limit`` at the endpoint. A tuple combines limits, so the
following request must satisfy both the method and account quotas.

.. code-block:: python

   from recadero import Limit, Request

   reports = Limit.every("reports", seconds=20)
   account = Limit.window("account", requests=100, seconds=60)

   def report(account_id: int) -> Request:
       return Request(
           "https://api.example.com/report",
           limit=(reports.by(account_id), account.by(account_id)),
       )

Use the same ``account.by(account_id)`` for every operation sharing the
account quota. A rolling window allows a burst of 100 starts at once.
``Limit.concurrent("files", max_in_flight=4)`` instead caps open attempts,
including streaming responses. It imposes no interval. Cancelling a request
immediately frees its slot on the client. The server may still be processing
the cancelled request and briefly see more than ``max_in_flight`` requests.
For example, with a limit of two, cancelling both requests and sending two
replacements can leave the server processing all four at once.

Choose a static policy name and a stable, non-secret resource ID. The client
keeps every named limit definition until it closes. Use
``Limit.every("reports", seconds=20).by(account_id)``. Putting the ID in
``Limit.every(f"reports-{account_id}", seconds=20)`` accumulates a separate
definition for each account, even after its counters expire.

``.by(1)`` and ``.by("1")`` share capacity. Empty or blank strings, floats
and booleans raise ``LimitError``. A token that changes on refresh or a key
per page splits one quota into independent counters. Limit diagnostics
omit the key. URLs and exceptions in application code can still expose it.

The client combines the bindings from ``Request.limit`` and ``rule``,
counting an identical binding once. An empty tuple adds no limits.
A name has one definition for the lifetime of the client. A different
definition raises ``LimitConflict`` with both descriptions, even across IDs.
The scheduler reserves every place together before rebuilding the endpoint
and running middleware. A failure before transport returns the reservation.
Each retry must obtain fresh capacity. A rule must be synchronous and
may run more than once per attempt. Return additional bindings from the
rule. Assigning to ``request.limit`` inside it raises ``LimitError``.

Intervals and windows start at the first header write observed by the
backend. HTTPX and HTTPX2 report completion of the header write. For
aiohttp, Recadero adds a trace even on borrowed sessions and uses the
first body write when headers may be buffered. For an empty asynchronous
stream this can be the end of the stream. With ``Expect: 100-continue``,
headers go out before the body. With no signal, the reservation lasts
until response headers, a transport error or cancellation. TCP and server
scheduling can change observed arrival times.
Redirects follow the same HTTP policy as other requests. Automatic hops
share the original charge. To count each hop, disable automatic redirects
and schedule the next request explicitly.

Counters belong to a client or application run on one event loop.
Several processes sharing one account are unsupported. ``max_live_keys``
defaults to 100,000. Each distinct (name, ID) with an active reservation,
outstanding window, pause or adaptive history uses one place. A new key over
budget raises ``LimitCapacity`` without sending or evicting an existing key.
This budget does not bound static names or queued calls. Use
``ready_queue_max_size`` and bounded producers such as ``each`` for those calls.

.. _adaptive-rate-limiting:

Adaptive rate limiting
~~~~~~~~~~~~~~~~~~~~~~

For a method with unknown capacity, bind a separate adaptive limit.

.. code-block:: python

   from recadero import Limit

   search = Limit.adaptive(
       "search", initial_seconds=1, min_seconds=0.05, max_seconds=5,
       increase_factor=2, decrease_factor=2, success_threshold=5,
   )
   search_limit = search.by(42)

For explicit bindings, a 429, 5xx or transport attempt without a response
multiplies the interval. Five consecutive 2xx or 3xx responses divide it
by two with these settings. The interval stays within the specified bounds.
Feedback from attempts started before the last slowdown is ignored.
A decrease preserves existing deadlines. A 429 or 503 does not slow down
an adaptive binding contributed only by ``rule``. Server pauses are separate
from adaptive bounds. Other rate limit headers need application-specific handling.

Migrating from group settings
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

- Replace ``group_by`` and ``GroupPolicy`` with request bindings or a
  client ``rule``. Remove ``per_group``, ``SessionConfig.rate_limit`` and
  ``SESSION_RATE_LIMIT_*``. Replace a positive global ``default_interval``
  with ``rule=lambda request: gap.by("all")``. For per-host quotas see
  the example above. For zero interval omit that limit.
- Replace a positive ``group_concurrency`` with ``Limit.concurrent``.
  Idle cleanup is automatic. Explicit bindings always honor server pauses.
- Replace ``AdaptiveRateLimitConfig`` with ``Limit.adaptive``. Choose a
  positive ``initial_seconds`` and move interval bounds to ``min_seconds``
  and ``max_seconds`` (defaults 0.001 and 60). Preserve ``increase_factor``
  and ``success_threshold``. Replace the linear step with a divisor greater
  than one. Smoothing and custom or inherited retry triggers are removed.
  Use a fixed safe quota when your API has different overload signals.


.. _retry-config:

Retries
-------

By default, Recadero retries eligible requests up to three times after
the initial attempt. Set ``SESSION_RETRY_ENABLED=false`` or
``RequestRetryConfig(enabled=False)`` to disable retries.

The default policy covers ``408``, ``429``, ``500``, ``502``, ``503``,
``504``, ``522`` and ``524``, plus ``TransportTimeout`` and
``ConnectionFailed``. The latter includes DNS and proxy failures.
See :ref:`transport-errors` for the exceptions each backend raises.

Recadero checks the :ref:`request method <retry-idempotency>` and applies
the policy to failures from the HTTP client, :doc:`request middleware
<middlewares>` and the endpoint parser. A retry goes back into the queue
with a delay. The caller of ``fetch`` receives only the final result or
exception. Errors raised inside a callback go directly to the errback.
Scheduling the same request object twice gives each send its own retry count.

To retry only selected HTTP statuses and transport errors, pass a custom
policy as ``SessionConfig(retry=retry_config)``.

.. code-block:: python

   from recadero.config import BackoffStrategy, RequestRetryConfig
   from recadero.exceptions import ConnectionFailed, TransportTimeout

   retry_config = RequestRetryConfig(
       enabled=True,
       attempts=5,
       backoff=BackoffStrategy.EXPONENTIAL_JITTER,
       base_delay=1.0,
       max_delay=5.0,
       statuses=(500, 502, 503),
       exceptions=(TransportTimeout, ConnectionFailed),
       methods=("GET", "HEAD", "OPTIONS", "TRACE"),
   )

Backoff
~~~~~~~

``base_delay`` defaults to 0.5 seconds. The first retry has ``attempt=1``.

- ``CONSTANT`` waits ``base_delay`` on every retry.
- ``LINEAR`` waits ``base_delay * attempt``.
- ``EXPONENTIAL`` waits ``base_delay * (2 ** attempt)``.
- ``EXPONENTIAL_JITTER`` (default) picks a random delay between half
  and all of the exponential delay. This spreads retries over time.

Both exponential strategies cap the final delay at ``max_delay``
(30 seconds by default).

Custom retry decisions
~~~~~~~~~~~~~~~~~~~~~~

Pass ``should_retry`` to ``Client`` or ``Recadero`` to inspect the exception and the
number of retries so far. For example, an API might report a rate limit
in its error message.

.. code-block:: python

   from recadero import Client, Request
   from recadero.exceptions import HTTPException


   def should_retry(request: Request, exc: Exception, retries: int) -> bool | None:
       if isinstance(exc, HTTPException) and "rate limit" in exc.message:
           return True

       return None


   client = Client(should_retry=should_retry)

Return ``True`` to retry, ``False`` to stop or ``None`` to use the configured
statuses and exception types. Recadero checks the retry budget and the
method before calling the hook.

.. _retry-idempotency:

Idempotency
~~~~~~~~~~~

If the server applied a change before the connection failed, replaying the
request could apply the same change twice. The default ``methods`` list
includes ``GET``, ``HEAD``, ``OPTIONS`` and ``TRACE``. Matching ignores
case. Add ``PUT`` and ``DELETE`` only if your API supports replaying them.

.. code-block:: python

   from recadero.config import RequestRetryConfig

   retry_config = RequestRetryConfig(enabled=True, methods=("GET", "HEAD", "PUT", "DELETE"))

``Request.retryable`` overrides the method check for one request.
Only booleans and ``None`` are accepted. A string such as ``"false"``
raises ``InvalidRequestData``.
``True`` allows the policy to retry it, ``False`` disables retries and
``None`` uses ``methods``. Admission, the rebuilt request and every middleware
dispatch must all allow replay. Changing a request in place cannot lift a
prohibition. If a rebuilt retry revokes permission, the call fails before
the next send.

Automatic redirects can also repeat a write. When the method is outside
GET, HEAD, OPTIONS and TRACE and replay is forbidden, Recadero disables
automatic redirects. A 301, 302, 303, 307 or 308 raises ``HTTPException``
in this case. Setting ``allow_redirects=False`` explicitly still returns the
3xx response to the parser or callback. A custom transport or middleware
on an unlimited request can still send multiple requests. Check the
retry settings of any authentication hooks or middleware on a borrowed
client too. A disconnect can leave the outcome of a write unknown.

The following example assumes that the server deduplicates requests with
the same idempotency key.

.. code-block:: python

   from uuid import uuid4

   from recadero import Request, ScheduleRequest


   async def entrypoint(schedule_request: ScheduleRequest):
       await schedule_request(
           Request(
               url="https://api.example.com/exports",
               method="POST",
               json_data={"format": "csv"},
               headers={"Idempotency-Key": str(uuid4())},
               retryable=True,
           ),
       )

Generate the key once per operation. Recadero reuses the request object
on each retry, including its headers and body. An :doc:`endpoint <endpoints>`
builds a new request instead, so pass the key to it as an argument.

.. _retry-after:

Retry-After
~~~~~~~~~~~

For ``429`` and ``503`` responses, a positive ``Retry-After`` delay
replaces the calculated backoff. Recadero accepts a number of seconds
or an HTTP date. A zero, expired or invalid delay leaves the normal
backoff in effect.

On 429 the explicit keys in ``Request.limit`` pause for the indicated
duration, or one second without a usable delay. On 503 they pause only
with a positive delay. The pause starts at response headers even with
retries disabled, before reading the error body. It covers shared account
keys. A host bound only by ``rule`` keeps serving other accounts.
Already sent attempts can finish. See :ref:`middleware-pause`.

``max_retry_after`` (default 600 seconds) is the longest acceptable wait.
A longer delay raises ``RetryAfterTooLong`` immediately. The full pause
remains in effect. Peers waiting for that key and new arrivals fail with
the remaining ``retry_after`` in seconds and an ``until`` deadline measured
with ``time.perf_counter()``. Use the same clock to calculate the remaining
time, especially on Windows with Python 3.11 or 3.12.
Delayed work is checked when due. An unlimited request that forbids replay
keeps its ordinary ``HTTPException``.

.. _own-http-client:

Using an existing HTTP client
-----------------------------

Pass an ``aiohttp.ClientSession``, ``httpx.AsyncClient`` or
``httpx2.AsyncClient`` as ``http_client`` to share a service's connection
pool, headers, cookies and authentication. The following example reuses
the ``stars`` endpoint from the :doc:`/quickstart`.

.. code-block:: python

   from aiohttp import ClientSession
   from recadero import Client

   from stars import stars


   async def collect(session: ClientSession) -> int:
       async with Client(http_client=session) as client:
           return await client.fetch(stars, "python/cpython")

For a service, keep the ``Client`` open across calls to share rate limits.
``Recadero(http_client=session)`` also accepts an existing session.
The client selects the backend. A conflicting ``session.http_backend``
raises :class:`RecaderoError <recadero.exceptions.RecaderoError>`.
The caller closes the client and controls its pool size, timeout,
SSL, proxy, environment and redirect settings. Recadero still enforces
the configured concurrency, rate limits, retries and body limits.
Per-request options such as ``Request.timeout`` still apply.

A borrowed client's pool can impose a lower concurrency limit. Attempts
waiting for a connection already occupy scheduler slots and can hold
rate-limit reservations. To allow 256 concurrent HTTP/1.1 requests,
configure ``aiohttp.TCPConnector(limit=256)`` or the corresponding
``httpx.Limits(max_connections=256)`` or ``httpx2.Limits(max_connections=256)``
on the client and any separate transports. Check per-host limits as well.
Recadero leaves these settings unchanged.

Recadero observes responses before aiohttp session middleware and HTTPX
response hooks return. It temporarily adds a trace configuration to aiohttp
and, when HTTPX request hooks are present, a final request hook to preserve
both the application's trace and limit accounting. Configure hooks before
starting the client. A custom transport that omits trace events can delay
feedback until it returns control to Recadero.

Choose either ``http_client`` or ``sessionmaker_factory``. A custom factory
manages its own client. The lower-level
:func:`get_sessionmaker <recadero.core.session.factory.get_sessionmaker>`
accepts ``client=``. The session classes also accept ``owns_client=True``
to transfer responsibility for closing the client.

.. _body-limits:

Body limits
-----------

``SessionConfig`` sets two independent limits in bytes.

- ``max_response_body_size`` defaults to 32 MiB. Reading past the limit
  raises :class:`ResponseTooLarge <recadero.exceptions.ResponseTooLarge>`.
  Set it to ``None`` or ``SESSION_MAX_RESPONSE_BODY_SIZE=0`` to remove
  the limit.
- ``max_error_body_size`` defaults to 64 KiB. Recadero includes up to
  this much of a failed response in the
  :class:`HTTPException <recadero.exceptions.HTTPException>` message and
  appends ``[truncated]`` if the body was longer. Set it to ``0`` to
  skip reading error bodies.

At the default concurrency, 64 buffered responses of 32 MiB each can
occupy 2 GiB. Allow additional memory for assembling chunks, decoding
text and parsing JSON. For large downloads, consider streaming.

.. _body-buffering:

Body buffering
--------------

By default, Recadero reads the entire body before calling the callback.
The retry policy covers connection failures during that read. The adaptive
limiter uses the response status before the read starts. A later body
failure does not change the feedback for that attempt.

Set ``SESSION_BUFFER_BODY=false`` for the session or ``buffer_body=False``
on a single request to leave the stream open for the callback.

.. code-block:: python

   from recadero import Request, Response


   async def count_bytes(response: Response):
       size = 0
       async for chunk in response.iter_bytes():
           size += len(chunk)
       print(size)


   request = Request("https://api.example.com/export", callback=count_bytes, buffer_body=False)

With buffering disabled, the adaptive limiter records a successful response
when the headers arrive. A read failure inside the callback goes straight
to the errback. The response size limit still applies. See
:ref:`response-body` for details on repeated reads.

.. _proxy-config:

Proxies
-------

All three backends support a single proxy URL in ``SessionConfig.proxy``
or ``SESSION_PROXY``. For authentication, include credentials in the URL,
for example ``http://username:password@localhost:8030``.

With ``httpx`` and ``httpx2``, you can also supply a mapping such as
``{"http": "http://localhost:8000", "https": "http://localhost:8001"}``.
With ``aiohttp``, a mapping fails the run with
:class:`RecaderoError <recadero.exceptions.RecaderoError>`. If several
clients are installed, set ``http_backend`` to select an httpx client.

The httpx clients select proxies per transport. Setting ``proxy``, ``proxy_auth``
or ``proxy_headers`` on a request raises
:class:`UnsupportedRequestOption <recadero.exceptions.UnsupportedRequestOption>`.
Use ``aiohttp`` for per-request proxies. Its ``Request.proxy`` overrides
the session setting.

Clients created by Recadero ignore proxy environment variables by default.
Set ``trust_env=True`` or ``SESSION_TRUST_ENV=true`` to enable the client's
environment settings. These can also include ``.netrc`` on ``aiohttp``
and ``SSL_CERT_FILE`` or ``SSL_CERT_DIR`` on ``httpx`` and ``httpx2``.

Graceful shutdown
-----------------

For a :doc:`Client <client>`, await outstanding calls inside its context.
Leaving the context cancels unfinished work. Use ``asyncio.timeout()`` to
limit a call or batch. The following settings apply to a ``Recadero`` app.

- ``execution.timeout`` limits the run in seconds. The default is ``None``.
  When the timeout expires, Recadero logs at ``execution.log_level``,
  cancels unfinished work immediately and sets ``timed_out``. The CLI and
  ``run`` apply it for you. With ``async with app`` or ``app.start()``, the
  timeout starts when you call ``app.wait()`` and has no effect without it.
- On SIGINT or SIGTERM, ``run`` allows up to ``execution.shutdown_timeout``
  (0.1 seconds by default) for the app to finish. A second signal cancels
  the remaining work immediately.
- Calling ``shutdown()`` allows the same grace period and then closes
  the app. Calling ``close()`` directly skips the grace period.

Cancellation drops queued requests. Recadero stops accepting more work,
waits for entrypoint cleanup and cancels outstanding requests. Cleanup can
extend past the timeout. The :doc:`lifespan` still releases its resources.
``execution.shutdown_check_interval`` controls how often the queue
listener checks for completion while idle.

.. _unhandled-errors:

Run results and unhandled errors
--------------------------------

An errback can handle a missing record and let the job finish successfully.
To require every request to succeed, check both ``result.ok`` and
``result.all_requests_succeeded``. An interrupted run might have no failed
requests simply because some requests never started.

:func:`run <recadero.core.runner.run>`, ``app.wait()`` and ``app.shutdown()``
return a :class:`RunResult <recadero.core.errors.RunResult>`. Use ``app.result``
for a snapshot. The result returned by ``run`` also reports signals.

- ``ok`` is true if the run finished without unhandled errors, interruption,
  timeout or cancellation.
- ``interrupted`` reports a signal, ``timed_out`` an expired timeout and
  ``canceled`` a run that stopped with work outstanding.
- ``all_requests_succeeded`` means ``requests_failed == 0``. A successful
  retry counts as success. Once an attempt starts, its final failure
  counts even if an errback handles it or the caller catches it around
  ``fetch``. An error before admission, such as an invalid initial timeout,
  leaves both ``requests_started`` and ``requests_failed`` unchanged.
- ``requests_started`` counts attempts, including retries. Each attempt that
  leads to another retry increments ``requests_retried``. Only the final
  attempt increments ``requests_succeeded`` or ``requests_failed``.
  Middleware can also end an attempt by returning ``None``.
- ``items_processed`` counts items the pipeline handled without raising,
  including items that middleware stopped. Check your storage layer
  separately if you need a count of committed records.

Recadero records scheduled request failures with no error handler,
errors raised by error handlers and failures while closing resources.
A failure raised by ``fetch`` goes directly to its caller. ``error_counts`` gives
exact counts by context and ``total_errors`` gives their sum. ``errors``
retains the most recent exceptions up to ``execution.max_retained_errors``
(default ``100``). Set it to ``0`` to keep only counts. The app also exposes
``app.errors`` and ``app.error_counts``.

The CLI exits with code ``1`` for unhandled errors by default
(``ErrorPolicy.FAIL``). For completed runs, ``EXECUTION_ON_ERROR=log``
or ``--allow-partial-success`` allows exit code ``0``. See :doc:`/cli`
for all exit codes. Python callers decide how to use the result.

.. _config-hooks:

Custom configuration loaders
----------------------------

Pass ``rule`` and ``should_retry`` directly to ``Client`` or ``Recadero``.
On the app, you can assign these hooks and ``max_live_keys`` before startup or
during lifespan setup.

A loader can populate the ``Config`` dataclasses from a file. Use
:func:`parse_ssl <recadero.config.converters.parse_ssl>` to resolve a CA
bundle path and :func:`parse_exception <recadero.config.converters.parse_exception>`
to resolve dotted exception paths for ``retry.exceptions``.
Both converters raise ``ValueError``
if resolution fails. The built-in environment loader uses the same
converters for ``SESSION_SSL`` and ``SESSION_RETRY_EXCEPTIONS``.

See the `TOML example <https://github.com/darkstussy/recadero/blob/main/examples/third_party_config.py>`_
or use a :ref:`CLI factory <cli-entrypoint-timing>` to load settings
before constructing the app.

API
---

See :class:`Config <recadero.config.models.Config>` for the full list of
settings and :func:`load_config <recadero.config.loader.load_config>`
for the environment loader.
