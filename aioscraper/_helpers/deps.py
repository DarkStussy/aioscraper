from typing import Iterable

# passed at the call site, so cb_kwargs cannot carry them either; result is not passed yet, and is
# held back so that adding it breaks nobody
CALLBACK_ARGUMENTS = frozenset({"request", "response", "exc", "result"})
# injected from the dependency map; config is missing on purpose, it is documented as overridable
RESERVED_DEPENDENCIES = CALLBACK_ARGUMENTS | {"schedule_request", "pipeline"}


def reject_reserved(names: Iterable[str], reserved: frozenset[str], label: str):
    taken = sorted(reserved.intersection(names))
    if taken:
        raise ValueError(f"{label} reserved by the framework: {', '.join(taken)}")
