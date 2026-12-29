Typed endpoints
===============

An endpoint describes one API method. It is a regular function that returns a
``Call``, which holds a request and an async function that reads the response.
Await the result through :doc:`Client.fetch <client>` or the
:ref:`fetch dependency <entrypoint-fetch>` in an entrypoint. To hand results
to a registered handler, queue the call with ``schedule`` and register the
handler with ``@app.on``.

.. code-block:: python

   import asyncio
   from dataclasses import dataclass

   from recadero import Call, Client, Request, Response


   @dataclass
   class Repo:
       name: str
       stars: int


   async def parse_repo(response: Response) -> Repo:
       repo = await response.json()
       return Repo(repo["full_name"], repo["stargazers_count"])


   class GitHub:
       def __init__(self, base_url: str):
           self.base_url = base_url

       def get_repo(self, name: str) -> Call[Repo]:
           return Call(Request(f"{self.base_url}/repos/{name}"), parse_repo)


   async def main() -> None:
       github = GitHub("https://api.github.com")
       async with Client() as client:
           repo = await client.fetch(github.get_repo, "python/cpython")
           print(repo.name, repo.stars)


   if __name__ == "__main__":
       asyncio.run(main())

A type checker validates the arguments against ``get_repo`` and infers
``Repo`` from ``Call[Repo]``. You can use the result immediately, branch on it
or pass it to the next call. Catch the final exception around ``await``.

Writing an endpoint
-------------------

Both ``fetch`` and ``schedule`` call the endpoint to validate the initial
request and again for each attempt. A retry or a request that waited
out a :ref:`Retry-After pause <middleware-pause>` therefore gets a fresh
token, timestamp or signature. An endpoint should be quick and free of side
effects. It cannot be ``async``, so refresh tokens elsewhere and read the
current one here.

With ``fetch``, keep the HTTP method and group key stable. Changing either
during a rebuild fails the call without another retry.

With ``schedule`` and :ref:`per-group limits <rate-limit-config>`, the new request can belong to
another group, for example after switching to a different host or account.
Recadero then queues the attempt again, so it waits for its turn there. If
the endpoint picks yet another group by then, Recadero sends the request it
queued. That request was built before the wait, so its token or signature can
be out of date. To avoid both the extra wait and the older request, pick the
host or account before scheduling and pass it as an argument.

Recadero keeps references to the arguments until the call finishes, retries included,
so do not change a ``dict`` or ``list`` you passed to either function.

Each attempt works on its own copy of the request, of its whole ``json_data``
and of mappings such as ``headers`` and ``state``. Changes made by middleware
stay within that attempt. The copy of ``data``, ``files`` and ``state`` is
shallow. Recadero leaves a non-mapping ``data`` body untouched. Replace
nested objects to avoid changing them for subsequent attempts.

The request inside a ``Call`` cannot have ``callback``, ``errback`` or
``cb_kwargs``. ``Call`` raises ``ValueError`` if it does.

.. warning::

   POST requests are excluded from retries by default. Set
   ``retryable=False`` to prevent Recadero from repeating a write.
   Only opt in with ``retryable=True`` if the server can safely handle a replay.
   See :ref:`retry-idempotency`.

   Pass an idempotency key as an argument. A key generated inside the endpoint
   changes on each retry, so the server cannot recognize the repeated request.

.. code-block:: python

   from uuid import uuid4

   from recadero import Call, Client, Request, Response


   async def parse_id(response: Response) -> str:
       return (await response.json())["id"]


   def create_export(format: str, key: str) -> Call[str]:
       return Call(
           Request(
               "https://api.example.com/exports",
               method="POST",
               json_data={"format": format},
               headers={"Idempotency-Key": key},
               retryable=True,
           ),
           parse_id,
       )


   async def export_csv(client: Client) -> str:
       return await client.fetch(create_export, "csv", key=str(uuid4()))

Scheduling calls in an application
----------------------------------

A :doc:`Recadero application </application>` can send results to a registered
handler. Keep the ``GitHub`` class and parser from the first example, and
replace ``main`` and the call to ``asyncio.run`` with the following code.

.. code-block:: python

   from recadero import Recadero, Schedule

   app = Recadero()
   app.add_dependencies(github=GitHub("https://api.github.com"))


   @app.entrypoint
   async def fetch_repos(schedule: Schedule, github: GitHub):
       for name in ("python/cpython", "django/django"):
           await schedule(github.get_repo, name)


   @app.on(GitHub.get_repo)
   async def on_repo(repo: Repo):
       print(repo.name, repo.stars)


   @app.on_error(GitHub.get_repo)
   async def on_repo_error(exc: Exception, name: str):
       print(f"Skipped {name}: {exc}")

A type checker compares the arguments of ``schedule`` with the signature of
``get_repo``, and the first parameter of ``on_repo`` with the type in
``Call[Repo]``.

For a one-off request, you can also use :doc:`Request(callback=...) <callbacks>`.
Both styles share the application's scheduler with :ref:`fetch <entrypoint-fetch>`.

To await another endpoint from ``on`` or ``on_error``, enable
:ref:`separate handler slots <handler-fetch>`.

A scheduled endpoint has one ``on`` handler and at most one ``on_error`` handler. The
result or the exception is the first positional argument, and you can give it
any name. Recadero passes the other parameters by name.

- The endpoint's arguments, including those left at their defaults.
- Values given to ``schedule.using``.
- :doc:`Dependencies <wiring>`, such as ``pipeline`` or ``schedule``.
- ``request``, which is the request of the current attempt.
- ``response``, in ``on`` handlers only.

Endpoint arguments and ``using`` values take precedence over a dependency with
the same name. A handler can schedule more calls, for example the next page of
the same endpoint.

.. code-block:: python

   from recadero import Call, Recadero, Request, Response, Schedule

   app = Recadero()


   async def parse_page(response: Response) -> dict:
       return await response.json()


   def list_products(cursor: str = "") -> Call[dict]:
       return Call(Request("https://api.example.com/products", params={"cursor": cursor}), parse_page)


   @app.entrypoint
   async def fetch_catalog(schedule: Schedule):
       await schedule(list_products)


   @app.on(list_products)
   async def on_products(page: dict, schedule: Schedule):
       for product in page["items"]:
           print(product["id"], product["name"])

       if cursor := page.get("next_cursor"):
           await schedule(list_products, cursor)

``github.get_repo`` and ``GitHub.get_repo`` are the same endpoint, whatever
the instance. A method overridden in a subclass is a different one and needs
its own handlers.

Context and options
-------------------

``schedule.using`` passes extra values to the handlers without sending them to
the endpoint. ``schedule.options`` changes how one call runs. Both return a
new object, so you can combine them in any order and reuse the result.

.. code-block:: python

   nightly = schedule.using(source="nightly").options(priority=1)
   await nightly(github.get_repo, "python/cpython")
   await nightly.options(delay=5)(github.get_repo, "django/django")

- ``priority``, ``delay`` and ``retryable`` replace the :class:`Request
  <recadero.types.session.Request>` fields of the same name on every attempt.
  As with any request, ``delay`` only applies to the first one.
- ``on`` and ``on_error`` replace the registered handlers for this call.

In an entrypoint, ``schedule`` waits while the queue is at its :ref:`size
limit <scheduler-config>`. Elsewhere it returns without waiting.

Splitting handlers across modules
---------------------------------

Register handlers on a ``Router`` to keep them in the same module as their
API, then include it in the app.

.. code-block:: python

   from recadero import Call, Recadero, Request, Response, Router

   router = Router()


   async def parse_name(response: Response) -> str:
       return (await response.json())["name"]


   def get_user(user_id: int) -> Call[str]:
       return Call(Request(f"https://api.example.com/users/{user_id}"), parse_name)


   @router.on(get_user)
   async def on_user(name: str, user_id: int):
       print(user_id, name)


   app = Recadero()
   app.include(router)

``include`` copies the handlers registered so far, so call it after importing
the modules that register them. If both sides handle the same endpoint, it
raises ``ValueError`` and adds nothing. Routers can include other routers.
Entrypoints, pipelines and middleware belong to the app.

The `typed API example
<https://github.com/darkstussy/recadero/blob/main/examples/typed_api.py>`_
combines an API class, a router and a pipeline.

Errors and retries
------------------

Recadero runs an attempt in this order.

1. The endpoint builds the request.
2. The request goes through :doc:`middleware <middlewares>` to the HTTP
   client.
3. ``parse`` reads the response that the middleware chain returned.
4. ``fetch`` returns the parsed value, or a scheduled call passes it to
   the ``on`` handler. A parser can return ``None``.

The :ref:`retry policy <retry-config>` applies to failures in steps 1 to 3.
A final failure raises at ``await client.fetch(...)`` or goes to the scheduled
call's ``on_error``. This lets you retry an error that an API reports in the
body of a ``200``. Raise it from ``parse`` and accept it in ``should_retry``.

.. code-block:: python

   from recadero import Client, Request, Response


   class ApiBusy(Exception): ...


   async def parse_rows(response: Response) -> list[dict]:
       payload = await response.json()
       if payload.get("error") == "busy":
           raise ApiBusy

       return payload["rows"]


   def should_retry(request: Request, exc: Exception, retries: int) -> bool | None:
       return True if isinstance(exc, ApiBusy) else None


   client = Client(should_retry=should_retry)

- Code after ``await fetch(...)`` runs outside the retry policy. A failure
  inside a scheduled handler goes to ``on_error`` without a retry.
- If the endpoint itself fails or builds an invalid request, ``should_retry``
  and ``on_error`` get the last valid request it built, without the changes
  middleware made to it.
- For a scheduled call without an ``on_error`` handler, Recadero logs the
  failure and records it in :ref:`RunResult <unhandled-errors>`. If ``on_error`` raises, Recadero
  records an ``ExceptionGroup`` with both errors.
- If middleware returns ``None``, ``fetch`` raises ``RecaderoError``. A scheduled
  call ends without running ``parse`` or a handler. If a pause holds the
  attempt back, the call stays queued and waits for its next turn.
- The :ref:`adaptive rate limiter <adaptive-rate-limiting>` ignores ``parse``
  failures on purpose. It follows HTTP statuses and transport errors, so an
  error in the body of a ``200`` counts as a success. If an API reports its
  limits that way, set a fixed interval for its :ref:`group
  <rate-limit-config>`.

With :ref:`buffer_body=False <body-buffering>`, consume the stream inside
``parse`` for ``fetch``. For a scheduled call, ``parse`` can return the
response itself. The connection stays open until the handler returns, so the
handler can read the stream. A failure while it reads goes to ``on_error``
without a retry.

Errors when scheduling
----------------------

Mistakes in a call surface at the line that makes them, before anything is
sent.

- ``schedule`` raises ``TypeError`` if the arguments do not fit the endpoint
  or it returns anything other than a ``Call``, and ``LookupError`` if the
  endpoint has no ``on`` handler.
- ``schedule`` raises ``ValueError`` if a ``using`` value repeats the name of
  an endpoint argument.
- ``on`` and ``on_error`` raise ``ValueError`` for a second handler of the
  same kind and ``TypeError`` for a handler without a positional parameter.
- Scheduled endpoint arguments and ``using`` values cannot take a
  :ref:`reserved name <reserved-names>`. Direct calls through ``fetch``
  accept these names.
