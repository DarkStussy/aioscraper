from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Coroutine, Generic, ParamSpec, Protocol, TypeVar

from .session import Request, Response

T = TypeVar("T")
T_co = TypeVar("T_co", covariant=True)
EndpointParams = ParamSpec("EndpointParams")

CallHandler = Callable[..., Awaitable[Any]]


# no slots: on Python 3.11 they break calling a frozen generic through its alias, Call[int](...)
@dataclass(frozen=True)
class Call(Generic[T_co]):
    """What an endpoint returns: one request and how to read its response.

    An endpoint is a regular function or method. It runs when the call is scheduled and again for
    every attempt, so a retry gets the current token or signature. With ``per_group``, if the
    endpoint keeps changing groups, ``schedule`` sends the request that waited for its turn.
    A ``fetch`` call fails if the endpoint changes the group key or HTTP method.

    Args:
        request (Request): The request to send. Handlers belong to the endpoint, so it cannot carry
            ``callback``, ``errback`` or ``cb_kwargs``.
        parse (Callable[[Response], Awaitable[T]]): Turns the response into the value returned by
            ``fetch`` or passed to the handler. Runs after middleware. A failure here can be retried.

    Raises:
        ValueError: The request has a ``callback``, an ``errback`` or ``cb_kwargs``.
    """

    request: Request
    parse: Callable[[Response], Awaitable[T_co]]

    def __post_init__(self):
        # compared with None: a handler can be falsy, one that is also an empty collection for instance
        taken = [name for name in ("callback", "errback") if getattr(self.request, name) is not None]
        if self.request.cb_kwargs:
            taken.append("cb_kwargs")

        if taken:
            raise ValueError(
                f"A request inside a Call cannot have {', '.join(taken)}: "
                "register handlers with on and on_error, and pass values as endpoint arguments or with using",
            )


class Fetch(Protocol):
    """Await a call on the run's scheduler and HTTP session.

    Available in entrypoints and, with positive ``SchedulerConfig.concurrent_handlers``,
    in buffered handlers and error handlers.
    """

    def __call__(
        self,
        endpoint: Callable[EndpointParams, Call[T]],
        /,
        *args: EndpointParams.args,
        **kwargs: EndpointParams.kwargs,
    ) -> Coroutine[Any, Any, T]:
        """Return a coroutine that yields the parsed result or raises the final failure.

        This call bypasses endpoint handlers. Use ``asyncio.timeout()`` to bound the entire
        call, including admission and retries. Cancellation stops further attempts.
        """
        ...


class Schedule(Protocol):
    """The ``schedule`` dependency: queues a call to an endpoint.

    Takes the endpoint and its arguments, checked against its signature. The result goes to the
    handler registered with ``on``, a final failure to the one registered with ``on_error``.

    In an entrypoint it waits for a free slot when ``ready_queue_max_size`` is set. Elsewhere it
    never waits.
    """

    async def __call__(
        self,
        endpoint: Callable[EndpointParams, Call[Any]],
        /,
        *args: EndpointParams.args,
        **kwargs: EndpointParams.kwargs,
    ) -> None:
        """Queue one call.

        Raises:
            TypeError: The arguments do not fit the endpoint, or it returned something other than a
                :class:`Call`.
            ValueError: An endpoint argument has a reserved name, or repeats a name given to :meth:`using`.
            LookupError: The endpoint has no ``on`` handler.
        """
        ...

    def using(self, /, **context: Any) -> "Schedule":
        """Return a copy that also passes these values to the handlers, by parameter name.

        Raises:
            ValueError: A name is one the framework injects.
        """
        ...

    def options(
        self,
        *,
        priority: int | None = None,
        delay: float | None = None,
        retryable: bool | None = None,
        on: CallHandler | None = None,
        on_error: CallHandler | None = None,
    ) -> "Schedule":
        """Return a copy that overrides these settings. ``None`` keeps the current value.

        Args:
            priority (int | None): Replaces ``Request.priority``.
            delay (float | None): Replaces ``Request.delay``.
            retryable (bool | None): Replaces ``Request.retryable``.
            on (CallHandler | None): Receives the result instead of the registered handler.
            on_error (CallHandler | None): Receives the failure instead of the registered handler.

        Raises:
            TypeError: A handler has no positional parameter for the result or the exception.
        """
        ...
