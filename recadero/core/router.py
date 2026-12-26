from typing import Any, Awaitable, Callable, Concatenate, ParamSpec, TypeVar

from recadero.holders import HandlerHolder
from recadero.types import Call

P = ParamSpec("P")
R = TypeVar("R")
T = TypeVar("T")


class Router:
    """Collects the handlers of endpoints, so that they can live next to the API they belong to.

    :class:`Recadero <recadero.core.app.Recadero>` is a router itself. Handlers registered on any
    other one take effect once the app includes it.
    """

    def __init__(self):
        self._handler_holder = HandlerHolder()

    def on(
        self,
        endpoint: Callable[..., Call[T]],
    ) -> Callable[[Callable[Concatenate[T, P], Awaitable[R]]], Callable[Concatenate[T, P], Awaitable[R]]]:
        """Return a decorator registering the handler of an endpoint's result.

        The result is the first positional argument, whatever its name. The rest is injected by
        name: the endpoint's arguments, the ``using`` context, the dependencies, ``request`` and
        ``response``.

        Args:
            endpoint (Callable[..., Call[T]]): A function or a method; ``Api.method`` and
                ``api.method`` are the same endpoint.

        Raises:
            ValueError: The endpoint already has one, or an argument of it has a reserved name.
            TypeError: The handler has no positional parameter for the result.
        """

        def decorator(handler: Callable[Concatenate[T, P], Awaitable[R]]) -> Callable[Concatenate[T, P], Awaitable[R]]:
            self._handler_holder.add(endpoint, handler)
            return handler

        return decorator

    def on_error(
        self,
        endpoint: Callable[..., Call[Any]],
    ) -> Callable[
        [Callable[Concatenate[Exception, P], Awaitable[R]]],
        Callable[Concatenate[Exception, P], Awaitable[R]],
    ]:
        """Return a decorator registering the handler of an endpoint's final failure.

        The exception is the first positional argument, whatever its name. The rest is injected as
        for :meth:`on`, without ``response``.

        Args:
            endpoint (Callable[..., Call[Any]]): A function or a method, as in :meth:`on`.

        Raises:
            ValueError: The endpoint already has one, or an argument of it has a reserved name.
            TypeError: The handler has no positional parameter for the exception.
        """

        def decorator(
            handler: Callable[Concatenate[Exception, P], Awaitable[R]],
        ) -> Callable[Concatenate[Exception, P], Awaitable[R]]:
            self._handler_holder.add_error(endpoint, handler)
            return handler

        return decorator

    def include(self, router: "Router"):
        """Register every handler of another router here as well.

        They are copied: what is registered on the other router later is not picked up.

        Args:
            router (Router): The router to take the handlers from. It is left as it is.

        Raises:
            ValueError: Both have a handler of the same kind for an endpoint. Nothing is added then.
        """
        self._handler_holder.merge(router._handler_holder)
