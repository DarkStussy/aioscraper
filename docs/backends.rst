HTTP backends
=============

Recadero supports ``aiohttp``, ``httpx`` and ``httpx2``. The same queue,
rate limits, retries, middleware and pipelines work with all three. Choose
a backend based on the request options you need or the HTTP client your
application already uses.

When several clients are installed, Recadero checks for ``aiohttp`` first,
then ``httpx``, then ``httpx2``. To select a client, set
``SESSION_HTTP_BACKEND``, configure ``SessionConfig.http_backend`` or
:ref:`pass an existing client <own-http-client>`.

On a disconnect, Recadero handles the :ref:`retry decision <retry-config>`.
Its ``aiohttp`` adapter intercepts disconnects before the HTTP client can
silently send another PUT or DELETE. This also applies to a borrowed
``ClientSession``. Its own middleware still runs and can explicitly issue
additional requests.

Request fields
--------------

Unsupported options raise
:class:`UnsupportedRequestOption <recadero.exceptions.UnsupportedRequestOption>`.

.. list-table::
   :header-rows: 1
   :widths: 23 32 45

   * - :class:`Request <recadero.types.session.Request>` field
     - aiohttp
     - httpx and httpx2
   * - ``proxy``
     - Overrides the session proxy.
     - Set ``SessionConfig.proxy`` instead.
   * - ``proxy_auth``
     - Supports per-request credentials.
     - Include credentials in the session proxy URL.
   * - ``proxy_headers``
     - Supports per-request headers.
     - Unsupported.
   * - ``max_redirects``
     - Set a limit for each request.
     - The client sets the limit. With redirects enabled, any value other
       than the ``Request`` default of 10 raises an error.
   * - ``auth``
     - Uses ``BasicAuth.encoding``, which defaults to Latin-1.
     - Uses UTF-8. Specifying another encoding raises an error.
   * - ``timeout``
     - Applies to the whole response.
     - Applies to each phase and to the whole response.

All three support ``allow_redirects``, ``params``, ``headers``, ``cookies``,
``data``, ``json_data`` and ``files`` per request. An unknown credential
encoding raises :class:`InvalidRequestData <recadero.exceptions.InvalidRequestData>`
before dispatch, even if middleware set it.

.. _timeout-budget:

Timeouts
--------

``Request.timeout`` sets the total time in seconds for sending the request
and reading the response, including the body. It must be finite and positive.
Leaving it at ``None`` uses ``session.timeout`` (60 seconds by default) for
clients created by Recadero. The httpx backends also apply separate timeouts
to connection setup, reads, writes and waiting for a pooled connection.

A read that crosses the deadline raises
:class:`TransportTimeout <recadero.exceptions.TransportTimeout>`. When you
stream a response, time spent processing earlier chunks counts toward the
deadline. Allow enough time for both download and processing.

For a client you supply, set ``Request.timeout`` to enforce a total deadline.
If omitted, the client's own timeouts apply. Recadero also uses a positive
``ClientTimeout.total`` from a supplied ``aiohttp`` session as a total deadline.

Session settings
----------------

When Recadero creates the client, ``SessionConfig.ssl`` accepts a boolean or
an ``SSLContext``. Recadero passes it to the ``aiohttp`` connector or as
``verify`` to the httpx client. All clients accept a single proxy URL.
The httpx backends also accept a :ref:`per-scheme mapping <proxy-config>`,
which raises an error on ``aiohttp``.

Recadero sets the default redirect limit to 10 on the httpx clients it
creates. An existing client keeps its own limit, proxy, TLS settings and
connection pool.

.. _transport-errors:

Transport errors
----------------

Recadero translates client exceptions into a common set of exceptions so
that the same :ref:`retry policy <retry-config>` works across backends.
You can inspect the original client exception through ``__cause__``.

.. list-table::
   :header-rows: 1
   :widths: 26 37 37

   * - Recadero
     - aiohttp
     - httpx and httpx2
   * - :class:`TransportTimeout <recadero.exceptions.TransportTimeout>`
     - ``TimeoutError``, ``ServerTimeoutError``, ``ConnectionTimeoutError``, ``SocketTimeoutError``.
     - ``TimeoutException`` and its connect/read/write/pool subclasses.
   * - :class:`DNSError <recadero.exceptions.DNSError>`
     - ``ClientConnectorDNSError``.
     - ``ConnectError`` raised over a ``socket.gaierror``.
   * - :class:`TLSError <recadero.exceptions.TLSError>`
     - ``ClientSSLError``, ``ServerFingerprintMismatch``.
     - ``ConnectError`` raised over an ``ssl.SSLError``.
   * - :class:`ProxyError <recadero.exceptions.ProxyError>`
     - ``ClientProxyConnectionError``, ``ClientHttpProxyError``.
     - ``ProxyError``.
   * - :class:`ConnectionFailed <recadero.exceptions.ConnectionFailed>`
     - ``ClientConnectionError``, ``ClientPayloadError``.
     - ``NetworkError``, ``RemoteProtocolError``.
   * - :class:`TooManyRedirects <recadero.exceptions.TooManyRedirects>`
     - ``TooManyRedirects``.
     - ``TooManyRedirects``.
   * - :class:`InvalidURL <recadero.exceptions.InvalidURL>`
     - ``InvalidURL``, ``NonHttpUrlClientError``.
     - ``InvalidURL``, ``UnsupportedProtocol``.

``TransportTimeout`` also inherits from ``TimeoutError``. ``DNSError`` and
``ProxyError`` inherit from ``ConnectionFailed``. The default policy retries
these failures. It excludes ``TLSError`` because a certificate or protocol
mismatch usually persists across attempts. ``TooManyRedirects`` and
``InvalidURL`` inherit from ``ClientException`` outside the ``TransportError``
hierarchy.

The same translation applies when a connection drops during a body read.
With :ref:`buffering disabled <body-buffering>`, the exception can arise
inside the callback. A malformed ``Content-Encoding`` is one case where
clients differ. The httpx backends can raise their own ``DecodingError``.
The aiohttp client raises ``ClientPayloadError``, which Recadero translates
to ``ConnectionFailed``.

Responses and query parameters
------------------------------

- ``Response.cookies`` is a ``SimpleCookie`` on all backends.
- ``Response.headers`` is a case-insensitive ``multidict.CIMultiDictProxy``.
  Use ``headers[name]`` for the first value and ``headers.getall(name)``
  for all values. The original casing depends on the client.
- ``params`` extends the existing query. A URL ending in ``?tag=old``
  with ``params={"tag": "new"}`` produces ``?tag=old&tag=new``.
- ``read()`` and ``iter_bytes()`` follow the same :ref:`buffering and
  streaming rules <response-body>` on every backend.

.. _httpx2-backend:

httpx2
------

`httpx2 <https://github.com/pydantic/httpx2>`_ is a separate package.
You can install it alongside ``httpx``. Each defines its own client and
exception classes. Passing an ``httpx2.AsyncClient`` selects the ``httpx2``
backend and conflicts with ``http_backend="httpx"``.

By default, ``httpx2`` uses the operating system's certificate store through
``truststore``, while ``httpx`` uses ``certifi``. Recadero creates HTTP/1.1
clients by default. To use HTTP/2 with ``httpx2``, install its ``http2``
extra and pass ``httpx2.AsyncClient(http2=True)`` as ``http_client``.
