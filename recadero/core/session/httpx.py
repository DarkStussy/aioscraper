import httpx
from httpx import USE_CLIENT_DEFAULT, AsyncClient, AsyncHTTPTransport, BasicAuth

from ._httpx import BaseHttpxRequestContextManager, BaseHttpxSession, HttpxBinding, make_classifier

_BINDING = HttpxBinding(
    backend="httpx",
    async_client=AsyncClient,
    async_http_transport=AsyncHTTPTransport,
    limits=httpx.Limits,
    basic_auth=BasicAuth,
    use_client_default=USE_CLIENT_DEFAULT,
    classify=make_classifier(httpx),
)


class HttpxRequestContextManager(BaseHttpxRequestContextManager):
    "Sends one request with ``httpx``, translating its failures on the way out."

    _binding = _BINDING


class HttpxSession(BaseHttpxSession):
    "HTTP session implementation that wraps an :class:`httpx.AsyncClient`."

    _binding = _BINDING
    _context_manager = HttpxRequestContextManager
