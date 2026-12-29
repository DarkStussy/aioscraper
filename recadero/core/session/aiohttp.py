from collections.abc import AsyncIterable
from contextvars import ContextVar
from dataclasses import replace
from types import SimpleNamespace
from urllib.request import getproxies, proxy_bypass

from aiohttp import (
    ClientConnectionError,
    ClientConnectorDNSError,
    ClientConnectorError,
    ClientHandlerType,
    ClientHttpProxyError,
    ClientOSError,
    ClientPayloadError,
    ClientProxyConnectionError,
    ClientRequest,
    ClientResponse,
    ClientSession,
    ClientSSLError,
    ClientTimeout,
    DummyCookieJar,
    FormData,
    InvalidURL,
    NonHttpUrlClientError,
    ServerDisconnectedError,
    ServerFingerprintMismatch,
    TCPConnector,
    TooManyRedirects,
    TraceConfig,
)
from aiohttp.helpers import BasicAuth
from yarl import URL

from recadero import exceptions
from recadero.exceptions import ClientException, ConnectionFailed, DNSError, ProxyError, TLSError, TransportTimeout
from recadero.types import Request, Response

from ._errors import classify_tls, client_errors, deadline_for, guard_stream, within_deadline
from .base import BaseRequestContextManager, BaseSession, TransportSignals, resolve_client_ownership


def classify(exc: BaseException) -> type[ClientException] | None:
    "Map an aiohttp failure onto the neutral classes; ``None`` leaves it alone."
    # first: a connect timeout is a ClientConnectionError as well
    if isinstance(exc, TimeoutError):
        return TransportTimeout

    if isinstance(exc, (ClientProxyConnectionError, ClientHttpProxyError)):
        return ProxyError

    if isinstance(exc, (ClientSSLError, ServerFingerprintMismatch)):
        return TLSError

    if isinstance(exc, ClientConnectorDNSError):
        return DNSError

    # ClientPayloadError included: the body stopped arriving, which is a broken transfer
    if isinstance(exc, (ClientConnectionError, ClientPayloadError)):
        return ConnectionFailed

    if isinstance(exc, TooManyRedirects):
        return exceptions.TooManyRedirects

    if isinstance(exc, (InvalidURL, NonHttpUrlClientError)):
        return exceptions.InvalidURL

    return classify_tls(exc)


class _RequestTrace(TraceConfig):
    """Bind one request at trace construction, leaving trace_request_ctx untouched."""

    def __init__(self):
        super().__init__()
        self.pending: ContextVar[TransportSignals | None] = ContextVar("recadero_trace", default=None)
        self.on_request_headers_sent.append(self.headers)
        self.on_request_chunk_sent.append(self.chunk)
        self.freeze()

    def trace_config_ctx(self, trace_request_ctx=None):
        signal = self.pending.get()
        if signal is not None:
            self.pending.set(None)
        return SimpleNamespace(signal=signal)

    async def headers(self, session, context, params):
        if context.signal and params.method != "CONNECT":
            context.signal.before_write()
            # Expect flushes the headers before reading the body. Otherwise
            # aiohttp can coalesce them with the first chunk, or even EOF.
            if params.headers.get("Expect", "").lower() == "100-continue" or (
                not params.headers.get("Transfer-Encoding") and params.headers.get("Content-Length", "0") == "0"
            ):
                context.signal.sent()

    async def chunk(self, session, context, params):
        if context.signal:
            context.signal.before_write(body_started=True)
            context.signal.sent()


async def _watch_eof(body, signal: TransportSignals):
    # An empty async iterable never triggers on_request_chunk_sent. On
    # exhaustion the writer immediately flushes its buffered headers.
    async for chunk in body:
        yield chunk
    signal.before_write(body_started=True)
    signal.sent()


class AiohttpRequestContextManager(BaseRequestContextManager):
    "Sends one request with ``aiohttp``, translating its failures on the way out."

    def __init__(
        self,
        request: Request,
        session: ClientSession,
        max_body_size: int | None = None,
        session_timeout: float | None = None,
    ):
        super().__init__(request)
        self._session = session
        self._max_body_size = max_body_size
        self._session_timeout = session_timeout

    trace: _RequestTrace | None = None
    signal: TransportSignals | None = None

    async def __aenter__(self) -> Response:
        """Send the request and wrap what aiohttp returns in a :class:`Response`."""
        deadline = deadline_for(self._request.timeout, self._session_timeout)
        with client_errors(classify, self._request.url, self._request.method):
            async with within_deadline(deadline, self._request.url, self._request.method):
                if self.signal is None:
                    return await self._send(deadline)
                trace = self.trace
                assert trace is not None
                token = trace.pending.set(self.signal)
                try:
                    return await self._send(deadline)
                finally:
                    trace.pending.reset(token)

    async def _send_once(self, request: ClientRequest, handler: ClientHandlerType) -> ClientResponse:
        # aiohttp catches disconnects outside the middleware chain and can silently
        # replay PUT and DELETE. Translate them here so only Recadero decides on retries.
        try:
            return await handler(request)
        except (ClientOSError, ServerDisconnectedError) as exc:
            if isinstance(exc, ClientConnectorError):
                # aiohttp already excludes connector errors, including DNS, TLS and proxy failures.
                raise
            raise ConnectionFailed(self._request.url, self._request.method, str(exc) or type(exc).__name__) from exc

    async def _observe_headers(self, request: ClientRequest, handler: ClientHandlerType) -> ClientResponse:
        response = await handler(request)
        assert self.signal is not None
        self.signal.sent()
        self.signal.feedback(response.status, response.headers)
        return response

    async def _send(self, deadline: float | None) -> Response:
        data = self._request.data

        if self._request.files is not None:
            form = FormData()

            if isinstance(self._request.data, dict):
                for key, value in self._request.data.items():
                    form.add_field(key, value)

            for name, file in self._request.files.items():
                form.add_field(name, file.value, filename=file.name, content_type=file.content_type)

            data = form
        elif self.signal is not None and isinstance(data, AsyncIterable):
            data = _watch_eof(data, self.signal)

        # Keep disconnect handling outside the borrowed middleware chain.
        # Observe headers inside it, before a response can be delayed or lost.
        middlewares = [self._send_once, *self._session._middlewares]
        if self.signal is not None:
            middlewares.append(self._observe_headers)
        response = await self._exit_stack.enter_async_context(
            self._session.request(
                url=self._request.url,
                method=self._request.method,
                middlewares=middlewares,
                params=self._request.params,
                data=data,
                json=self._request.json_data,
                cookies=self._request.cookies,
                headers=self._request.headers,
                proxy=self._request.proxy,
                proxy_auth=(
                    BasicAuth(
                        login=self._request.proxy_auth["username"],
                        password=self._request.proxy_auth.get("password", ""),
                        encoding=self._request.proxy_auth.get("encoding", "latin1"),
                    )
                    if self._request.proxy_auth is not None
                    else None
                ),
                proxy_headers=self._request.proxy_headers,
                auth=(
                    BasicAuth(
                        login=self._request.auth["username"],
                        password=self._request.auth.get("password", ""),
                        encoding=self._request.auth.get("encoding", "latin1"),
                    )
                    if self._request.auth is not None
                    else None
                ),
                timeout=(
                    ClientTimeout(total=self._request.timeout)
                    if self._request.timeout is not None
                    else self._session.timeout
                ),
                allow_redirects=self._request.allow_redirects,
                max_redirects=self._request.max_redirects,
            ),
        )
        return Response(
            url=str(response.url),
            method=response.method,
            status=response.status,
            headers=response.headers,
            cookies=response.cookies,
            aiter_bytes=guard_stream(
                response.content.iter_chunked,
                classify,
                str(response.url),
                response.method,
                deadline,
            ),
            max_body_size=self._max_body_size,
        )


class AiohttpSession(BaseSession):
    """HTTP session implementation that reuses a shared :class:`ClientSession`.

    Args:
        timeout (ClientTimeout | None): Client-wide timeout; ``None`` leaves the aiohttp default.
        connector (TCPConnector | None): Connector carrying the SSL settings and connection pool.
        proxy (str | None): Proxy applied to every request.
        trust_env (bool): Passed to ``ClientSession``: proxy environment variables and ``.netrc``.
        max_body_size (int | None): Cap on a response body in bytes; ``None`` disables the cap.
        client (ClientSession | None): Send through this client instead of creating one. Its own
            configuration is used as it is, which makes ``timeout``, ``connector``, ``proxy`` and
            ``trust_env`` inapplicable.
        owns_client (bool | None): Close ``client`` on :meth:`close`. Defaults to ``False`` for a
            provided client and ``True`` for one created here.

    Raises:
        ValueError: ``owns_client`` is ``False`` without a ``client``.
    """

    def __init__(
        self,
        *,
        timeout: ClientTimeout | None = None,
        connector: TCPConnector | None = None,
        proxy: str | None = None,
        trust_env: bool = False,
        max_body_size: int | None = None,
        client: ClientSession | None = None,
        owns_client: bool | None = None,
    ):
        super().__init__(owns_client=resolve_client_ownership(client, owns_client))
        self._max_body_size = max_body_size
        self._session = (
            client
            if client is not None
            else ClientSession(timeout=timeout, connector=connector, proxy=proxy, trust_env=trust_env)
        )

        self._trace = None
        self._borrowed = client is not None
        self._proxy = proxy
        self._stateless: ClientSession | None = None

    def _without_cookies(self) -> ClientSession:
        if self._borrowed:
            if (
                not isinstance(self._session.cookie_jar, DummyCookieJar)
                or self._session.auth is not None
                or any(name in self._session.headers for name in ("Authorization", "Cookie", "Host"))
            ):
                raise exceptions.UnsupportedRequestOption(
                    "aiohttp",
                    "stateless",
                    "Supply a cookie-free ClientSession with DummyCookieJar and no default credentials.",
                )
            if not self._session.trust_env:
                return self._session
        if self._stateless is None:
            # One connector and pool, two independent cookie policies.
            self._stateless = ClientSession(
                timeout=self._session.timeout,
                connector=self._session.connector,
                connector_owner=False,
                cookie_jar=DummyCookieJar(),
                proxy=self._proxy,
                headers=self._session.headers,
                trust_env=False,
            )
        return self._stateless

    def watch(self, ctx, before_write, sent, feedback):
        if self._trace is None:
            self._trace = _RequestTrace()
        if self._trace not in ctx._session.trace_configs:
            ctx._session.trace_configs.append(self._trace)
        ctx.trace = self._trace
        ctx.signal = TransportSignals(before_write, sent, feedback)

    async def close(self):
        if self._trace is not None and self._trace in self._session.trace_configs:
            self._session.trace_configs.remove(self._trace)
        if self._stateless is not None:
            await self._stateless.close()
        await super().close()

    def make_request(self, request: Request) -> AiohttpRequestContextManager:
        # aiohttp starts no timer for a non-positive total, which is how a client says "no budget"
        total = self._session.timeout.total
        if request.stateless and self._session.trust_env and not self._proxy and not request.proxy:
            # aiohttp's trust_env also reads .netrc for both origins and proxies.
            # Resolve only the environment proxy; keep the isolated session credential-free.
            url = URL(request.url)
            proxies = getproxies()
            if not proxy_bypass(url.host or ""):
                request = replace(request, proxy=proxies.get(url.scheme) or proxies.get("all"))
        return AiohttpRequestContextManager(
            request,
            self._without_cookies() if request.stateless else self._session,
            self._max_body_size,
            total if total is not None and total > 0 else None,
        )

    async def _close_client(self):
        await self._session.close()
