Recadero
========

Recadero is an asyncio framework for collecting data from HTTP APIs in bulk.
It combines a priority queue, concurrency limits, rate limiting and retries
with a choice of :doc:`HTTP backends <backends>`. Applications run from
the :doc:`command line <cli>` or on an existing asyncio event loop.

How a run works
---------------

1. An **entrypoint** queues requests. Each request can specify a callback
   to handle the response.
2. Recadero takes ready requests in priority order, applies the rate and
   concurrency limits and sends them through your HTTP client. It schedules
   retries for transient failures.
3. A **callback** reads the response. It can queue the next page, request
   details for each ID or pass records to a **pipeline** for storage.
4. Once the entrypoints finish and all requests complete, Recadero closes the
   pipelines. The CLI reports an exit code. In Python, ``await run(app)``
   returns a :class:`RunResult <recadero.core.errors.RunResult>` with request,
   item and error counts.

Start with :doc:`installation` and :doc:`quickstart` to fetch repository
statistics from GitHub.

Common tasks
------------

- :doc:`Sync a paginated catalog to PostgreSQL <catalog>`.
- :ref:`Set different limits for each API <rate-limit-config>` or
  :ref:`slow down automatically after a 429 <adaptive-rate-limiting>`.
- :doc:`Handle failed requests <concepts/callbacks>` and
  :ref:`check whether a batch completed <unhandled-errors>`.
- :doc:`Process records in a pipeline <concepts/pipelines>` or
  :ref:`stream a large response <response-body>`.
- :doc:`Run inside an asyncio service <concepts/lifespan>` and
  :ref:`reuse its HTTP client <own-http-client>`.

.. note::
   Recadero is in beta. Pin the version you deploy and review the
   :doc:`changelog` before upgrading.

.. toctree::
   :maxdepth: 2
   :caption: Getting started

   installation
   quickstart
   cli

.. toctree::
   :maxdepth: 2
   :caption: Guides

   catalog
   concepts/config
   concepts/endpoints
   concepts/callbacks
   concepts/pipelines
   concepts/middlewares
   concepts/wiring
   concepts/lifespan
   backends
   benchmarks

.. toctree::
   :maxdepth: 2
   :caption: Reference

   api
   compatibility
   changelog
   contributing

.. toctree::
   :caption: Project links

   GitHub <https://github.com/darkstussy/recadero>
   PyPI <https://pypi.org/project/recadero>
