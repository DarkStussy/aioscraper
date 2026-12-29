from contextvars import ContextVar
from types import SimpleNamespace
from typing import Callable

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

from recadero import exceptions
from recadero.exceptions import ClientException, ConnectionFailed, DNSError, ProxyError, TLSError, TransportTimeout
from recadero.types import Request, Response

from ._errors import classify_tls, client_errors, deadline_for, guard_stream, within_deadline
from .base import BaseRequestContextManager, BaseSession, resolve_client_ownership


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
        self.pending: ContextVar[tuple[Callable, Callable] | None] = ContextVar("recadero_trace", default=None)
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
            before_write, sent = context.signal
            before_write()
            # With a body aiohttp may buffer headers until its first write.
            if not params.headers.get("Transfer-Encoding") and params.headers.get("Content-Length", "0") == "0":
                sent()

    async def chunk(self, session, context, params):
        if context.signal and params.chunk:
            context.signal[0](body_started=True)
            context.signal[1]()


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

    signal: tuple[_RequestTrace, Callable, Callable, Callable] | None = None

    async def __aenter__(self) -> Response:
        """Send the request and wrap what aiohttp returns in a :class:`Response`."""
        deadline = deadline_for(self._request.timeout, self._session_timeout)
        with client_errors(classify, self._request.url, self._request.method):
            async with within_deadline(deadline, self._request.url, self._request.method):
                if self.signal is None:
                    return await self._send(deadline)
                trace, before_write, sent, _ = self.signal
                token = trace.pending.set((before_write, sent))
                try:
                    return await self._send(deadline)
                finally:
                    trace.pending.reset(token)

    async def _send_once(self, request: ClientRequest, handler: ClientHandlerType) -> ClientResponse:
        # aiohttp catches disconnects outside the middleware chain and can silently
        # replay PUT and DELETE. Translate them here so only Recadero decides on retries.
        try:
            response = await handler(request)
        except (ClientOSError, ServerDisconnectedError) as exc:
            if isinstance(exc, ClientConnectorError):
                # aiohttp already excludes connector errors, including DNS, TLS and proxy failures.
                raise
            raise ConnectionFailed(self._request.url, self._request.method, str(exc) or type(exc).__name__) from exc

        if self.signal is not None:
            self.signal[2]()
            self.signal[3](response.status, response.headers)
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

        response = await self._exit_stack.enter_async_context(
            self._session.request(
                url=self._request.url,
                method=self._request.method,
                # Per-request middleware replaces the session chain. Preserve a
                # borrowed client's middleware without modifying the shared session.
                middlewares=(self._send_once, *self._session._middlewares),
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

    def watch(self, ctx, before_write, sent, feedback):
        if self._trace is None:
            self._trace = _RequestTrace()
            self._session.trace_configs.append(self._trace)
        ctx.signal = self._trace, before_write, sent, feedback

    async def close(self):
        if self._trace is not None and self._trace in self._session.trace_configs:
            self._session.trace_configs.remove(self._trace)
        await super().close()

    def make_request(self, request: Request) -> AiohttpRequestContextManager:
        # aiohttp starts no timer for a non-positive total, which is how a client says "no budget"
        total = self._session.timeout.total
        return AiohttpRequestContextManager(
            request,
            self._session,
            self._max_body_size,
            total if total is not None and total > 0 else None,
        )

    async def _close_client(self):
        await self._session.close()
