import codecs
import socket
from functools import partial
from ssl import SSLContext
from types import ModuleType
from typing import TYPE_CHECKING, Any, Callable, ClassVar, NamedTuple, cast

from multidict import CIMultiDict, CIMultiDictProxy

from recadero import exceptions
from recadero._helpers.http import parse_cookies, parse_url, to_simple_cookie
from recadero.exceptions import (
    ClientException,
    ConnectionFailed,
    DNSError,
    ProxyError,
    TransportTimeout,
    UnsupportedRequestOption,
)
from recadero.types import Request, Response
from recadero.types.session import DEFAULT_MAX_REDIRECTS, NoCookies

from ._errors import (
    Classifier,
    caused_by,
    classify_tls,
    client_errors,
    deadline_for,
    guard_stream,
    within_deadline,
)
from .base import BaseRequestContextManager, BaseSession, TransportSignals, resolve_client_ownership
from .factory import HttpxClient

if TYPE_CHECKING:
    from httpx import AsyncClient

# httpx resolves proxies per transport and redirect limits per client, so none of these
# can vary per request without building a client for every request.
_UNSUPPORTED_HINTS = {
    "proxy": "Set SessionConfig.proxy, or use the aiohttp backend.",
    "proxy_auth": "Embed the credentials in the SessionConfig.proxy URL, or use the aiohttp backend.",
    "proxy_headers": "Use the aiohttp backend.",
}


class HttpxBinding(NamedTuple):
    """The classes and sentinels of one httpx-compatible package.

    httpx2 is a fork of httpx 0.28.1 and supports the APIs used below, so a single implementation
    serves both, but their classes and sentinels are distinct objects that cannot be mixed. The
    members are typed as plain callables because of that: naming the classes of one package would
    reject those of the other.

    Attributes:
        backend (str): Backend name reported by :class:`UnsupportedRequestOption`.
        async_client (Callable[..., Any]): ``AsyncClient`` of the package.
        async_http_transport (Callable[..., Any]): ``AsyncHTTPTransport``, mounted per scheme for
            a proxy mapping.
        limits (Callable[..., Any]): Pool settings for the client and mounted transports.
        basic_auth (Callable[..., Any]): ``BasicAuth``, built for a request that carries
            credentials.
        use_client_default (Any): ``USE_CLIENT_DEFAULT`` sentinel, sent when it does not.
        classify (Classifier): Maps a failure of the package onto the neutral classes.
    """

    backend: str
    async_client: Callable[..., Any]
    async_http_transport: Callable[..., Any]
    limits: Callable[..., Any]
    basic_auth: Callable[..., Any]
    use_client_default: Any
    classify: Classifier


def make_classifier(module: ModuleType) -> Classifier:
    "Classifier for one httpx-compatible package; their exception classes are unrelated."
    timeout_exception = module.TimeoutException
    proxy_error = module.ProxyError
    network_error = module.NetworkError
    remote_protocol_error = module.RemoteProtocolError
    too_many_redirects = module.TooManyRedirects
    invalid_url = (module.InvalidURL, module.UnsupportedProtocol)

    def classify(exc: BaseException) -> type[ClientException] | None:
        if isinstance(exc, timeout_exception):
            return TransportTimeout

        if isinstance(exc, proxy_error):
            return ProxyError

        # httpx reports every connect failure as ConnectError, so what it wrapped tells them apart
        if tls_error := classify_tls(exc):
            return tls_error

        if isinstance(exc, network_error):
            return DNSError if caused_by(exc, socket.gaierror) else ConnectionFailed

        # the server closed the connection before the response was complete
        if isinstance(exc, remote_protocol_error):
            return ConnectionFailed

        if isinstance(exc, too_many_redirects):
            return exceptions.TooManyRedirects

        if isinstance(exc, invalid_url):
            return exceptions.InvalidURL

        return None

    return classify


def _is_utf8(encoding: str) -> bool:
    "Whether the name means UTF-8, the encoding httpx sends. An unknown codec does not."
    try:
        return codecs.lookup(encoding).name == "utf-8"
    except LookupError:
        return False


def _check_supported(request: Request, backend: str, max_redirects: int):
    "Reject request options httpx cannot honor, rather than dropping them silently."
    for option, hint in _UNSUPPORTED_HINTS.items():
        if getattr(request, option) is not None:
            raise UnsupportedRequestOption(backend, option, hint)

    # against the Request default, not the client's limit: a provided client picks its own, and
    # every request would fail against a number the caller never chose
    if request.allow_redirects and request.max_redirects != DEFAULT_MAX_REDIRECTS:
        raise UnsupportedRequestOption(
            backend,
            "max_redirects",
            f"The limit belongs to the client, and is {max_redirects} here. "
            f"Use the aiohttp backend for a per-request value.",
        )

    if request.auth is not None and (encoding := request.auth.get("encoding")) is not None and not _is_utf8(encoding):
        # httpx has nowhere to put another encoding
        raise UnsupportedRequestOption(
            backend,
            "auth.encoding",
            "Credentials are sent as UTF-8. Use the aiohttp backend for another encoding.",
        )


class _Trace:
    """Observe httpcore events without replacing an application's trace."""

    def __init__(self, signal: TransportSignals, previous):
        self.signal = signal
        self.previous = previous
        self.tunnel = False

    async def __call__(self, event, info):
        if event.endswith(".send_request_headers.started"):
            self.tunnel = getattr(info.get("request"), "method", None) == b"CONNECT"
        elif event.endswith(".send_request_headers.complete") and not self.tunnel:
            self.signal.sent()
        elif event.endswith(".receive_response_headers.complete") and not self.tunnel:
            # HTTP/1 returns (version, status, reason, headers), HTTP/2
            # returns (status, headers). Read before response hooks.
            result = info.get("return_value")
            if isinstance(result, tuple) and len(result) in (2, 4):
                status = result[0] if event.startswith("http2.") else result[1]
                headers = {}
                if status in (429, 503):
                    headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in result[-1]}
                self.signal.feedback(status, headers)
        if self.previous is not None:
            await self.previous(event, info)
        if event.endswith(".send_request_headers.started") and not self.tunnel:
            self.signal.before_write()


class BaseHttpxRequestContextManager(BaseRequestContextManager):
    """Sends one request through an httpx-compatible client.

    Args:
        request (Request): The request to execute.
        client (HttpxClient): Client the request is sent with.
        max_body_size (int | None): Cap on the response body in bytes; ``None`` disables the cap.
        session_timeout (float | None): Budget for the whole response when the request sets none.
    """

    _binding: ClassVar[HttpxBinding]

    def __init__(
        self,
        request: Request,
        client: HttpxClient,
        max_body_size: int | None = None,
        session_timeout: float | None = None,
    ):
        super().__init__(request)
        # the two packages share the API the code below uses, and httpx names it for the type checker
        self._client = cast("AsyncClient", client)
        self._max_body_size = max_body_size
        self._session_timeout = session_timeout

    signal: TransportSignals | None = None

    async def __aenter__(self) -> Response:
        """Send the request and wrap what httpx returns in a :class:`Response`."""
        deadline = deadline_for(self._request.timeout, self._session_timeout)
        with client_errors(self._binding.classify, self._request.url, self._request.method):
            async with within_deadline(deadline, self._request.url, self._request.method):
                return await self._send(deadline)

    async def _send(self, deadline: float | None) -> Response:
        if isinstance(self._request.data, dict):
            content, data = None, self._request.data
        else:
            content, data = self._request.data, None

        request = self._client.build_request(
            url=str(parse_url(self._request.url, self._request.params)),
            method=self._request.method,
            content=content,
            data=data,
            files=self._request.files,
            json=self._request.json_data,
            cookies=parse_cookies(self._request.cookies) if self._request.cookies is not None else None,
            headers=self._request.headers,
            # not truthiness: only the absence of a timeout falls back to the client
            timeout=self._request.timeout if self._request.timeout is not None else self._binding.use_client_default,
        )
        if self.signal is not None:
            # HTTPX copies extensions across redirects. A borrowed client's
            # request hooks may install a new trace before each hop.
            if self._client.event_hooks["request"]:
                request.extensions["recadero.signals"] = self.signal
            request.extensions["trace"] = _Trace(self.signal, request.extensions.get("trace"))
        # without stream=True httpx buffers the whole body inside send(), before any limit applies
        response = await self._client.send(
            request,
            auth=(
                self._binding.basic_auth(
                    username=self._request.auth["username"], password=self._request.auth.get("password", "")
                )
                if self._request.auth is not None
                else self._binding.use_client_default
            ),
            follow_redirects=self._request.allow_redirects,
            stream=True,
        )
        self._exit_stack.push_async_callback(response.aclose)
        return Response(
            url=str(response.url),
            method=response.request.method,
            status=response.status_code,
            # httpx joins repeated headers on lookup, where aiohttp returns the first
            headers=CIMultiDictProxy(CIMultiDict(response.headers.multi_items())),
            cookies=to_simple_cookie(response.cookies),
            aiter_bytes=guard_stream(
                response.aiter_bytes,
                self._binding.classify,
                str(response.url),
                response.request.method,
                deadline,
            ),
            max_body_size=self._max_body_size,
        )


class BaseHttpxSession(BaseSession):
    """HTTP session implementation that wraps the ``AsyncClient`` of an httpx-compatible package.

    Args:
        timeout (float | None): Client-wide timeout in seconds.
        verify (SSLContext | bool): SSL handling passed to the client.
        proxy (str | dict[str, str | None] | None): Proxy URL, or a per-scheme mapping mounted on
            separate transports.
        trust_env (bool): Passed to the client and the mounted transports: proxy environment
            variables, ``SSL_CERT_FILE`` and ``SSL_CERT_DIR``.
        max_body_size (int | None): Cap on a response body in bytes; ``None`` disables the cap.
        max_connections (int): Capacity of each pool created here.
        client (HttpxClient | None): Send through this client instead of creating one. Its own
            configuration is used as it is, which makes ``timeout``, ``verify``, ``proxy``,
            ``trust_env`` and the redirect limit inapplicable.
        owns_client (bool | None): Close ``client`` on :meth:`close`. Defaults to ``False`` for a
            provided client and ``True`` for one created here.

    Raises:
        ValueError: ``owns_client`` is ``False`` without a ``client``.
    """

    _binding: ClassVar[HttpxBinding]
    _context_manager: ClassVar[type[BaseHttpxRequestContextManager]]

    def __init__(
        self,
        *,
        timeout: float | None = None,
        verify: SSLContext | bool = True,
        proxy: str | dict[str, str | None] | None = None,
        trust_env: bool = False,
        max_body_size: int | None = None,
        max_connections: int = 100,
        client: HttpxClient | None = None,
        owns_client: bool | None = None,
    ):
        super().__init__(owns_client=resolve_client_ownership(client, owns_client))
        self._max_body_size = max_body_size
        # a provided client carries no total to take the budget from: httpx times each phase
        self._session_timeout = None if client is not None else timeout
        self._stateless: AsyncClient | None = None
        self._new_client = partial(
            self._build_client, timeout, verify, proxy, trust_env=trust_env, max_connections=max_connections
        )
        self._borrowed = client is not None
        if client is not None:
            self._client = cast("AsyncClient", client)
            return

        self._client = self._new_client()

    def _build_client(self, timeout, verify, proxy, trust_env, max_connections, *, cookies=None) -> "AsyncClient":
        limits = self._binding.limits(max_connections=max_connections, max_keepalive_connections=20)
        if isinstance(proxy, dict):
            # a mounted transport takes none of the client's settings
            mounts = {
                scheme: self._binding.async_http_transport(
                    proxy=proxy, verify=verify, trust_env=trust_env, limits=limits
                )
                for scheme, proxy in proxy.items()
                if proxy
            } or None
            proxy = None
        else:
            mounts = None

        # Pinned to the Request default so both backends follow the same number of
        # redirects; httpx would otherwise use its own default of 20.
        return self._binding.async_client(
            **({"cookies": cookies} if cookies is not None else {}),
            timeout=timeout,
            verify=verify,
            proxy=proxy,
            limits=limits,
            mounts=mounts,
            trust_env=trust_env,
            max_redirects=DEFAULT_MAX_REDIRECTS,
        )

    def _without_cookies(self) -> "AsyncClient":
        if self._borrowed:
            if (
                not isinstance(self._client.cookies.jar, NoCookies)
                or self._client.auth is not None
                or self._client.params
                or any(name in self._client.headers for name in ("Authorization", "Cookie", "Host"))
            ):
                raise UnsupportedRequestOption(
                    self._binding.backend,
                    "stateless",
                    "Supply a cookie-free client with cookies=NoCookies() and no default credentials or query.",
                )
            return self._client
        if self._stateless is None:
            self._stateless = self._new_client(cookies=NoCookies())
        return self._stateless

    async def _after_request_hooks(self, request):
        signal = request.extensions.get("recadero.signals")
        previous = request.extensions.get("trace")
        if isinstance(signal, TransportSignals) and not isinstance(previous, _Trace):
            request.extensions["trace"] = _Trace(signal, previous)

    def watch(self, ctx, before_write, sent, feedback):
        hooks = ctx._client.event_hooks["request"]
        if hooks and self._after_request_hooks not in hooks:
            hooks.append(self._after_request_hooks)
        ctx.signal = TransportSignals(before_write, sent, feedback)

    async def close(self):
        hooks = self._client.event_hooks["request"]
        if self._after_request_hooks in hooks:
            hooks.remove(self._after_request_hooks)
        if self._stateless is not None:
            await self._stateless.aclose()
        await super().close()

    def make_request(self, request: Request) -> BaseHttpxRequestContextManager:
        """Create a request context manager coupled with the shared client.

        Args:
            request (Request): The request to execute.

        Raises:
            UnsupportedRequestOption: The request sets an option httpx cannot honor per request.
        """
        _check_supported(request, self._binding.backend, self._client.max_redirects)
        client = self._without_cookies() if request.stateless else self._client
        return self._context_manager(request, client, self._max_body_size, self._session_timeout)

    async def _close_client(self):
        await self._client.aclose()
