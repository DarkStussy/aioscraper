Configuration
=============

``Recadero()`` reads :ref:`environment variables <cli-configuration>`
when you create the app. To set values in Python, pass a
:class:`Config <recadero.config.models.Config>` instance. Unspecified fields
then use their dataclass defaults. CLI flags take precedence in both cases.

For example, this configuration allows up to 32 simultaneous requests
across all hosts, with up to four per host and a 250 ms interval between
requests to the same host.

.. code-block:: python

   from recadero import Recadero
   from recadero.config import Config, RateLimitConfig, SchedulerConfig, SessionConfig

   config = Config(
       session=SessionConfig(
           timeout=20,
           rate_limit=RateLimitConfig(
               per_group=True,
               default_interval=0.25,
               group_concurrency=4,
           ),
       ),
       scheduler=SchedulerConfig(concurrent_requests=32, ready_queue_max_size=1000),
   )
   app = Recadero(config=config)

.. _scheduler-config:

Concurrency and queue size
--------------------------

``SchedulerConfig`` controls how much work the app can accept and run.

- ``concurrent_requests`` (default ``64``) limits active attempts across
  all groups. A request occupies its slot through middleware, the callback
  or errback and any pipeline work the handler awaits.
- ``pending_requests`` (default ``1``) limits attempts waiting inside the
  scheduler for an active slot.
- ``ready_queue_max_size`` (default ``0``, unlimited) controls how far
  entrypoints can get ahead of the scheduler. At the threshold,
  ``await schedule_request(...)`` in an entrypoint waits until space opens.
  Delayed requests and requests waiting for their group also count.
  Callbacks, middleware and retries can still add work above the threshold.

The ready queue processes lower ``Request.priority`` values first. Equal
priorities follow scheduling order. A delayed request or retry joins the
ready queue with its original priority when its delay expires. Rate limits
and response times can still change the order in which requests finish.

.. _rate-limit-config:

Rate limiting
-------------

Use ``session.rate_limit`` to control how often the scheduler starts work.
If responses are fast, even a small concurrency limit can allow many requests
per second.

- ``default_interval`` sets the delay in seconds between requests.
  The default of ``0.0`` allows immediate dispatch.
- With ``per_group=False`` (the default), the interval applies across
  the run. Set ``per_group=True`` to track each hostname separately.
- ``group_concurrency`` limits active attempts per group. It requires
  ``per_group=True`` and defaults to ``0`` for no separate limit.
  Groups share the global limit. A group can use fewer slots than its
  limit if other groups already occupy them.
- ``cleanup_timeout`` controls how long idle groups stay in memory
  (60 seconds by default).
- ``adaptive`` enables :ref:`adaptive rate limiting <adaptive-rate-limiting>`
  for groups. The default is ``None``.

Custom grouping
~~~~~~~~~~~~~~~

If two endpoints on the same host have different quotas, pass a ``group_by``
function to ``Recadero`` and enable ``per_group``. Give each quota its own
key and return the interval in seconds for that group.

.. code-block:: python

   from yarl import URL

   from recadero import Recadero, Request
   from recadero.config import Config, RateLimitConfig, SessionConfig
   from recadero.types import GroupPolicy


   def group_by(request: Request) -> GroupPolicy:
       url = URL(request.url)
       if url.path.startswith("/reports/"):
           return GroupPolicy(key=(url.host, "reports"), interval=1.0, concurrency=2)
       return GroupPolicy(key=(url.host, "other"), interval=0.1)


   limits = RateLimitConfig(per_group=True, group_concurrency=8)
   app = Recadero(config=Config(session=SessionConfig(rate_limit=limits)), group_by=group_by)

With custom grouping, ``GroupPolicy.interval`` replaces ``default_interval``.
Omitting ``concurrency`` uses ``group_concurrency``. Setting it to ``0``
removes the per-group cap. Recadero ignores ``group_by`` when ``per_group``
is false. Return consistent settings for each key. Recadero takes the
interval and concurrency from the first request that creates the group.

``GroupPolicy`` takes keyword arguments. Its key must be hashable, its
interval finite and nonnegative, and its concurrency a nonnegative integer
or ``None``. A hook that raises or returns an invalid policy fails the run
with :class:`~recadero.exceptions.RecaderoError`.

For a call to an :doc:`endpoint <endpoints>`, Recadero also calls the hook
with each request the endpoint builds. If its key has changed, the attempt moves
to that group.

.. _adaptive-rate-limiting:

Adaptive rate limiting
~~~~~~~~~~~~~~~~~~~~~~

Enable adaptive rate limiting to slow down a group after errors and gradually
speed it up again. Each group starts at its configured interval and keeps
its own history.

.. code-block:: python

   from recadero.config import AdaptiveRateLimitConfig, RateLimitConfig

   limits = RateLimitConfig(
       per_group=True,
       default_interval=0.1,
       adaptive=AdaptiveRateLimitConfig(),
   )

By default the limiter uses the statuses and exception types in the
:ref:`retry configuration <retry-config>`, even when retries are disabled.
Add triggers with ``custom_trigger_statuses`` and
``custom_trigger_exceptions``. Set ``inherit_retry_triggers=False`` to
use only those custom triggers. Without any triggers, every outcome counts
as a success for the limiter.

When a response or transport error matches a trigger, the limiter multiplies
the interval by ``increase_factor`` (default ``2.0``). A burst of errors
counts once. Results from requests already in flight at the time of the
increase leave the new interval and success count unchanged.

Other outcomes count as successes. Starting with the fifth consecutive
success (``success_threshold``), each success reduces the interval by
``decrease_step`` (default ``0.01`` seconds). A new failure resets the
count. For example, with the settings above and one request at a time,
the interval changes as follows.

.. code-block:: text

   Request   Outcome    Streak   Interval
   -------   -------    ------   --------
   #1        429        -        0.100s → 0.200s (×2)
   #2        503        -        0.200s → 0.400s (×2)
   #3        200        1        0.400s (below the threshold)
   #4-#6     200        2-4      0.400s
   #7        200        5        0.400s → 0.390s (-0.01)
   #8        200        6        0.390s → 0.380s (-0.01)
   #9        503        -        0.380s → 0.760s (×2), streak back to 0

The limiter keeps the adjusted interval between ``min_interval`` (0.001 s)
and ``max_interval`` (5 s). If the initial interval is zero, the first
outcome raises it to the minimum. Set ``min_interval`` to the shortest
interval the API allows. The limiter also tracks average latency with
``ewma_alpha`` (default ``0.3``, range 0 to 1) for metrics only.

With ``respect_retry_after=True`` (the default), a matching ``429`` or
``503`` with a positive :ref:`Retry-After <retry-after>` also pauses
unsent requests in that group, including retries. They wait without using
scheduler slots. The pause and the interval increase apply independently.

Requests already with the HTTP client continue, including redirects and
waits for a connection. See :ref:`middleware-pause` for how a pause affects
middleware.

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
the policy to failures from the HTTP client and :doc:`request middleware
<middlewares>`. A retry goes back into the queue with a delay. The failed
attempt skips both handlers. Errors raised inside a callback go directly
to the errback. Scheduling the same request object twice gives each send
its own retry count.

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

Pass ``should_retry`` to ``Recadero`` to inspect the exception and the
number of retries so far. For example, an API might report a rate limit
in its error message.

.. code-block:: python

   from recadero import Recadero, Request
   from recadero.exceptions import HTTPException


   def should_retry(request: Request, exc: Exception, retries: int) -> bool | None:
       if isinstance(exc, HTTPException) and "rate limit" in exc.message:
           return True

       return None


   app = Recadero(should_retry=should_retry)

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
``True`` allows the policy to retry it, ``False`` disables retries and
``None`` uses ``methods``. The following example assumes that the server
deduplicates requests with the same idempotency key.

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

``max_retry_after`` (``SESSION_RETRY_MAX_RETRY_AFTER``) caps the wait at
600 seconds by default. It also caps the group pause under
:ref:`adaptive rate limiting <adaptive-rate-limiting>`, even with retries
disabled. A delayed retry keeps the run active until the attempt completes
or the run stops.

.. _own-http-client:

Using an existing HTTP client
-----------------------------

Pass an ``aiohttp.ClientSession``, ``httpx.AsyncClient`` or
``httpx2.AsyncClient`` as ``http_client`` to share a service's connection
pool, headers, cookies and authentication. The following example reuses
the entrypoint from the :doc:`/quickstart`.

.. code-block:: python

   from aiohttp import ClientSession
   from recadero import Recadero, run

   from app import RepoStats, StarCount, fetch_repos


   async def collect(client: ClientSession):
       worker = Recadero(fetch_repos, http_client=client)
       worker.pipeline.add(RepoStats, StarCount())
       return await run(worker, install_signal_handlers=False)

The client selects the backend. A conflicting ``session.http_backend``
raises :class:`RecaderoError <recadero.exceptions.RecaderoError>`.
The caller closes the client and controls its pool size, timeout,
SSL, proxy, environment and redirect settings. Recadero still enforces
the configured concurrency, rate limits, retries and body limits.
Per-request options such as ``Request.timeout`` still apply.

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
The retry policy covers connection failures during that read, and the
adaptive limiter measures latency through the final byte.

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
  retry counts as success. A failure handled by an errback still counts
  as a failed request.
- ``requests_started`` counts attempts, including retries. Each attempt that
  leads to another retry increments ``requests_retried``. Only the final
  attempt increments ``requests_succeeded`` or ``requests_failed``.
  Middleware can also end an attempt by returning ``None``.
- ``items_processed`` counts items the pipeline handled without raising,
  including items that middleware stopped. Check your storage layer
  separately if you need a count of committed records.

Recadero records request failures with no errback, errors raised by
errbacks and failures while closing resources. ``error_counts`` gives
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

Pass the functions ``group_by`` and ``should_retry`` directly to ``Recadero``.
You can also assign them on the app before the run starts, including
during lifespan setup.

A loader can populate the ``Config`` dataclasses from a file. Use
:func:`parse_ssl <recadero.config.converters.parse_ssl>` to resolve a CA
bundle path and :func:`parse_exception <recadero.config.converters.parse_exception>`
to resolve dotted exception paths for ``retry.exceptions`` and
``adaptive.custom_trigger_exceptions``. Both converters raise ``ValueError``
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
