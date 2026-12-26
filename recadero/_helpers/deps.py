from typing import Any, Iterable, Mapping

# passed at the call site, so cb_kwargs cannot carry them either; result is not passed yet, and is
# held back so that adding it breaks nobody
CALLBACK_ARGUMENTS = frozenset({"request", "response", "exc", "result"})
# injected from the dependency map; config is missing on purpose, it is documented as overridable.
# schedule is not injected yet, and is held back for the same reason as result
RESERVED_DEPENDENCIES = CALLBACK_ARGUMENTS | {"schedule_request", "schedule", "pipeline"}


def reject_reserved(names: Iterable[str], reserved: frozenset[str], label: str):
    taken = sorted(reserved.intersection(names))
    if taken:
        raise ValueError(f"{label} reserved by the framework: {', '.join(taken)}")


def reject_reserved_cb_kwargs(cb_kwargs: Mapping[str, Any]):
    "The mapping stays mutable, so this is repeated wherever its content is about to matter."
    if cb_kwargs:
        reject_reserved(cb_kwargs, CALLBACK_ARGUMENTS, "cb_kwargs names")
