Local benchmarks
================

Run the `benchmark suite <https://github.com/darkstussy/recadero/blob/main/benchmarks/run.py>`_
from a checkout. It starts an HTTP server on the loopback interface and
runs each sample in a fresh client process. No external API or database
is required.

.. code-block:: bash

   uv run --locked --extra aiohttp python benchmarks/run.py --repeat 3

Each sample sends 1,000 requests with up to 32 active at once. The server
returns a JSON array of 10 records per successful response. A callback
decodes the array and passes each record to a counting pipeline. The ready
queue threshold is twice the concurrency limit.

Scenarios
---------

.. list-table::
   :header-rows: 1
   :widths: 20 80

   * - Scenario
     - Workload
   * - ``baseline``
     - The server responds immediately. The client has no rate limit.
   * - ``latency``
     - The server waits 20 ms per request by default.
   * - ``retry``
     - The first attempt receives ``429`` with ``Retry-After: 1``. The
       client schedules a retry and continues sending other requests.
   * - ``adaptive``
     - The same response also pauses the explicit account limit for one second. The
       :ref:`adaptive limiter <adaptive-rate-limiting>` adjusts the interval
       as subsequent responses arrive.

Both ``429`` scenarios start with a 1 ms interval. The fixed case uses a client
rule and the adaptive case binds the limit to each request. Compare
``requests_during_retry_after`` to see how many additional attempts reached
the server during that second. Requests already in flight can arrive after
the pause begins.

To vary one workload, select a scenario and change its parameters.

.. code-block:: bash

   uv run --locked --extra aiohttp python benchmarks/run.py \
     --scenario latency --requests 5000 --items 20 --concurrency 64 \
     --delay-ms 50 --repeat 3 > results.jsonl

Reading the results
-------------------

The script writes one JSON object per sample, including the Python,
Recadero and aiohttp versions, platform and workload settings.

- ``seconds`` covers ``run(app)``, including HTTP session setup, retries,
  callbacks, pipeline work and shutdown. Process startup and server setup
  are outside the timed section.
- ``requests_per_second`` counts successful requests per elapsed second.
  ``items_per_second`` counts the individual records processed.
- ``retries`` should be one in each ``429`` scenario and zero elsewhere.
  The script exits with an error on unexpected counts or an incomplete run.
- ``peak_rss_mib`` measures the client process's peak resident memory,
  including the interpreter and imports. It excludes the server process.
  It is available on Linux and macOS and reported as ``null`` elsewhere.

Compare repeated runs on the same machine and record the commit and
interpreter version with the results. The server and client still compete
for CPU time. Real API quotas, payloads and storage costs can change
throughput substantially.
