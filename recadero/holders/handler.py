import logging
from types import MethodType
from typing import Any, Callable

from recadero._helpers.deps import RESERVED_DEPENDENCIES, reject_reserved
from recadero._helpers.func import get_parameter_names, takes_positional
from recadero.types.call import Call, CallHandler

logger = logging.getLogger(__name__)


def get_endpoint_name(endpoint: Callable[..., Any]) -> str:
    return getattr(endpoint, "__qualname__", None) or repr(endpoint)


def check_handler(handler: CallHandler):
    "Reject a handler the result or the exception could not be passed to."
    if not takes_positional(handler):
        raise TypeError(
            f"Handler {get_endpoint_name(handler)} must take the result or the exception "
            "as its first positional parameter",
        )


def _get_key(endpoint: Callable[..., Any]) -> Any:
    "``api.method`` and ``Api.method`` are one endpoint, an override in a subclass is another."
    return endpoint.__func__ if isinstance(endpoint, MethodType) else endpoint


class HandlerHolder:
    "Stores the result and error handlers of endpoints, one of each per endpoint."

    def __init__(self):
        self._on: dict[Any, CallHandler] = {}
        self._on_error: dict[Any, CallHandler] = {}

    def add(self, endpoint: Callable[..., Call[Any]], handler: CallHandler):
        "Register the handler that receives the endpoint's result."
        self._add(self._on, "on", endpoint, handler)

    def add_error(self, endpoint: Callable[..., Call[Any]], handler: CallHandler):
        "Register the handler that receives the endpoint's final failure."
        self._add(self._on_error, "on_error", endpoint, handler)

    def get(self, endpoint: Callable[..., Call[Any]]) -> CallHandler | None:
        return self._on.get(_get_key(endpoint))

    def get_error(self, endpoint: Callable[..., Call[Any]]) -> CallHandler | None:
        return self._on_error.get(_get_key(endpoint))

    def merge(self, other: "HandlerHolder"):
        "Take over every handler of another holder, or none when any of them is already registered here."
        kinds = (("on", self._on, other._on), ("on_error", self._on_error, other._on_error))
        for kind, mine, theirs in kinds:
            if repeated := sorted(get_endpoint_name(key) for key in mine.keys() & theirs.keys()):
                raise ValueError(f"Endpoints that already have an {kind} handler: {', '.join(repeated)}")

        for _, mine, theirs in kinds:
            mine.update(theirs)

    def _add(
        self,
        handlers: dict[Any, CallHandler],
        kind: str,
        endpoint: Callable[..., Call[Any]],
        handler: CallHandler,
    ):
        name = get_endpoint_name(endpoint)
        reject_reserved(get_parameter_names(endpoint), RESERVED_DEPENDENCIES, f"Argument names of endpoint {name}")
        check_handler(handler)

        key = _get_key(endpoint)
        if key in handlers:
            raise ValueError(f"Endpoint {name} already has an {kind} handler")

        logger.debug("Installing %s handler for endpoint %s", kind, name)
        handlers[key] = handler
