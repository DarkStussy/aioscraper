import inspect
from collections.abc import MutableMapping
from copy import copy, deepcopy
from dataclasses import dataclass, field, fields, replace
from functools import partial
from typing import Any, Awaitable, Callable, Mapping, ParamSpec, TypeVar

from recadero._helpers.deps import RESERVED_DEPENDENCIES, reject_reserved
from recadero.holders.handler import HandlerHolder, check_handler, get_endpoint_name
from recadero.types import Call, Request
from recadero.types.call import CallHandler

P = ParamSpec("P")
T = TypeVar("T")

_REQUEST_FIELDS = tuple(f.name for f in fields(Request))
_JSON_SCALARS = frozenset((str, int, float, bool, type(None)))


def _copy_mapping(mapping: MutableMapping[Any, Any]) -> MutableMapping[Any, Any]:
    """Copy a mapping so that setting a key on the copy leaves the original alone.

    ``copy`` is right for a dict and its subclasses only. Any other object may keep its items in an
    attribute both copies would share, as ``httpx.Headers`` does, so it has to copy itself.
    """
    if isinstance(mapping, dict):
        return copy(mapping)

    copy_itself: Callable[[], MutableMapping[Any, Any]] | None = getattr(mapping, "copy", None)
    return dict(mapping) if copy_itself is None else copy_itself()


def _copy_json(value: Any) -> Any:
    """Copy a JSON body whole: a batch is a list, often inside other containers.

    Does by hand what a body is made of, which takes a quarter of the time ``deepcopy`` does.
    """
    kind = type(value)
    if kind is dict:
        return {key: _copy_json(item) for key, item in value.items()}

    if kind is list:
        return [_copy_json(item) for item in value]

    return value if kind in _JSON_SCALARS else deepcopy(value)


def copy_request(request: Request) -> Request:
    """Copy a request along with its JSON body and the mappings on it.

    An endpoint can hand out headers shared by the whole client, and what a middleware adds to them
    must not reach the next attempt. Values inside ``data``, ``files`` and ``state`` stay shared: they
    can be open files or anything else that cannot be copied.
    """
    # Fill the slots in one pass. Subclasses can have extra fields and their
    # own __copy__, so isolate the mappings on the copy they provide.
    plain = type(request) is Request
    if plain:
        target = object.__new__(Request)
    else:
        target = request = copy(request)
    for name in _REQUEST_FIELDS:
        value = getattr(request, name)
        if name == "json_data":
            value = _copy_json(value)
        elif type(value) is dict and name != "cookies":
            value = value.copy()
        elif value is not None and isinstance(value, MutableMapping):
            value = _copy_mapping(value)
            # Setting a key of a SimpleCookie changes the Morsel already there.
            if name == "cookies" and isinstance(value, dict):
                value = deepcopy(value)
        elif not plain:
            continue
        setattr(target, name, value)
    return target


def _bind_arguments(endpoint: Callable[..., Any], args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> dict[str, Any]:
    "The endpoint's arguments by name, defaults included. What went into its ``**kwargs`` is listed on its own."
    signature = inspect.signature(endpoint)
    try:
        bound = signature.bind(*args, **kwargs)
    except TypeError as exc:
        raise TypeError(f"Endpoint {get_endpoint_name(endpoint)}: {exc}") from None

    bound.apply_defaults()
    arguments = dict(bound.arguments)
    for name, parameter in signature.parameters.items():
        if parameter.kind is parameter.VAR_KEYWORD:
            arguments = {**arguments.pop(name), **arguments}

    return arguments


@dataclass(slots=True, frozen=True, kw_only=True)
class ScheduledCall:
    """A call accepted for sending: how to build it again and who handles its outcome.

    Attributes:
        build: Build and isolate a fresh call with the scheduled overrides.
        values (Mapping[str, Any]): Endpoint arguments and ``using`` context, injected into the handlers.
        on (CallHandler): Receives the result.
        on_error (CallHandler | None): Receives the final failure; ``None`` logs and records it.
    """

    build: Callable[[], Call[Any]]
    values: Mapping[str, Any]
    on: CallHandler
    on_error: CallHandler | None


def build_call(
    endpoint: Callable[..., Call[T]],
    args: tuple[Any, ...] = (),
    kwargs: Mapping[str, Any] | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> Call[T]:
    "Validate an endpoint result and isolate its request for one attempt."
    call = endpoint(*args, **(kwargs or {}))
    if not isinstance(call, Call):
        hint = ""
        if inspect.iscoroutine(call):
            # nobody will await it
            call.close()
            hint = "; an endpoint must be a regular function, not an async one"

        raise TypeError(
            f"Endpoint {get_endpoint_name(endpoint)} must return a Call, got {type(call).__name__}{hint}",
        )

    request = copy_request(call.request)
    for name, value in (overrides or {}).items():
        setattr(request, name, value)

    # checks the request again: it stays mutable after the endpoint's Call was created
    return Call(request, call.parse) if type(call) is Call else replace(call, request=request)


EnqueueCall = Callable[[Request, ScheduledCall], Awaitable[None]]


@dataclass(slots=True, frozen=True)
class CallScheduler:
    """The ``schedule`` dependency. Immutable, so one can be configured and shared.

    Args:
        handlers (HandlerHolder): Where the handlers of an endpoint are looked up.
        enqueue (EnqueueCall): Validates and admits the first attempt of a call.
    """

    handlers: HandlerHolder
    enqueue: EnqueueCall
    _context: Mapping[str, Any] = field(default_factory=dict)
    _overrides: Mapping[str, Any] = field(default_factory=dict)
    _on: CallHandler | None = None
    _on_error: CallHandler | None = None

    async def __call__(self, endpoint: Callable[P, Call[Any]], /, *args: P.args, **kwargs: P.kwargs) -> None:
        call = self._plan(endpoint, args, kwargs)
        await self.enqueue(call.build().request, call)

    def using(self, /, **context: Any) -> "CallScheduler":
        reject_reserved(context, RESERVED_DEPENDENCIES, "Context names")
        return replace(self, _context={**self._context, **context})

    def options(
        self,
        *,
        priority: int | None = None,
        delay: float | None = None,
        retryable: bool | None = None,
        on: CallHandler | None = None,
        on_error: CallHandler | None = None,
    ) -> "CallScheduler":
        for handler in (on, on_error):
            if handler is not None:
                check_handler(handler)

        overrides = {"priority": priority, "delay": delay, "retryable": retryable}
        return replace(
            self,
            _overrides={**self._overrides, **{name: value for name, value in overrides.items() if value is not None}},
            _on=self._on if on is None else on,
            _on_error=self._on_error if on_error is None else on_error,
        )

    def _plan(
        self,
        endpoint: Callable[..., Call[Any]],
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
    ) -> ScheduledCall:
        name = get_endpoint_name(endpoint)
        arguments = _bind_arguments(endpoint, args, kwargs)
        # checked at registration too, but the handlers can come from options
        reject_reserved(arguments, RESERVED_DEPENDENCIES, f"Argument names of endpoint {name}")
        if repeated := sorted(self._context.keys() & arguments.keys()):
            raise ValueError(f"Context names repeat arguments of endpoint {name}: {', '.join(repeated)}")

        on = self.handlers.get(endpoint) if self._on is None else self._on
        if on is None:
            raise LookupError(
                f"Endpoint {name} has no on handler: register one with on({name}) or pass options(on=...). "
                "A method overridden in a subclass is an endpoint of its own",
            )

        return ScheduledCall(
            build=partial(build_call, endpoint, args, kwargs, self._overrides),
            values={**arguments, **self._context},
            on=on,
            on_error=self.handlers.get_error(endpoint) if self._on_error is None else self._on_error,
        )
