Account-bound APIs
==================

.. warning::

   **Experimental.** The ``recadero.api`` interface may change before version 1.0.

Use one :doc:`Client <client>` per application. Bind a separate API instance to
each account. Decorators compile a signature when the class is created. The
instance method awaits the result. The same attribute on the class is an
:doc:`endpoint factory <endpoints>` that accepts the account first and returns
a ``Call``. No setup step or middleware registration is required.

.. literalinclude:: ../../examples/account_api.py
   :language: python

Keep the stub body. A missing decorator will then fail loudly. Use qualified
decorators such as ``@api.get`` so a method named ``get`` can coexist with
other methods. Declare the account type once in ``Api[Account]``. Instances
accept subclasses and reject missing or unrelated accounts at construction.
Use a typed function for ``headers`` so the class can check its argument.
Some type checkers accept an incompatible hook in an unannotated class
attribute. For a separate configuration variable, annotate it as
``api.Settings[Account]`` to check it independently.

A public service inherits ``api.PublicApi`` and declares
``__api__ = api.Settings(url, codec)``. Pass only the client to its
constructor and ``None`` first to its class-level factories. Both base
classes take an optional keyword argument ``base_url``, for example
``GitHub(client, account, base_url="http://mock.internal/v1")``. This
changes only this instance. Use HTTPS for credentials. HTTP sends them
in clear text.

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
  Each value, including each list item, passes through ``codec.dump(value, declared_type)``. If the
  codec leaves the Python value intact the builder uses lowercase booleans,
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
the response URL. GET follows redirects only to the same scheme, host and
effective port. Every hop is checked before sending. A cross-origin redirect,
a redirect with user information or a redirect on a write raises ``ApiError``.
The chain occupies one scheduler slot. Keep secrets out of public paths,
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
returns an ``api.Problem`` with a string or numeric code and optional retry
delay. For an error in a successful JSON envelope, raise ``api.Problem`` from
``unwrap(data)``. Both paths produce ``api.ApiError`` with ``status_code``,
``headers``, ``problem``, ``code`` and ``body``. Without a custom code,
the layer looks for ``code``, ``error_code`` or ``error.code``. The body
contains parsed JSON, or text for a non-JSON or truncated HTTP error.
The session's ``max_error_body_size`` still bounds HTTP error reads.
Only credentials and secret query values are redacted. Treat business data
in these exceptions as sensitive.

``api.DecodeError`` names the ``method`` and ``field``. The field comes
from a missing key, the first located error in a nested exception group,
a validation error location or the codec exception's
``field`` attribute. A nested list item can produce
``rows.1.count``. The fallback is ``response``. Exceptions retain a
cause, sanitized when it contains credentials. A body-provided retry delay
affects this call only. The scheduler applies a shared pause from HTTP
headers. Reading errors retain transport timeout and size-limit semantics.

GET follows the client's retry policy. Writes default to ``retryable=False``.
Only enable ordinary replay for an idempotent operation.
Chained ``options`` preserve omitted settings. The timeout covers one HTTP
attempt. Use ``asyncio.timeout`` around the operation for an overall deadline.

OAuth and callbacks
-------------------

Set ``renew`` on the API for providers where a 401 guarantees that the
operation was rejected before execution. Use a separate public endpoint for
the token exchange. Update the account before the coroutine returns.

.. code-block:: python

   async def renew(client: Client, account: Account) -> None:
       result = await TokenService(client).exchange(account.grant)
       account.token = result.access_token

   class Seller(api.Api[Account]):
       __api__ = api.Settings("https://seller.example", codec,
                              headers=headers, renew=renew)

The bound method releases its scheduler slot, waits for renewal and fetches
once more, even for writes or with ordinary retries disabled. Keep 401 out
of custom transport retry statuses. No client hook, lock or token version
is required. API instances sharing the same client and account object share
one exchange. A late 401 from an earlier request observes that same result.
Cancelling a waiter leaves the exchange running. Failure reaches each waiter
as a chained exception. A second 401 ends the operation. Direct class-level
fetch and scheduled calls expose 401 to the application.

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

The two implementations below share models and a codec. Compare
``await orders.find(day, states, 20)`` with
``await client.fetch(calls.find, day, states, 20)``. The loopback test in
``tests/test_api_orders.py`` compares the method, escaped path, ordered
query pairs and decoded body of every request on all three backends.
Both implementations return the same values. The ordinary factories
illustrate serialization only. They use the normal session cookie and
redirect defaults.

.. literalinclude:: ../../examples/orders.py
   :language: python
