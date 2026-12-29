Entrypoints and dependencies
============================

Register an async function with ``@app.entrypoint`` or pass it to
``Recadero(fetch_repos)``. If you register several entrypoints, Recadero
starts them concurrently. When one raises, Recadero cancels the other
entrypoints and their awaited calls, finishes work already accepted through
``schedule`` and ``schedule_request``, then propagates the exception.

.. _entrypoint-fetch:

Awaiting a result in an entrypoint
----------------------------------

Ask for ``fetch: Fetch`` to await a :doc:`typed endpoint <endpoints>` on
the application's HTTP session. Calls made through ``fetch``, ``schedule`` and
``schedule_request`` share the queue, priorities, rate limits, retries,
middleware and concurrency budget.

.. code-block:: python

   from recadero import Call, Fetch, Recadero, Request, Response, Schedule

   app = Recadero()


   async def parse_count(response: Response) -> int:
       return int((await response.json())["open_issues_count"])


   def count(repo: str) -> Call[int]:
       return Call(Request(f"https://api.github.com/repos/{repo}"), parse_count)


   @app.entrypoint
   async def check_projects(fetch: Fetch, schedule: Schedule) -> None:
       total = await fetch(count, "python/cpython")
       if total:
           await schedule(count, "python/typeshed")


   @app.on(count)
   async def report(total: int, repo: str) -> None:
       print(repo, total)

Only the scheduled call reaches ``report``. The first call returns an
``int`` directly, even though the same endpoint has a handler. A final
failure goes to the awaiting task. Catch it around ``await fetch(...)``.
The run skips ``on_error`` for that call. Only started attempts contribute
to :ref:`request counts <unhandled-errors>`. If the initial request fails
validation, the exception reaches the caller before any attempt starts.

The slot is free when ``fetch`` returns. You can await the next page or
send the result to a pipeline. Use ``asyncio.TaskGroup`` inside the
entrypoint to run several calls concurrently. Wrap a call in
``asyncio.timeout()`` to include queueing, retries and parsing in its budget.

By default only entrypoints receive the built-in ``fetch``. Declare it as a
required parameter. An optional parameter such as ``fetch=False`` keeps its
default for compatibility with 0.19. An existing ``app.add_dependencies(fetch=...)``
overrides both. The built-in callable expires when the run closes.

.. _handler-fetch:

Awaiting a result in a handler
------------------------------

Set ``SchedulerConfig.concurrent_handlers`` to a positive number to run
buffered handlers separately from HTTP requests. For example, use the
``count`` endpoint above in an app with one slot of each kind.

.. code-block:: python

   from recadero import Fetch, Recadero, Schedule
   from recadero.config import Config, SchedulerConfig

   limits = SchedulerConfig(concurrent_requests=1, concurrent_handlers=1)
   app = Recadero(config=Config(scheduler=limits))


   @app.entrypoint
   async def start(schedule: Schedule) -> None:
       await schedule(count, "python/cpython")


   @app.on(count)
   async def compare(total: int, fetch: Fetch) -> None:
       other = await fetch(count, "python/typeshed")
       print(total, other)

The first response is buffered and its connection and concurrency permit are
released before ``compare`` starts. The second call returns directly to
``compare``, so it needs no handler slot. The run waits for handlers,
their pipeline writes and any follow-up requests before closing resources.

In this mode ``on``, ``callback``, ``on_error`` and ``errback`` can request
``fetch``. A failure in a handler goes to its error handler. It cannot
trigger a retry of the parent HTTP request. Endpoint arguments, values
passed through ``using`` and callback keywords still take precedence over
injected dependencies.

A live response stream keeps its HTTP slot until the handler finishes.
Calling the same scheduler's ``fetch`` from a streaming handler, a parser
or request middleware raises ``RecaderoError``. Read the body first and
return a parsed value from an endpoint if the next step needs another call.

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
Recadero reserves ``result`` for future use. These restrictions also apply to
``schedule.using`` and to arguments of endpoints registered with handlers
or called through ``schedule``. Direct calls through ``client.fetch`` or the
injected ``fetch`` pass all argument names through to the endpoint.

``Request.cb_kwargs`` rejects ``request``, ``response``, ``exc`` and ``result``.
Recadero checks these names when you create, schedule and send the request
and before calling its callback. If middleware inserts a reserved name, the
errback receives the remaining arguments.
