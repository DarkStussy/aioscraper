Pipelines
=========

Use a pipeline when several callbacks need to store or transform the same
kind of record. Calling ``await pipeline(item)`` runs the pipelines
registered for ``type(item)`` in order. A subclass needs its own registration.

Each pipeline implements two async methods from
:class:`BasePipeline <recadero.types.pipeline.BasePipeline>`. Return the item
from ``put_item`` so the next pipeline receives it. Use ``close`` to flush
buffers or release resources. Recadero calls ``close`` once per instance,
even if several types share it.

Saving records
--------------

The :doc:`CLI example </application>` uses ``@app.pipeline(RepoStats)`` to create an
instance when Python defines the class. The decorator forwards any extra
arguments to its constructor. Use ``app.pipeline.add`` to register an
existing instance, for example after opening a database connection in a
:doc:`lifespan`.

This example stores repository names and star counts in a dictionary.
The callback only needs to know how to build a record.

.. code-block:: python

   from dataclasses import dataclass

   from recadero import Pipeline, Recadero, Request, Response, ScheduleRequest

   app = Recadero()
   stars = {}


   @dataclass
   class RepoStats:
       name: str
       stars: int


   class SaveStats:
       def __init__(self, store: dict[str, int]):
           self.store = store

       async def put_item(self, item: RepoStats) -> RepoStats:
           self.store[item.name] = item.stars
           return item

       async def close(self):
           print(f"Stored {len(self.store)} repositories")


   app.pipeline.add(RepoStats, SaveStats(stars))


   @app.entrypoint
   async def fetch_repos(schedule_request: ScheduleRequest):
       for name in ("python/cpython", "django/django"):
           await schedule_request(
               Request(f"https://api.github.com/repos/{name}", callback=parse_repo)
           )


   async def parse_repo(response: Response, pipeline: Pipeline):
       data = await response.json()
       await pipeline(RepoStats(data["full_name"], data["stargazers_count"]))

Callbacks can call the same pipeline concurrently. Recadero preserves the
order of steps for each item. If a database client allows only one write
at a time, use a lock or a connection pool.

See the :doc:`catalog sync </catalog>` for a working PostgreSQL example
that batches writes and flushes the remaining rows on shutdown.

Pipeline middleware
-------------------

Register ``pre`` and ``post`` functions to process a particular item type
before and after its pipelines. A global middleware factory can request
:doc:`dependencies <wiring>` and returns a wrapper for all item types.

.. code-block:: python

   from time import monotonic

   from recadero.types import ItemHandler


   @app.pipeline.middleware("pre", RepoStats)
   async def normalize(item: RepoStats) -> RepoStats:
       item.name = item.name.lower()
       return item


   @app.pipeline.middleware("post", RepoStats)
   async def report(item: RepoStats) -> RepoStats:
       print("Saved", item.name)
       return item


   @app.pipeline.global_middleware
   def time_items():
       async def middleware(handler: ItemHandler, item):
           started = monotonic()
           try:
               return await handler(item)
           finally:
               print(f"{type(item).__name__} took {monotonic() - started:.3f}s")

       return middleware

Execution order
---------------

1. Global wrappers run from the last registered to the first. Each wrapper
   calls ``await handler(item)`` to continue. A wrapper can skip this call
   or catch exceptions from any later step, including type lookup.
2. Recadero looks up ``type(item)``. If the type has no registration,
   it raises :class:`PipelineException <recadero.exceptions.PipelineException>`.
   With ``PIPELINE_STRICT=false`` it logs a warning and returns the item.
3. Recadero runs the pre-processing functions, the pipelines, then the
   post-processing functions. Each stage follows registration order.
4. The result passes back through the wrappers. The outermost wrapper's
   return value becomes the result of ``await pipeline(item)``.

Each step passes its return value to the next, including ``None``.
In a pre-processing or post-processing function, raise
:class:`StopMiddlewareProcessing <recadero.exceptions.StopMiddlewareProcessing>`
to skip the rest of that stage, or
:class:`StopItemProcessing <recadero.exceptions.StopItemProcessing>`
to stop processing the item.
