Typed API classes
=================

.. warning::

   **Experimental.** The ``recadero.api`` interface may change before version 1.0.

Share one :doc:`Client <client>` across services. Create a
``ServiceBuilder`` with a mapper and use it to decorate each API class.
Recadero compiles the method signatures when the decorator runs. On an
instance, await the method to get its result. On the class, the same method
is an :doc:`endpoint factory <endpoints>` that accepts the account first
and returns a ``Call`` for ``fetch``, ``schedule`` and callbacks.

.. literalinclude:: ../../examples/account_api.py
   :language: python

Authentication
--------------

Choose the constructor that matches your service.

* ``api.PublicApi`` takes just the client. Pass ``None`` as the first argument
  to a class-level factory.
* ``api.Api[Account]`` takes the client and an instance of ``Account`` or a
  subclass. Derive ``Account`` from ``api.Auth`` and implement ``headers()``,
  ``auth_segment()`` or both. This object may wrap an existing application
  model. Keep credentials out of its repr.
* ``api.Api[Account | None]`` also accepts an explicit guest, as in
  ``GitHub(client, None)``. Omitting the second argument is still an error.

The ``auth`` argument belongs to the method declaration.

.. list-table::
   :header-rows: 1

   * - Mode
     - With credentials
     - As a guest
   * - ``"required"`` (default on ``Api``)
     - Send credentials
     - Raise ``TypeError`` before sending
   * - ``"optional"`` (mixed services only)
     - Send credentials
     - Send anonymously
   * - ``"none"`` (default on ``PublicApi``)
     - Skip credential hooks
     - Send anonymously

.. code-block:: python

   @service("https://shop.example")
   class Store(api.Api[Account | None]):
       @api.get("items/{item_id}", auth="optional")
       async def item(self, item_id: int) -> int: ...

       @api.get("status", auth="none")
       async def status(self) -> bytes: ...

       @api.delete("items/{item_id}")
       async def remove(self, item_id: int) -> None:
           pass

Both ``...`` and ``pass`` work because the HTTP decorator uses only the
signature. For a result such as ``int``, mypy reports ``empty-body`` for both
forms. Basedpyright accepts ``...`` and reports ``reportReturnType`` for
``pass``. Use ``raise NotImplementedError`` to satisfy both checkers and catch
a missing HTTP decorator at call time.

Type checkers reject ``Store.remove(None, 7)``. Both guest and authenticated
instances have type ``Store``, so ``await Store(client, None).remove(7)`` is
checked at runtime. A 401 never switches the request to a different mode.
The anonymous mode omits credentials supplied by ``Auth``. Keep secrets out
of explicit arguments and custom middleware on anonymous calls.

For a sandbox, use ``class Sandbox(GitHub, base_url="https://sandbox.example")``
or pass ``base_url`` to an individual constructor. Inherited methods and
``super()`` use the subclass origin. Use only trusted destinations for
credentials. HTTP sends them in clear text. To share signatures between
services with different mappers, define an undecorated base and decorate
each concrete subclass separately. Use one API base per class to keep
methods tied to a single origin and credential type.

Arguments and results
---------------------

* Use ``@api.get``, ``@api.post``, ``@api.put``, ``@api.patch`` or
  ``@api.delete`` with a relative path. ``orders/`` and
  ``orders/{ref}.json`` preserve the trailing slash and suffix.
  Each placeholder consumes one scalar. The builder escapes slashes and
  rejects empty strings, ``.`` and ``..`` before and after conversion.
* Unmarked scalar and list arguments outside the path are query parameters.
  ``None`` and empty lists omit the key. Use
  ``Annotated[int, api.Query("page[size]")]`` for a different name.
  ``ids: list[int]`` sends ``ids=1&ids=2``. Use
  ``Annotated[list[int], api.Query(csv=True)]`` for ``ids=1,2``.
  For credentials use ``api.Query("pageToken", secret=True)``. Only public
  parameters appear in ``request.params`` and Recadero's URL log.
* Paths and queries accept ``str``, ``int``, ``float``, ``bool``,
  ``date``, ``datetime``, ``UUID``, enums and ``Literal`` choices.
  Use ``state: Literal["open", "closed"]`` for a filter or a path placeholder.
  A list such as ``list[Literal["open", "closed"]]`` validates each element.
  Each value, including each list item, passes through ``dump(value, declared_type)``.
  If the dumper leaves the Python value intact the builder uses lowercase booleans,
  ISO dates and times, UUID strings and enum values.
* ``Annotated[str, api.Header("If-None-Match")]`` adds a header. Headers accept
  strings, integers and nullable variants. ``None`` omits the field.
* For POST, PUT and PATCH, supply one ``api.Body[Model]`` for JSON or one
  ``api.Form[Model]`` for a flat model with annotated scalar fields.
  Optional fields may be omitted. Add ``recadero.File`` parameters holding
  bytes for multipart uploads. Use ordinary ``Call`` factories for streaming
  and other encodings.
* Return a concrete type for JSON. ``api.Reply[T]`` adds ``status`` and
  case-insensitive ``headers`` with ``getall``. A 304 requires a nullable
  value type in ``Reply``. ``bytes`` and ``None`` bypass JSON and ``unwrap``.
  The layer reads the body within the attempt, even with buffering disabled.

Mappers and overrides
---------------------

``api.Mapper`` combines two structural protocols. A ``Dumper`` implements
synchronous ``dump(value, tp)``. A ``Loader`` implements synchronous
``load(data, tp)``. A single mapper handles every conversion by default.
You can pass an adaptix ``Retort()`` directly. Neither adaptix nor Pydantic
is a dependency of Recadero.

Use keyword arguments to override individual conversions on the frozen
builder. For example, a reporting service can require compact dates in
the query while dates in paths and JSON retain their usual format.

.. code-block:: python

   from datetime import date

   from adaptix import Retort, dumper
   from recadero import api

   mapper = Retort()
   service = api.ServiceBuilder(mapper)
   reports = api.ServiceBuilder(
       mapper,
       query_dumper=Retort(recipe=[dumper(date, lambda day: day.strftime("%Y%m%d"))]),
   )

   @reports("https://reports.example")
   class Reports(api.PublicApi):
       @api.get("reports/{day}")
       async def report(self, day: date, since: date) -> bytes:
           raise NotImplementedError

* ``path_dumper`` receives one path segment before validation of the
  converted value and escaping.
* ``query_dumper`` receives one scalar at a time, before repeated keys or
  CSV formatting. With the example above, a date can appear as
  ``/reports/2026-01-02?since=20260102``.
* ``body_dumper`` receives the entire ``Body[T]`` model. Return JSON-compatible
  data. The backend encodes the JSON.
* ``form_dumper`` receives the entire ``Form[T]`` model. Return a flat mapping.
  Recadero drops ``None`` values and converts each scalar to text.
* ``response_loader`` receives decoded JSON after ``unwrap`` and the inner
  type of ``Reply[T]`` or the annotated result type.

Use the constructor for static checking of override names and types in
both mypy and basedpyright. You can also derive a builder with
``dataclasses.replace(service, query_dumper=...)``, but basedpyright
can miss invalid overrides in that call.

Headers, files, raw bytes and empty results bypass these conversions.
An override replaces the mapper for that role. Conversion errors propagate
without falling back to another mapper. An optional synchronous
``prepare(tp)`` on the selected object checks the type at declaration time.
For a query of type ``list[date] | None`` the prepared type is ``date``.
Import annotations at runtime and use concrete types.

For Pydantic v2, use the following adapter as the default mapper or
implement just ``load`` to override response conversion.

.. code-block:: python

   from pydantic import TypeAdapter

   class PydanticMapper:
       def prepare(self, tp):
           TypeAdapter(tp)

       def load(self, data, tp):
           return TypeAdapter(tp).validate_python(data)

       def dump(self, value, tp):
           adapter = TypeAdapter(tp)
           value = adapter.validate_python(value, strict=True)
           return adapter.dump_python(value, mode="json", by_alias=True, exclude_none=True)

   service = api.ServiceBuilder(PydanticMapper())

Dispatch and failures
---------------------

.. code-block:: python

   async with Client() as client:
       github = GitHub(client, account)
       reply = await github.repo.options(priority=-1, timeout=3)("python", "cpython")
       same = await client.fetch(GitHub.repo, account, "python", "cpython")

The scheduler rebuilds the request for every attempt. Keep the arguments and
account identity stable. Synchronous ``account.headers()`` sees the current
token. The endpoint's own middleware runs inside the registered middleware.
It verifies the destination, attaches credentials to a copy and sanitizes
the response URL. GET follows redirects only to the same scheme, host and
effective port. Every hop is checked before sending. A cross-origin redirect,
a redirect with user information or a redirect on a write raises ``ApiError``.
Each redirect uses the original method's authentication policy, even if
the target resembles another endpoint. The chain occupies one scheduler slot. Keep secrets out of public paths,
query parameters and quota keys. A provider with a token in the URL can use
``account.auth_segment()`` to insert one restricted segment before the method
path. Transport logs (including HTTPX at INFO), proxies, servers and custom
rules can see the final URL. Disable URL logging there before using this or
secret query fields. Treat raw bodies, cookies and headers as sensitive.

A class and a method may each supply a ``limit``. Authenticated requests use
``account.limit_key()``. For any limit used anonymously, set ``anonymous_key``
on the service decorator. Missing keys are rejected at declaration time.
Choose distinct, stable IDs for guest and account quotas and explicit names such as
``github.total``. Equal names share a client-wide definition. Bind additional
rules to the hostname and public parameters. The final URL and authentication
headers can differ at dispatch.

The builder accepts default ``error`` and ``unwrap`` hooks. The service
decorator can override either for one class. For HTTP errors, ``error(status, data)`` receives a decoded JSON body and
returns an ``api.Problem`` with a string or numeric code and optional retry
delay. For an error in a successful JSON envelope, raise ``api.Problem`` from
``unwrap(data)``. Both paths produce ``api.ApiError`` with ``status_code``,
``headers``, ``problem``, ``code`` and ``body``. Without a custom code,
the layer looks for ``code``, ``error_code`` or ``error.code``. The body
contains parsed JSON or the text of a non-JSON error. Truncated bodies
and malformed JSON documents are hidden because the layer cannot reliably
identify their secret fields.
The session's ``max_error_body_size`` still bounds HTTP error reads.
Only credentials and secret query values are redacted. Treat business data
in these exceptions as sensitive.

``api.DecodeError`` names the ``method`` and ``field``. The field comes
from a missing key, the first located error in a nested exception group,
a validation error location or the loader exception's
``field`` attribute. A nested list item can produce
``rows.1.count``. The fallback is ``response``. Exceptions retain a
cause, sanitized when it contains credentials. A credential hook can
fail before the layer learns the token. For these failures the chained
exception reports the type, file name, line number and function where the
failure occurred. It omits the exception text, source line and local values.
Keep public metadata in ordinary headers. Values from
``Auth.headers()`` are treated as secrets in diagnostics, except for
``Accept``, ``Accept-Encoding``, ``Accept-Language``, ``User-Agent``,
``Content-Type``, ``X-Version`` and ``X-GitHub-Api-Version``.
A body-provided retry delay
affects this call only. The scheduler applies a shared pause from HTTP
headers. Reading errors retain transport timeout and size-limit semantics.

GET follows the client's retry policy. Writes default to ``retryable=False``.
Only enable ordinary replay for an idempotent operation.
Chained ``options`` preserve omitted settings. The timeout covers one HTTP
attempt. Use ``asyncio.timeout`` around the operation for an overall deadline.

OAuth and callbacks
-------------------

Implement ``async renew(self, client)`` on the authentication object when
a 401 guarantees that the server rejected the operation before execution.
Use a separate public endpoint for the token exchange. Update the account
before returning.

.. code-block:: python

   class OAuthAccount(Account):
       async def renew(self, client: Client) -> None:
           result = await TokenService(client).exchange(self.token)
           self.token = result.access_token

   @service("https://seller.example")
   class Seller(api.Api[OAuthAccount]):
       @api.get("items/{item_id}")
       async def item(self, item_id: int) -> int:
           raise NotImplementedError

Declare the hooks on the context type specified in ``Api[...]``. Its
subclasses can override their implementations. Anonymous calls skip renewal.
The bound method releases its scheduler slot, waits for renewal and fetches
once more, even for writes or with ordinary retries disabled. Keep 401 out
of custom transport retry statuses. No client hook, lock or token version
is required. API instances sharing the same client and account object share
one exchange. A late 401 from an earlier request observes that same result.
Cancelling a waiter leaves the exchange running. Failure reaches each waiter
as a ``RuntimeError``. When the exchange uses a typed endpoint, its sanitized
``ApiError``, ``ConnectionFailed`` or ``TransportTimeout`` is available as
``__cause__``. For example, an ``ApiError`` with status 400 and code
``invalid_grant`` identifies a rejected grant. A second 401 ends the operation.
Direct class-level fetch and scheduled calls expose 401 to the application.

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
their usual cookie handling. With ``trust_env=True``, typed calls respect the
environment's proxies and bypass list. aiohttp resolves the proxy separately
to avoid loading ``.netrc`` credentials for the origin or proxy.

For an application-owned session, use ``aiohttp.DummyCookieJar()`` or
``httpx.AsyncClient(cookies=api.NoCookies())`` (also works with HTTPX2).
Omit default credentials, sensitive headers and query parameters. Unsafe
cookie jars are rejected before sending. The caller still owns the session.
Custom session factories receive the final HTTP request and must respect
``stateless``, avoid ambient credentials and protect their own logs.

Ten endpoints in two styles
---------------------------

The two implementations below share models and a mapper. Compare
``await orders.find(day, states, 20)`` with
``await client.fetch(calls.find, day, states, 20)``. The loopback test in
``tests/test_api_orders.py`` compares the method, escaped path, ordered
query pairs and decoded body of every request on all three backends.
Both implementations return the same values. The ordinary factories
illustrate serialization only. They use the normal session cookie and
redirect defaults.

.. literalinclude:: ../../examples/orders.py
   :language: python
