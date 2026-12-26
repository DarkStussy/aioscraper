Contributing
============

Use `uv <https://docs.astral.sh/uv/>`_ to install the project and run its
development tools. For a large change, open an issue first to discuss the
use case and proposed behavior.

Local setup
-----------

.. code-block:: bash

   git clone https://github.com/darkstussy/recadero.git
   cd recadero
   uv sync --extra aiohttp-speedups --extra httpx --extra httpx2 --extra uvloop

Omit ``--extra uvloop`` on Windows. To run the full Python version matrix
locally, use ``uv python install 3.11 3.12 3.13 3.14 3.15``.

To enable the repository's Git hooks, install ``prek`` or ``pre-commit``.
For example, with ``prek`` run the following commands.

.. code-block:: bash

   uv tool install prek
   prek install

Tests and code quality
----------------------

.. code-block:: bash

   uv run pytest
   uv run ruff check .
   uv run ruff format --check .
   uv run basedpyright recadero tests

Some integration tests open local sockets. Allow loopback connections
when running them in a sandbox. The project keeps its linting and typing
settings in ``.ruff.toml`` and ``pyrightconfig.json``.

Documentation
-------------

Build the HTML with Sphinx and check the Python snippets in the README
and guides. The following commands mirror the documentation workflow.

.. code-block:: bash

   uv run --python 3.12 --isolated --with-requirements docs/requirements.txt \
     --extra aiohttp --extra httpx --extra httpx2 \
     sphinx-build -W -b html docs docs/_build/html
   uv run --python 3.11 --extra aiohttp --extra httpx --extra httpx2 pytest -q tests/test_docs.py

Open ``docs/_build/html/index.html`` to review the result. The tests
compile the snippets, check Recadero imports and run examples from the
README, quickstart and guides against a local HTTP server.

CI also runs the :doc:`benchmarks` with a small workload and verifies two
passes of the :doc:`catalog` example. For the latter, set
``RECADERO_TEST_POSTGRES_DSN`` to a test database where your user can create
schemas. The test removes its own schema after the run. Without the
variable, pytest skips this integration test.

.. code-block:: bash

   uv run --extra aiohttp --extra httpx --extra httpx2 --with "asyncpg>=0.30,<1" \
     pytest -q tests/test_catalog_sync.py
   uv run --extra aiohttp python benchmarks/run.py --requests 20 --items 2 --concurrency 4

Submitting changes
------------------

Keep commits focused. Describe the problem and how the change affects
users. Include tests for new behavior and update the relevant guides.

By submitting a contribution, you agree to license it under the project's
`MIT License <https://github.com/darkstussy/recadero/blob/main/LICENSE>`_.
