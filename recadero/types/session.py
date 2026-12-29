import json
from dataclasses import dataclass, field
from http import HTTPMethod
from http.cookies import BaseCookie, Morsel, SimpleCookie
from itertools import count
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Hashable,
    MutableMapping,
    NamedTuple,
    NotRequired,
    TypedDict,
)

from multidict import MultiMapping

from recadero._helpers.deps import reject_reserved_cb_kwargs
from recadero.exceptions import ResponseTooLarge, StreamConsumed
from recadero.limits import LimitError, Limits

if TYPE_CHECKING:
    from asyncio import Future

    from recadero.core.calls import ScheduledCall
    from recadero.core.limits import Contract, Lease
    from recadero.core.ticket import Ticket
    from recadero.exceptions import RecaderoError

    from .app import GroupPolicy
    from .call import Call

QueryParams = MutableMapping[str, str | int | float]
RequestCookies = MutableMapping[str, str | BaseCookie[str] | Morsel[Any]]
RequestHeaders = MutableMapping[str, str]
RequestFiles = MutableMapping[str, "File"]
# a multi-mapping on every backend: lookup is case-insensitive, ``[]`` gives the first value of a
# repeated header and ``getall()`` gives all of them
ResponseHeaders = MultiMapping[str]

ScheduleRequest = Callable[["Request"], Awaitable["Request"]]

DEFAULT_MAX_REDIRECTS = 10
DEFAULT_CHUNK_SIZE = 65536
DEFAULT_MAX_ERROR_BODY_SIZE = 65536
# bounds what 64 concurrent bodies hold at 2 GiB, and no API payload reaches it by accident
DEFAULT_MAX_RESPONSE_BODY_SIZE = 32 * 1024 * 1024


class File(NamedTuple):
    name: str
    value: Any
    content_type: str | None = None


class BasicAuth(TypedDict):
    """Credentials for basic authentication.

    Args:
        username (str): User name.
        password (str): Password; empty when omitted.
        encoding (str): How to encode the credentials, Latin-1 by default. ``aiohttp`` only: the
            ``httpx`` backend always sends UTF-8, and raises
            :class:`~recadero.exceptions.UnsupportedRequestOption` for anything else. A name no
            codec answers to is rejected before the request is dispatched, as
            :class:`~recadero.exceptions.InvalidRequestData`.
    """

    username: str
    password: NotRequired[str]
    encoding: NotRequired[str]


@dataclass(slots=True, kw_only=True)
class Request:
    """
    One request to send, and what to do with what comes back.

    The same object can be sent more than once; the framework tracks nothing on it.

    Args:
        url (str): Target URL
        method (str): HTTP method
        params (QueryParams | None): Query parameters, added to any the URL already carries
        data (Any): Request body; a ``dict`` is form-encoded
        files (RequestFiles | None): Multipart uploads, keyed by field name
        json_data (Any): JSON body. Cannot be combined with ``data`` or ``files``
        cookies (RequestCookies | None): Request cookies
        headers (RequestHeaders | None): Request headers
        auth (BasicAuth | None): Basic authentication credentials. ``httpx`` sends them as UTF-8
            and rejects any other ``encoding``
        proxy (str | None): Proxy URL. ``aiohttp`` only; the ``httpx`` backend raises
            :class:`~recadero.exceptions.UnsupportedRequestOption`
        proxy_auth (BasicAuth | None): Proxy authentication credentials. ``aiohttp`` only
        proxy_headers (RequestHeaders | None): Proxy headers. ``aiohttp`` only
        timeout (float | None): Budget in seconds for the whole response, positive; ``None`` uses
            :attr:`SessionConfig.timeout <recadero.config.models.SessionConfig>`. Anything else
            raises :class:`~recadero.exceptions.InvalidRequestData`
        allow_redirects (bool): Follow HTTP redirects by default. A write whose policy prohibits
            replay raises HTTPException on a redirect instead. Set False to inspect the 3xx response.
        max_redirects (int): Maximum number of redirects to follow. Only ``aiohttp`` accepts a
            per-request value; on ``httpx`` the limit is the client's, so any value other than the
            default here is rejected

        buffer_body (bool | None): Read the body before the callback runs, which puts a failure
            reading it inside the retry policy; ``None`` uses :attr:`SessionConfig.buffer_body
            <recadero.config.models.SessionConfig>`, on by default. ``False`` leaves the body on
            the connection, for a callback that streams it with :meth:`Response.iter_bytes`
        delay (float | None): Seconds to hold the request back before it becomes ready to send,
            finite and non-negative, or :class:`~recadero.exceptions.InvalidRequestData` is raised
        retryable (bool | None): Overrides the retry policy's method check; ``None`` defers to
            :attr:`RequestRetryConfig.methods <recadero.config.models.RequestRetryConfig.methods>`
        priority (int): Lower integers go first, with ties in scheduling order. Admission rejects
            booleans and non-integers and preserves the priority during a delay.
        callback (Callable[..., Awaitable] | None): Awaited on a successful response, with the
            arguments it names - ``response``, ``request``, the run's dependencies, and the entries
            of ``cb_kwargs``
        cb_kwargs (dict[str, Any]): Passed as keyword arguments to the callback and the errback
            alike, one entry per parameter
        errback (Callable[..., Awaitable] | None): Awaited on a failure that was not retried, the
            same way, with ``exc`` in place of ``response``
        state (dict[str, Any]): Free-form bag for middlewares and callbacks, shared by every send
            of this object. The framework never writes to it

    Raises:
        ValueError: ``cb_kwargs`` takes ``request``, ``response`` or ``exc``, which the framework
            passes to the callback itself, or ``result``, which is reserved for later use. Checked
            again when the request is scheduled, sent and handed to its callback
    """

    url: str = field(kw_only=False)
    method: str = HTTPMethod.GET
    params: QueryParams | None = None
    data: Any = None
    json_data: Any = None
    files: RequestFiles | None = None
    cookies: RequestCookies | None = None
    headers: RequestHeaders | None = None
    auth: BasicAuth | None = None
    proxy: str | None = None
    proxy_auth: BasicAuth | None = None
    proxy_headers: RequestHeaders | None = None
    timeout: float | None = None
    allow_redirects: bool = True
    max_redirects: int = DEFAULT_MAX_REDIRECTS

    limit: Limits = ()

    # not http params
    buffer_body: bool | None = None
    delay: float | None = None
    retryable: bool | None = None
    priority: int = 0
    callback: Callable[..., Awaitable[Any]] | None = None
    cb_kwargs: dict[str, Any] = field(default_factory=dict)
    errback: Callable[..., Awaitable[Any]] | None = None
    state: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        reject_reserved_cb_kwargs(self.cb_kwargs)


@dataclass(slots=True, order=True)
class Attempt:
    """One admission-to-dispatch cycle of a request.

    Everything the framework tracks per attempt lives here rather than on ``Request``: the same
    request object can be sent more than once, and a retry admits a new attempt of it.

    Attributes:
        priority (int): The request priority captured at admission, including during a delay.
        request (Request): The request to send.
        holds_slot (bool): Whether this entry reserved a scheduler admission slot.
        retries (int): How many times this request was already re-admitted by the retry policy.
        retry_blocked (bool): Admission, a rebuild or a dispatch forbids automatic replay.
        dispatch_ready (Future[bool] | None): Notify a paced producer on transport start or withdrawal.
        permit_release (Callable[[], None] | None): Gives back the concurrency permit of the rate
            limit group that admitted this attempt, when the group has a ceiling.
        group_key (Hashable | None): The rate limit group this attempt was routed to, kept because
            a middleware can change the request it came from.
        policy (GroupPolicy | None): What ``group_by`` returned when this attempt was routed; ``None`` without
            grouping.
        held (bool): Whether the last run through the middleware chain met a paused group, and so sent
            nothing, or ended before it with a ``reroute``. Excludes having sent something in that run.
        reroute (GroupPolicy | RecaderoError | None): What to route this attempt by instead of asking
            ``group_by``: the policy of another group its new request belongs to, the failure of the hook on
            that request, or the policy of the failed attempt when a retry starts from a broken request.
        rerouted (Call[Any] | None): What was built when the attempt moved to its current group, sent when the
            endpoint builds something for yet another one.
        built (Request | None): A copy of the last request handed to the middlewares, as the endpoint built it.
            They change ``request`` in place, and an endpoint failing after that is reported with this one.
        ticket (Ticket[Any] | None): The awaiting caller, shared across attempts of a submitted call.
        call (ScheduledCall | None): Builds ``request`` anew for every attempt, when it came from an endpoint.
        seq (int): Admission number, the tiebreaker that keeps equal priorities first in, first out.
    """

    priority: int
    request: Request = field(compare=False)
    contract: "Contract | None" = field(default=None, compare=False)
    lease: "Lease | None" = field(default=None, compare=False)
    limit_error: LimitError | None = field(default=None, compare=False)
    holds_slot: bool = field(default=False, compare=False)
    retries: int = field(default=0, compare=False)
    retry_blocked: bool = field(default=False, compare=False)
    dispatch_ready: "Future[bool] | None" = field(default=None, compare=False)
    permit_release: Callable[[], None] | None = field(default=None, compare=False)
    group_key: Hashable | None = field(default=None, compare=False)
    policy: "GroupPolicy | None" = field(default=None, compare=False)
    held: bool = field(default=False, compare=False)
    reroute: "GroupPolicy | RecaderoError | None" = field(default=None, compare=False)
    rerouted: "Call[Any] | None" = field(default=None, compare=False)
    built: Request | None = field(default=None, compare=False)
    call: "ScheduledCall | None" = field(default=None, compare=False)
    ticket: "Ticket[Any] | None" = field(default=None, compare=False)
    seq: int = field(default_factory=count().__next__)

    @property
    def cancelled(self) -> bool:
        "A waiting caller can cancel before its worker gets to dispatch."
        return self.ticket is not None and self.ticket.done

    def notify_dispatch(self, *, sent: bool):
        ready, self.dispatch_ready = self.dispatch_ready, None
        if ready is not None and not ready.done():
            ready.set_result(sent)

    def release_permit(self):
        "Give the group's permit back, at most once for this attempt."
        # Cancellation, a pause or a middleware can finish the attempt without a send.
        self.notify_dispatch(sent=False)
        if self.permit_release is None:
            return

        release, self.permit_release = self.permit_release, None
        release()


class Response:
    """
    What a request came back with.

    The body is in memory by the time the callback runs. With ``buffer_body`` off it is still on
    the connection, which the backend closes once the middleware chain and the callback return, so
    it has to be read inside the callback.

    Args:
        url (str): Final URL of the response.
        method (str): HTTP method used.
        status (int): HTTP status code.
        headers (ResponseHeaders): Response headers.
        cookies (SimpleCookie): Parsed response cookies.
        aiter_bytes (Callable[[int], AsyncIterator[bytes]]): Backend body iterator, taking a chunk size.
        max_body_size (int | None): Cap on the body in bytes; ``None`` disables the cap.
    """

    __slots__ = (
        "_aiter_bytes",
        "_content",
        "_cookies",
        "_headers",
        "_max_body_size",
        "_method",
        "_status",
        "_streamed",
        "_url",
    )

    def __init__(
        self,
        url: str,
        method: str,
        status: int,
        headers: ResponseHeaders,
        cookies: SimpleCookie,
        aiter_bytes: Callable[[int], AsyncIterator[bytes]],
        max_body_size: int | None = None,
    ):
        self._url = url
        self._method = method
        self._status = status
        self._headers = headers
        self._cookies = cookies
        self._aiter_bytes = aiter_bytes
        self._max_body_size = max_body_size
        self._content: bytes | None = None
        self._streamed = False

    @property
    def url(self) -> str:
        "Final URL of the response."
        return self._url

    @property
    def method(self) -> str:
        "HTTP method used."
        return self._method

    @property
    def status(self) -> int:
        "HTTP status code."
        return self._status

    @property
    def headers(self) -> ResponseHeaders:
        "Response headers. ``headers['Set-Cookie']`` is the first of repeated ones, ``getall()`` all."
        return self._headers

    @property
    def cookies(self) -> SimpleCookie:
        "Parsed response cookies."
        return self._cookies

    @property
    def ok(self) -> bool:
        "Whether the status is below ``400``."
        return self._status < 400  # noqa: PLR2004

    def __repr__(self) -> str:
        return f"Response[{self._method} {self._url}]"

    def _consume(self):
        if self._streamed:
            raise StreamConsumed(self._url, self._method)

        self._streamed = True

    async def _read_limited(self, limit: int) -> bytes:
        # bounded by the caller alone: the error path budgets the body it needs for a message
        # regardless of max_body_size, which bounds what a callback may receive
        if limit <= 0:
            return b""

        self._consume()
        chunks: list[bytes] = []
        size = 0
        async for chunk in self._aiter_bytes(min(limit, DEFAULT_CHUNK_SIZE)):
            chunks.append(chunk)
            size += len(chunk)
            if size >= limit:
                break

        return b"".join(chunks)[:limit]

    async def iter_bytes(self, chunk_size: int = DEFAULT_CHUNK_SIZE) -> AsyncIterator[bytes]:
        """
        Stream the body chunk by chunk, buffering nothing.

        Needs ``buffer_body`` off: a body already buffered, by that setting or by :meth:`read`, is
        replayed from memory. Breaking out of the loop early is allowed; the connection is released
        when the request context closes.

        Args:
            chunk_size (int): Maximum size of a single chunk in bytes.

        Yields:
            bytes: Next chunk of the body.

        Raises:
            ResponseTooLarge: The body exceeds ``max_body_size``.
            StreamConsumed: The stream has already been consumed.
        """
        if self._content is not None:
            for start in range(0, len(self._content), chunk_size):
                yield self._content[start : start + chunk_size]

            return

        self._consume()
        size = 0
        async for chunk in self._aiter_bytes(chunk_size):
            size += len(chunk)
            if self._max_body_size is not None and size > self._max_body_size:
                raise ResponseTooLarge(self._url, self._method, self._max_body_size)

            yield chunk

    async def read(self, *, limit: int | None = None) -> bytes:
        """
        Read the body into memory.

        An unlimited read buffers the body and can be repeated; a limited read consumes the
        stream without buffering, so it cannot be followed by another read.

        Args:
            limit (int | None): Read at most this many bytes, itself capped by ``max_body_size``;
                ``None`` reads the whole body.

        Returns:
            bytes: The body, truncated to the effective limit when one is given.

        Raises:
            ResponseTooLarge: The body exceeds ``max_body_size``; only an unlimited read can hit it.
            StreamConsumed: The stream has already been consumed.
        """
        if self._content is not None:
            return self._content if limit is None else self._content[:limit]

        if limit is not None:
            if self._max_body_size is not None:
                limit = min(limit, self._max_body_size)

            return await self._read_limited(limit)

        content = bytearray()
        async for chunk in self.iter_bytes():
            content += chunk

        self._content = bytes(content)
        return self._content

    async def text(self, encoding: str | None = "utf-8", errors: str = "strict") -> str:
        "Read the whole body and decode it. ``encoding=None`` takes the charset from ``Content-Type``."
        if encoding is None:
            encoding = self.get_encoding()

        content = await self.read()
        return content.decode(encoding, errors=errors)

    async def json(self, *, encoding: str | None = None, loads: Callable[[str], Any] = json.loads) -> Any:
        "Read the whole body and parse it as JSON. An empty body gives ``None`` rather than raising."
        content = await self.read()

        stripped_content = content.strip()
        if not stripped_content:
            return None

        if encoding is None:
            encoding = self.get_encoding()

        return loads(stripped_content.decode(encoding))

    def get_encoding(self) -> str:
        """
        Read the charset out of the ``Content-Type`` header.

        Returns:
            str: The charset the header names, or ``"utf-8"`` when it names none or names one
            Python has no codec for.
        """
        content_type = self.headers.get("Content-Type", "")
        parts = content_type.split(";")
        params = [param.strip() for param in parts[1:]]
        items_to_strip = "\"' "

        for param in params:
            if not param:
                continue

            if "=" not in param:
                continue

            key, value = param.split("=", 1)
            key = key.strip(items_to_strip).lower()
            value = value.strip(items_to_strip)

            if key == "charset":
                try:
                    "".encode(value)
                except LookupError:
                    return "utf-8"
                else:
                    return value

        return "utf-8"
