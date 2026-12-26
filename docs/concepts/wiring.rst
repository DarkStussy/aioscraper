Entrypoints and dependencies
============================

Register an async function with ``@app.entrypoint`` or pass it to
``Recadero(fetch_repos)``. If you register several entrypoints, Recadero
starts them concurrently. When one raises, Recadero cancels the other
entrypoints, finishes the requests it already accepted and propagates the
exception.

Sharing values across requests
------------------------------

Use ``app.add_dependencies`` to share a value across a run. Recadero
matches each argument by parameter name. In this example, the entrypoint
receives ``repos`` and the callback receives ``stars``.

.. code-block:: python

   from recadero import Recadero, Request, Response, ScheduleRequest

   app = Recadero()
   app.add_dependencies(repos=["python/cpython", "django/django"], stars={})


   @app.entrypoint
   async def fetch_repos(schedule_request: ScheduleRequest, repos: list[str]):
       for name in repos:
           await schedule_request(
               Request(f"https://api.github.com/repos/{name}", callback=save_stars)
           )


   async def save_stars(response: Response, stars: dict[str, int]):
       repo = await response.json()
       stars[repo["full_name"]] = repo["stargazers_count"]

Type annotations help readers and type checkers. Changing ``stars`` to
``counts`` in the callback also requires changing the registration to
``app.add_dependencies(counts=...)``. An unmatched argument uses its
default value. If it has no default, Python raises ``TypeError``.

Registering a name again before startup replaces its value. This lets a test
supply a fake client. For resources that need cleanup, register them in a
:doc:`lifespan`.

Available arguments
-------------------

- Entrypoints, callbacks, errbacks, :doc:`endpoint handlers <endpoints>` and
  request middleware factories receive the dependencies they ask for, including
  ``schedule_request``, ``schedule``, ``pipeline`` and ``config``. Registering
  your own ``config`` overrides the injected value while ``app.config`` still
  controls the run.
- Callbacks can also request ``request`` and ``response``. Errbacks can
  request ``request`` and ``exc``. In both cases, entries in
  ``Request.cb_kwargs`` take precedence over dependencies with the same name.
- Endpoint handlers receive the result or the exception as their first positional
  argument. By name, they can request ``request``, the endpoint's arguments and
  values from ``schedule.using``, which take precedence over dependencies.
  ``on`` handlers can also request ``response``.
- Global pipeline middleware factories receive values registered with
  ``add_dependencies``. Pass dependencies directly to
  :doc:`pipeline constructors <pipelines>`. Per-type pipeline middleware
  takes the item as its only argument.

.. _reserved-names:

Reserved names
--------------

``add_dependencies`` rejects ``request``, ``response``, ``exc``, ``result``,
``schedule_request``, ``schedule`` and ``pipeline`` with ``ValueError``.
Recadero reserves ``result`` for future use. The same names are off limits for
endpoint arguments and ``schedule.using``.

``Request.cb_kwargs`` rejects ``request``, ``response``, ``exc`` and ``result``.
Recadero checks these names when you create, schedule and send the request
and before calling its callback. If middleware inserts a reserved name, the
errback receives the remaining arguments.
