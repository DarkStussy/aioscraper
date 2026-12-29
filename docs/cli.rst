Command line
============

Run the :doc:`example app <application>` from the directory containing ``app.py``.

.. code-block:: bash

   recadero app

The CLI accepts a file path or a Python module name. By default it looks
for ``app``. Use ``:name`` to select another attribute.

.. code-block:: bash

   recadero app.py
   recadero mypkg.jobs:daily_sync
   recadero mypkg.jobs:make_app

.. _cli-entrypoint-timing:

Instance or factory
-------------------

The selected attribute can be a :class:`Recadero <recadero.core.app.Recadero>`
instance or a function that returns one. The CLI calls the function without
arguments and awaits it if you used ``async def``.

A module-level ``app = Recadero()`` reads the environment during import.
Use a factory to defer setup until the CLI calls it. For example, save the
following as ``jobs.py`` and run ``recadero jobs:make_app``.

.. code-block:: python

   from recadero import Recadero, Request, Response, ScheduleRequest
   from recadero.config import Config, SchedulerConfig


   async def show_status(response: Response):
       print(response.url, response.status)


   async def check_repos(schedule_request: ScheduleRequest):
       for name in ("python/cpython", "django/django"):
           await schedule_request(
               Request(f"https://api.github.com/repos/{name}", callback=show_status)
           )


   def make_app() -> Recadero:
       config = Config(scheduler=SchedulerConfig(concurrent_requests=4))
       return Recadero(check_repos, config=config)

For connections that need cleanup, use a :doc:`/concepts/lifespan`.

.. _cli-configuration:

Configuration
-------------

``Recadero()`` reads environment variables at construction time and uses
the defaults for missing values. ``Recadero(config=...)`` uses the supplied
configuration. In either case, explicit CLI options take precedence.
See :doc:`/concepts/config` for examples and defaults.

CLI flags
~~~~~~~~~

- ``--concurrent-requests N`` limits the number of active attempts across all
  groups. It overrides ``SCHEDULER_CONCURRENT_REQUESTS``.
- ``--pending-requests N`` sets the number of attempts that can wait inside
  the scheduler. It overrides ``SCHEDULER_PENDING_REQUESTS``.
- ``--allow-partial-success`` overrides ``EXECUTION_ON_ERROR`` for completed
  runs with :ref:`unhandled errors <unhandled-errors>`.
- ``--uvloop`` runs the app on uvloop. Install the :doc:`uvloop extra <installation>` first.
- ``--log`` enables CLI logging setup (the default). ``--no-log`` skips it.
- ``--log-level`` sets the CLI logging level to ``DEBUG``, ``INFO`` (default),
  ``WARNING``, ``ERROR`` or ``CRITICAL``. ``EXECUTION_LOG_LEVEL`` controls
  the severity of the run timeout message separately.

Exit codes
~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 15 85

   * - Code
     - Outcome
   * - ``0``
     - The run finished without unhandled errors, or the policy allowed partial success.
   * - ``1``
     - The run recorded unhandled errors under the default policy, an entrypoint raised
       an exception, or code canceled the run.
   * - ``124``
     - The execution timeout expired.
   * - ``130``
     - SIGINT or SIGTERM interrupted the run. This takes precedence over other outcomes.

``--allow-partial-success`` only affects completed runs. An exception from
an entrypoint still exits with code ``1``. An errback that returns
normally handles the error, so a failed request can still leave the
exit code at ``0``.

Running without the CLI
-----------------------

Use :func:`run <recadero.core.runner.run>` to get a
:class:`RunResult <recadero.core.errors.RunResult>` and decide which
outcomes your application accepts. Save this example next to ``app.py`` from
:doc:`application`. It requires every request to succeed, including those
with an errback.

.. code-block:: python

   import asyncio

   from recadero import run

   from app import app


   async def main():
       result = await run(app)
       return 0 if result.ok and result.all_requests_succeeded else 1


   if __name__ == "__main__":
       raise SystemExit(asyncio.run(main()))

By default, ``run`` handles SIGINT and SIGTERM and reports them through
``result.interrupted``. Overlapping runs on the same loop share signal
handlers. The last run restores previous handlers, except those installed
with ``loop.add_signal_handler``. If your application manages signals,
pass ``install_signal_handlers=False``.

Environment variables
---------------------

These variables also apply to Python apps that construct ``Recadero()``
or call :func:`load_config <recadero.config.loader.load_config>`. Use seconds
for durations, bytes for body sizes and comma-separated lists for retry
methods, statuses and exception paths.

:class:`SessionConfig <recadero.config.models.SessionConfig>`
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

- ``SESSION_REQUEST_TIMEOUT`` → ``timeout``
- ``SESSION_SSL`` → ``ssl``
- ``SESSION_PROXY`` → ``proxy`` (:ref:`docs <proxy-config>`)
- ``SESSION_TRUST_ENV`` → ``trust_env`` (:ref:`docs <proxy-config>`)
- ``SESSION_HTTP_BACKEND`` → ``http_backend``
- ``SESSION_MAX_RESPONSE_BODY_SIZE`` → ``max_response_body_size``
  (use ``0``, ``none`` or ``unlimited`` to disable the :ref:`limit <body-limits>`)
- ``SESSION_MAX_ERROR_BODY_SIZE`` → ``max_error_body_size`` (:ref:`docs <body-limits>`)
- ``SESSION_BUFFER_BODY`` → ``buffer_body`` (:ref:`docs <body-buffering>`)

:class:`RequestRetryConfig <recadero.config.models.RequestRetryConfig>`
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

See :ref:`retry-config`.

- ``SESSION_RETRY_ENABLED`` → ``enabled``
- ``SESSION_RETRY_ATTEMPTS`` → ``attempts``
- ``SESSION_RETRY_BACKOFF`` → ``backoff``
- ``SESSION_RETRY_BASE_DELAY`` → ``base_delay``
- ``SESSION_RETRY_MAX_DELAY`` → ``max_delay``
- ``SESSION_RETRY_MAX_RETRY_AFTER`` → ``max_retry_after``
- ``SESSION_RETRY_STATUSES`` → ``statuses``
- ``SESSION_RETRY_EXCEPTIONS`` → ``exceptions``
- ``SESSION_RETRY_METHODS`` → ``methods``

:class:`RateLimitConfig <recadero.config.models.RateLimitConfig>`
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

See :ref:`rate-limit-config`.

Set ``SESSION_RATE_LIMIT_PER_GROUP=true`` before setting a positive
``SESSION_RATE_LIMIT_GROUP_CONCURRENCY``.

- ``SESSION_RATE_LIMIT_PER_GROUP`` → ``per_group``
- ``SESSION_RATE_LIMIT_INTERVAL`` → ``default_interval``
- ``SESSION_RATE_LIMIT_CLEANUP_TIMEOUT`` → ``cleanup_timeout``
- ``SESSION_RATE_LIMIT_GROUP_CONCURRENCY`` → ``group_concurrency``
- ``SESSION_RATE_LIMIT_RESPECT_RETRY_AFTER`` → ``respect_retry_after`` for fixed-rate groups

:class:`AdaptiveRateLimitConfig <recadero.config.models.AdaptiveRateLimitConfig>`
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

See :ref:`adaptive-rate-limiting`.

Set both ``SESSION_RATE_LIMIT_PER_GROUP=true`` and
``SESSION_RATE_LIMIT_ADAPTIVE_ENABLED=true`` to use the following options.
Recadero ignores these options while adaptive rate limiting is off.

- ``SESSION_RATE_LIMIT_ADAPTIVE_ENABLED`` → enables ``rate_limit.adaptive``
- ``SESSION_RATE_LIMIT_ADAPTIVE_MIN_INTERVAL`` → ``min_interval``
- ``SESSION_RATE_LIMIT_ADAPTIVE_MAX_INTERVAL`` → ``max_interval``
- ``SESSION_RATE_LIMIT_ADAPTIVE_INCREASE_FACTOR`` → ``increase_factor``
- ``SESSION_RATE_LIMIT_ADAPTIVE_DECREASE_STEP`` → ``decrease_step``
- ``SESSION_RATE_LIMIT_ADAPTIVE_SUCCESS_THRESHOLD`` → ``success_threshold``
- ``SESSION_RATE_LIMIT_ADAPTIVE_EWMA_ALPHA`` → ``ewma_alpha``
- ``SESSION_RATE_LIMIT_ADAPTIVE_RESPECT_RETRY_AFTER`` → ``respect_retry_after``
- ``SESSION_RATE_LIMIT_ADAPTIVE_INHERIT_RETRY_TRIGGERS`` → ``inherit_retry_triggers``

:class:`SchedulerConfig <recadero.config.models.SchedulerConfig>`
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

- ``SCHEDULER_CONCURRENT_REQUESTS`` → ``concurrent_requests``
- ``SCHEDULER_CONCURRENT_HANDLERS`` → ``concurrent_handlers`` (:ref:`handler-fetch`)
- ``SCHEDULER_PENDING_REQUESTS`` → ``pending_requests``
- ``SCHEDULER_CLOSE_TIMEOUT`` → ``close_timeout``
- ``SCHEDULER_READY_QUEUE_MAX_SIZE`` → ``ready_queue_max_size`` (:ref:`queue limits <scheduler-config>`)

:class:`ExecutionConfig <recadero.config.models.ExecutionConfig>`
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

- ``EXECUTION_TIMEOUT`` → ``timeout``
- ``EXECUTION_SHUTDOWN_TIMEOUT`` → ``shutdown_timeout``
- ``EXECUTION_SHUTDOWN_CHECK_INTERVAL`` → ``shutdown_check_interval``
- ``EXECUTION_ON_ERROR`` → ``on_error`` (``fail`` or ``log``)
- ``EXECUTION_MAX_RETAINED_ERRORS`` → ``max_retained_errors`` (:ref:`docs <unhandled-errors>`)
- ``EXECUTION_LOG_LEVEL`` → ``log_level``

:class:`PipelineConfig <recadero.config.models.PipelineConfig>`
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

- ``PIPELINE_STRICT`` → ``strict``
