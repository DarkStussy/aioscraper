Quickstart
==========

Follow :doc:`installation` first. To get the star count of a GitHub repository
in an async function, open a client and await the result.

.. code-block:: python

   async with Client() as client:
       count = await client.fetch(stars, "python/cpython")
       print(count)

``stars`` is a function that describes the request and how to read the response.
It returns a ``Call[int]``, so ``count`` is an integer. Pass the function and its
arguments separately. Recadero calls the function again for each attempt.

Fetch several repositories
--------------------------

Share one client across tasks so they use the same HTTP session, rate limits
and concurrency budget. Save the complete example as ``stars.py``.

.. literalinclude:: ../examples/stars.py
   :language: python
   :start-at: import asyncio

.. code-block:: bash

   python stars.py

Expect one line per repository, in any order, followed by a summary such as
``3/3 repositories, 123456 stars``. The counts change over time.

``each`` runs up to two calls to ``collect`` at a time and waits for them to
finish. Each call saves its own result. For a large input, pass a lazy
iterable and write each result to storage as it arrives. See
:ref:`bounded-each` for an example with a million IDs.

Handle a missing repository
---------------------------

Try adding a nonexistent repository to ``repos``. GitHub returns a ``404``,
``fetch`` raises ``HTTPException`` and ``collect`` prints ``Skipped``. The other
repositories still contribute to the total.

Recadero retries transient failures such as timeouts and ``503`` responses up
to three times by default. The 30-second timeout covers one repository,
including time in the queue, retries and parsing. If that timeout expires
or another error escapes ``collect``, ``each`` cancels the remaining work and
raises an ``ExceptionGroup``. The script skips the summary.

Next steps
----------

- :doc:`Follow pages and set limits per account <concepts/client>`.
- :ref:`Adjust the request rate automatically <adaptive-rate-limiting>`.
- :doc:`Define several methods on one API class <concepts/endpoints>`.
- :doc:`Run the same batch from the CLI with a pipeline <application>`.
