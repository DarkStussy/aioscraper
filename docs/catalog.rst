Sync a catalog to PostgreSQL
============================

The `catalog worker <https://github.com/darkstussy/recadero/blob/main/examples/catalog_sync.py>`_
reads a page of products, writes rows in batches and follows the cursor to
the next page. The `sample API <https://github.com/darkstussy/recadero/blob/main/examples/catalog_api.py>`_
serves 25 products on the loopback interface. Save both scripts in the
same directory and install Recadero and the PostgreSQL driver.

.. code-block:: bash

   pip install "recadero[aiohttp]" "asyncpg>=0.30,<1"

Set up a local database
-----------------------

Use an empty test database. The worker creates ``catalog_products`` and
updates existing rows with matching IDs. If you have Docker, start a
disposable PostgreSQL instance in a separate terminal. Stopping this
container discards the database.

.. code-block:: bash

   docker run --rm -p 127.0.0.1:55432:5432 \
     -e POSTGRES_PASSWORD=demo -e POSTGRES_DB=catalog postgres:17-alpine

Start the sample API
--------------------

In a second terminal, start the HTTP server.

.. code-block:: bash

   python catalog_api.py

The server listens on ``http://127.0.0.1:8080/products``. Each response
contains an ``items`` array and a ``next_cursor``. A null cursor marks the
last page. To use another API with this format, set ``CATALOG_URL`` to
the first page's URL.

.. code-block:: json

   {
     "items": [{"id": 1, "name": "Product 1", "price_cents": 101}],
     "next_cursor": "1"
   }

Run the sync
------------

In a third terminal, use the test connection URL below or supply your own
``CATALOG_DSN``.

.. code-block:: bash

   export CATALOG_DSN=postgresql://postgres:demo@127.0.0.1:55432/catalog
   recadero catalog_sync.py

Check the result with ``psql``.

.. code-block:: bash

   psql "$CATALOG_DSN" -c 'SELECT count(*), sum(price_cents) FROM catalog_products'

Expect 25 rows and a total of 2,825 cents. Run the sync again. The row
count stays at 25 because ``ON CONFLICT (id) DO UPDATE`` updates the name
and price of each existing product.

What happens during a run
--------------------------

1. The :doc:`lifespan <concepts/lifespan>` opens a connection and registers
   a shared ``SaveProducts`` pipeline.
2. The callback sends each product to the :doc:`pipeline <concepts/pipelines>`.
   After processing a page it queues the next request with the returned cursor.
   A repeated cursor fails the request to prevent an endless loop.
3. The sample API returns six products per full page. The worker writes ten
   rows per batch, so batches can span pages. A lock serializes access to
   the connection and buffer.
4. Recadero calls ``SaveProducts.close()`` to flush the last five rows before
   the lifespan closes the connection.

Each call to ``executemany`` commits one batch. If a later page fails, earlier
batches remain in the database, and shutdown still flushes buffered rows.
Check the exit code and rerun the sync after fixing the failure.
The worker keeps products that disappear from the API.
