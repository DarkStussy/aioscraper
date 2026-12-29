A CLI app with a pipeline
=========================

This version of the :doc:`quickstart` runs from the command line. It sends
records from a callback to a pipeline that prints a total at shutdown.
Save the code as ``app.py``.

.. code-block:: python

   from dataclasses import dataclass

   from recadero import Pipeline, Recadero, Request, Response, ScheduleRequest

   app = Recadero()
   repos = ("python/cpython", "django/django", "pallets/flask")


   @dataclass
   class RepoStats:
       name: str
       stars: int


   @app.entrypoint
   async def fetch_repos(schedule_request: ScheduleRequest):
       for name in repos:
           await schedule_request(
               Request(f"https://api.github.com/repos/{name}", callback=parse_repo)
           )


   async def parse_repo(response: Response, pipeline: Pipeline):
       repo = await response.json()
       await pipeline(RepoStats(repo["full_name"], repo["stargazers_count"]))


   @app.pipeline(RepoStats)
   class StarCount:
       def __init__(self):
           self.count = 0
           self.total = 0

       async def put_item(self, item: RepoStats) -> RepoStats:
           self.count += 1
           self.total += item.stars
           print(item.name, item.stars)
           return item

       async def close(self):
           print(f"{self.count}/{len(repos)} repositories, {self.total} stars")

Run the batch
-------------

From the directory containing ``app.py``, run the following command.

.. code-block:: bash

   recadero app --concurrent-requests 2

The CLI imports ``app.py`` and starts the ``app`` instance. You should see
one line per repository, then a summary starting with ``3/3 repositories``.
The counts can change, and the lines may appear in any order. The CLI also
writes log messages to stderr. Pass ``--no-log`` to turn them off.

How the total is calculated
---------------------------

- Recadero calls ``fetch_repos`` and supplies ``schedule_request``
  :doc:`by parameter name <concepts/wiring>`. Each call queues a request and
  returns as soon as the queue accepts it. The CLI flag allows two requests
  to run at once.
- For each successful response, ``parse_repo`` reads the JSON and passes
  a ``RepoStats`` instance to ``pipeline``.
- ``@app.pipeline(RepoStats)`` registers one ``StarCount`` instance for
  the whole run. Its ``put_item`` method updates the totals and returns
  the item so another pipeline can process it.
- Recadero calls ``close`` once during shutdown. Even a partial run can
  print a summary, so check the repository count and the exit code.

What happens if a request fails?
--------------------------------

Try adding a nonexistent repository to ``repos``. A ``404`` skips
``parse_repo`` and the other requests continue. If the original three succeed,
the summary covers three of four repositories and the command exits with code ``1``.

Recadero retries transient failures such as timeouts and ``503`` responses
up to three times by default. A ``404`` is outside the default retry list.
You can :doc:`add an errback <concepts/callbacks>` if a missing repository
is an expected outcome.

Run from Python
---------------

Save this second file as ``report.py`` next to ``app.py`` and run
``python report.py``. The script checks how many records
reached the pipeline, so it can also flag failures handled by an errback.

.. code-block:: python

   import asyncio

   from recadero import run

   from app import app, repos


   async def main():
       result = await run(app)
       if result.items_processed != len(repos):
           print(f"Received {result.items_processed} of {len(repos)} records")
       return 0 if result.ok and result.items_processed == len(repos) else 1


   if __name__ == "__main__":
       raise SystemExit(asyncio.run(main()))

This check works because each repository should produce exactly one record.
For other workloads, see :ref:`run results <unhandled-errors>`.

Next steps
----------

- :ref:`Limit the request rate <rate-limit-config>` to match an API's quota.
- :ref:`Request the next page <pagination>` from a callback.
- :doc:`Describe an API with typed endpoints <concepts/endpoints>`.
- :doc:`Write a catalog to PostgreSQL in batches <catalog>`.
- :doc:`Save records in a pipeline <concepts/pipelines>` or
  :doc:`manage shared resources <concepts/lifespan>`.
