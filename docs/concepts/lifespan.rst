Application lifecycle
=====================

For a service that awaits the result in a route, open a :doc:`Client <client>`
in the service's lifespan. The `FastAPI client example
<https://github.com/darkstussy/recadero/blob/main/examples/web_client.py>`_
shows this pattern.

For a background worker, each ``Recadero`` instance runs once. The CLI and ``await run(app)``
manage startup and shutdown for you. Use ``async with app`` when a service
needs to control how long the worker runs.

Shared resources
----------------

Use ``@app.lifespan`` to open resources before the entrypoints start and
close them after the pipelines finish. The decorated function is an async
generator with a single ``yield``. A ``finally`` block ensures that cleanup
also runs if the app fails or is canceled.

This example opens a file of repository names once and makes it available
to the entrypoint as ``source``. Put one name per line in ``repos.txt``,
for example ``python/cpython``.

.. code-block:: python

   from typing import TextIO

   from recadero import Recadero, Request, Response, ScheduleRequest

   app = Recadero()


   @app.lifespan
   async def lifespan(app: Recadero):
       with open("repos.txt", encoding="utf-8") as source:
           app.add_dependencies(source=source)
           yield


   @app.entrypoint
   async def fetch_repos(source: TextIO, schedule_request: ScheduleRequest):
       for line in source:
           if name := line.strip():
               await schedule_request(
                   Request(f"https://api.github.com/repos/{name}", callback=show_repo)
               )


   async def show_repo(response: Response):
       print(response.url, response.status)

Use the same pattern with an async database connection pool. You can also
register entrypoints, pipelines and middleware before ``yield``.

Running inside a service
------------------------

Entering the context starts the app in the background. For a finite batch,
call ``wait()`` inside the context to let all requests finish.

.. code-block:: python

   async def collect():
       async with app:
           return await app.wait()

For a continuous worker, keep the context open for the life of the service
and call ``await app.shutdown()`` when the service stops. The
`FastAPI worker example <https://github.com/darkstussy/recadero/blob/main/examples/web_service.py>`_
uses ``app.start()`` because the host manages its resources. Calling
``app.start()`` directly skips the Recadero lifespan. If the host handles
signals, use ``run(app, install_signal_handlers=False)`` for a finite batch.

Waiting and closing
-------------------

- ``wait()`` waits for the run and returns its
  :ref:`result <unhandled-errors>`. Use ``app.result`` to inspect progress
  without waiting. ``wait()`` applies ``execution.timeout`` from the moment
  you call it. Pass ``timeout`` to override the limit for that call. The run
  is canceled when it expires.
- ``shutdown()`` allows up to ``execution.shutdown_timeout`` for the run
  to finish before closing the app.
- ``close()`` and leaving the context cancel unfinished work. Requests
  still in the queue are dropped. Concurrent calls to ``close()`` wait
  for the same cleanup, including any startup already in progress.

Calling ``wait()`` or ``shutdown()`` before startup raises ``RuntimeError``.
After the app closes, both return the recorded result, including errors from
closing resources. Closing the app during ``wait()`` lets the caller receive
that result.

Starting a running or closed app raises ``RuntimeError``. Create a fresh
instance for each batch. If setup fails before the background task starts,
you can retry startup on the same instance.
