Account-bound APIs
==================

Use one :doc:`Client <client>` per application. Bind a separate API instance to
each account. Decorators compile a signature when the class is created. The
instance method awaits the result. The same attribute on the class is an
:doc:`endpoint factory <endpoints>` that accepts the account first and returns
a ``Call``. No setup step or middleware registration is required.

.. literalinclude:: ../../examples/account_api.py
   :language: python

Keep the stub body. A missing decorator will then fail loudly. Use qualified
decorators such as ``@api.get`` so a method named ``get`` can coexist with
other methods. A public service can inherit ``api.PublicApi``, declare
``api.Settings(NoneType, url, codec)`` using ``types.NoneType`` and take only
the client in its constructor. Pass ``None`` first to its class-level factories.

Arguments and results
---------------------

* Use ``@api.get``, ``@api.post`` or ``@api.delete`` with a relative path.
  ``{name}`` occupies one whole segment and takes a ``str`` or ``int``.
  The builder escapes slashes and rejects empty strings, ``.`` and ``..``.
  The base URL must use HTTPS. HTTP is allowed on 127.0.0.1 for local tests.
* ``Annotated[int, api.Query()]`` uses the parameter name. An explicit name
  changes the wire key. For a cursor use ``api.Query("pageToken", secret=True)``.
  Only public parameters appear in ``request.params`` and Recadero's URL log.
  ``Annotated[str, api.Header("If-None-Match")]`` adds a header. Both accept
  strings, integers and nullable variants. ``None`` omits the field.
* For POST, supply one ``api.Body[Model]`` for JSON or one ``api.Form[Model]``
  for a flat model with annotated string or integer fields. Optional fields
  may be omitted. Add ``recadero.File`` parameters holding bytes for multipart
  uploads. Use ordinary ``Call`` factories for streaming and other encodings.
* Return a concrete type for JSON. ``api.Reply[T]`` adds ``status`` and
  case-insensitive ``headers`` with ``getall``. A 304 requires a nullable
  value type in ``Reply``. ``bytes`` and ``None`` bypass JSON and ``unwrap``.
  The layer reads the body within the attempt, even with buffering disabled.
* A codec implements synchronous ``load(data, tp)`` and ``dump(value, tp)``.
  An optional ``prepare(tp)`` checks model schemas at declaration. Import
  annotations at runtime and use concrete types, including in base classes.
  A Pydantic v2 application can implement the codec as follows.

.. code-block:: python

   from pydantic import TypeAdapter

   class Pydantic:
       def prepare(self, tp):
           TypeAdapter(tp)

       def load(self, data, tp):
           return TypeAdapter(tp).validate_python(data, strict=True)

       def dump(self, value, tp):
           adapter = TypeAdapter(tp)
           value = adapter.validate_python(value, strict=True)
           return adapter.dump_python(value, mode="json", by_alias=True, exclude_none=True)

Keep the account type and endpoints in a common base. Set
``__api__ = dataclasses.replace(GitHub.__api__, base_url=...)`` in a subclass
body for a sandbox. Late reassignment is rejected. Inherited methods and
``super()`` use the subclass settings.

Dispatch and failures
---------------------

.. code-block:: python

   async with Client() as client:
       github = GitHub(client, account)
       reply = await github.repo.options(priority=-1, timeout=3)("python", "cpython")
       same = await client.fetch(GitHub.repo, account, "python", "cpython")

The scheduler rebuilds the request for every attempt. Keep the arguments and
account identity stable. Synchronous ``headers(account)`` sees the current
token. The endpoint's own middleware runs inside the registered middleware.
It verifies the destination, attaches credentials to a copy and sanitizes
the response URL. Redirects are disabled. Keep secrets out of public paths,
query parameters and quota keys. A provider with a token in the URL can use
``auth_segment(account)`` to insert one restricted segment before the method
path. Transport logs (including HTTPX at INFO), proxies, servers and custom
rules can see the final URL. Disable URL logging there before using this or
secret query fields. Treat raw bodies, cookies and headers as sensitive.

A class and a method may each supply a ``limit``. Both use the class's
``limit_by(account)``. Use stable IDs and explicit names such as
``github.total``. Equal names share a client-wide definition. Bind additional
rules to the hostname and public parameters. The final URL and authentication
headers can differ at dispatch.

For HTTP errors, ``error(status, data)`` receives a decoded JSON body and
returns an ``api.Problem`` with numeric code and retry delay. For an error in
a successful JSON envelope, raise ``api.Problem`` from ``unwrap(data)``.
Both paths produce ``api.ApiError``, a sanitized HTTP exception with a
``problem`` attribute. Invalid data raises ``api.DecodeError`` naming the
method. A body-provided retry delay affects this call only. The scheduler
applies a shared pause from HTTP headers. Reading errors retain transport
timeout and size-limit semantics.

GET follows the client's retry policy. POST and DELETE default to
``retryable=False``. Only enable replay for an idempotent operation.
Chained ``options`` preserve omitted settings. The timeout covers one HTTP
attempt. Use ``asyncio.timeout`` around the operation for an overall deadline.

OAuth and callbacks
-------------------

For one automatic exchange on a bound GET, pass
``should_retry=api.oauth_retry`` to ``Client``. Supply both ``version(account)``
and ``async renew(client, account, sent_version)`` in settings. The scheduler
checks the method, vetoes and retry budget before consulting the hook. The
hook defers other failures to the normal policy. If composing retry policies,
apply application vetoes first. Keep 401 out of ordinary retry statuses.

The first fetch releases its slot before renewal. Store a generation counter
and one shared task on each account. Skip renewal if the generation changed.
Create the task before awaiting it, then await it through ``asyncio.shield``
so cancelling one waiter leaves the exchange alive. Publish the new token and
generation together. Keep the task alive until completion and finish it before
closing the client. A second fetch has its own budget. A second 401 ends the
operation. Direct fetch and scheduled calls expose 401 to the application.

Register handlers before loading accounts. The regular scheduler delivers
the same decoded result or sanitized exception.

.. code-block:: python

   from recadero import Recadero, Schedule

   app = Recadero()

   @app.on(GitHub.repo)
   async def save(reply: api.Reply[Repository | None], owner: str):
       print(owner, reply.status)

   @app.on_error(GitHub.repo)
   async def failed(exc: Exception):
       print(type(exc).__name__)

   @app.entrypoint
   async def start(schedule: Schedule):
       account = Account("reader", os.environ["GITHUB_TOKEN"])
       await schedule(GitHub.repo, account, "python", "cpython")

Session isolation
-----------------

API requests set ``Request.stateless=True``. Owned sessions create a
cookie-free client lazily, shared by all API instances. aiohttp shares its
connector. HTTPX and HTTPX2 use a second pool with the same capacity and
proxy settings. All pools share one scheduler. Ordinary requests retain
their usual cookie handling. With aiohttp, configure proxies explicitly and
leave ``trust_env`` disabled to prevent implicit .netrc authentication.

For an application-owned session, use ``aiohttp.DummyCookieJar()`` or
``httpx.AsyncClient(cookies=api.NoCookies())`` (also works with HTTPX2).
Omit default credentials, sensitive headers and query parameters. Unsafe
cookie jars are rejected before sending. The caller still owns the session.
Custom session factories receive the final HTTP request and must respect
``stateless``, avoid ambient credentials and protect their own logs.
