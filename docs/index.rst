Recadero
========

Recadero collects data from HTTP APIs with asyncio. Define a request and
a parser once, then await the parsed value wherever you need it.

.. code-block:: python

   async with Client() as client:
       count = await client.fetch(stars, "python/cpython")

Start with :doc:`installation` and the :doc:`quickstart` for the complete
example, including the ``stars`` endpoint and a batch of repositories.

Tasks that share a :doc:`client <concepts/client>` share its HTTP session,
priority queue, rate limits and retries. Recadero sends requests through
:doc:`aiohttp, httpx or httpx2 <backends>`. A failed call raises an exception
where you await it.

For jobs that run from the :doc:`command line <cli>`, a :doc:`Recadero
application <application>` can also route results to callbacks and records
to pipelines. Its :ref:`entrypoints <entrypoint-fetch>` can await endpoints
on the same scheduler.

Common tasks
------------

- :ref:`Process a large input with bounded concurrency <bounded-each>`.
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
   concepts/client
   concepts/endpoints
   concepts/account-api

.. toctree::
   :maxdepth: 2
   :caption: Guides

   concepts/config
   application
   cli
   catalog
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
