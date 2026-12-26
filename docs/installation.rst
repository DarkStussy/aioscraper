Installation
============

Recadero requires Python 3.11 or later and an HTTP client. Install
Recadero from `PyPI <https://pypi.org/project/recadero/>`_ with the
``aiohttp`` extra to run the :doc:`quickstart`.

.. code-block:: bash

   pip install "recadero[aiohttp]"

Choosing an HTTP client
-----------------------

If you already use ``httpx`` or ``httpx2``, install the matching extra.
For per-request proxies or redirect limits, choose ``aiohttp``.
See :doc:`backends` for the full comparison.

.. code-block:: bash

   pip install "recadero[httpx]"
   # or
   pip install "recadero[httpx2]"

The base package leaves the choice of HTTP client to you. If several are
installed, Recadero checks for ``aiohttp``, then ``httpx``, then ``httpx2``.
Set ``SESSION_HTTP_BACKEND`` to select one explicitly.

.. code-block:: bash

   pip install "recadero[aiohttp,httpx]"
   export SESSION_HTTP_BACKEND=httpx

You can also :ref:`pass in a client <own-http-client>` to reuse an existing
connection pool.

Optional extras
---------------

- ``aiohttp-speedups`` installs ``aiohttp`` with its optional DNS and
  compression dependencies.
- ``uvloop`` lets the :doc:`cli` use the uvloop event loop on Linux and
  macOS. Install it alongside your HTTP client and pass ``--uvloop`` to
  the command, for example ``recadero app --uvloop``.

.. code-block:: bash

   pip install "recadero[aiohttp-speedups,uvloop]"
