import inspect
from types import MethodType
from typing import Any, Callable
from weakref import WeakKeyDictionary

# weak: a callback defined per request must not outlive it here
_parameter_names: WeakKeyDictionary[Callable[..., Any], tuple[str, ...]] = WeakKeyDictionary()


def _inspect_parameters(func: Callable[..., Any]) -> tuple[str, ...]:
    try:
        return _parameter_names[func]
    except KeyError:
        names = _parameter_names[func] = tuple(inspect.signature(func).parameters)
        return names
    except TypeError:
        # an unhashable callable, or one that takes no weak reference
        return tuple(inspect.signature(func).parameters)


def get_func_kwargs(func: Callable[..., Any], /, **kwargs: Any) -> dict[str, Any]:
    "Pick the arguments a callable names in its signature, which is inspected once per function."
    if isinstance(func, MethodType):
        # a bound method is a new object on every access, its function is not
        names = _inspect_parameters(func.__func__)[1:]
    else:
        names = _inspect_parameters(func)

    return {name: kwargs[name] for name in names if name in kwargs}
