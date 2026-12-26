import inspect
from types import FunctionType, MethodType
from typing import Any, Callable
from weakref import WeakKeyDictionary

# Plain functions only: they compare by identity, while any other callable may equal one with a
# different signature. Weak, since a callback defined per request must not outlive it here.
_ParameterNames = WeakKeyDictionary[FunctionType, tuple[str, ...]]
_unbound: _ParameterNames = WeakKeyDictionary()
_bound: _ParameterNames = WeakKeyDictionary()


def get_parameter_names(func: Callable[..., Any]) -> tuple[str, ...]:
    # a bound method is a new object on every access, its function is not
    function, cache = (func.__func__, _bound) if isinstance(func, MethodType) else (func, _unbound)
    if not isinstance(function, FunctionType):
        return tuple(inspect.signature(func).parameters)

    names = cache.get(function)
    if names is None:
        names = cache[function] = tuple(inspect.signature(func).parameters)

    return names


def get_func_kwargs(func: Callable[..., Any], /, **kwargs: Any) -> dict[str, Any]:
    "Pick the arguments a callable names in its signature, which is inspected once per function."
    return {name: kwargs[name] for name in get_parameter_names(func) if name in kwargs}


def get_handler_kwargs(func: Callable[..., Any], /, **kwargs: Any) -> dict[str, Any]:
    "The same for a callable whose first parameter is passed by position, whatever it is called."
    return {name: kwargs[name] for name in get_parameter_names(func)[1:] if name in kwargs}


def takes_positional(func: Callable[..., Any]) -> bool:
    "Whether a callable can be passed one argument by position."
    first = next(iter(inspect.signature(func).parameters.values()), None)
    return first is not None and first.kind not in {first.KEYWORD_ONLY, first.VAR_KEYWORD}
