"""Immutable limit descriptions shared by endpoints and client rules."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, ForwardRef, Self

from recadero.exceptions import RecaderoError

if TYPE_CHECKING:
    from recadero.types.session import Request
else:
    # Request imports Limits. Resolve the name in its defining module when
    # callers introspect a Rule annotation on Client or Recadero.
    Request = ForwardRef("Request", module="recadero.types.session")


DEFAULT_MAX_LIVE_KEYS = 100_000


class LimitError(RecaderoError):
    """Invalid or inconsistent limit, or a request blocked before sending."""


def contains_limit_error(exc: BaseException) -> bool:
    return isinstance(exc, LimitError) or (isinstance(exc, BaseExceptionGroup) and exc.subgroup(LimitError) is not None)


class LimitConflict(LimitError):
    """Incompatible policies registered under one name within a client."""


class LimitCapacity(LimitError):
    """The request would exceed the live key budget."""


class RetryAfterTooLong(LimitError):
    """The remaining retry_after in seconds exceeds policy. The deadline until uses time.perf_counter()."""

    def __init__(self, seconds: float, until: float):
        self.retry_after = seconds
        self.until = until
        super().__init__(f"Retry-After {seconds:g}s exceeds the wait policy (monotonic deadline {until:.6f})")

    def __reduce__(self):
        return type(self), (self.retry_after, self.until), self.__dict__

    @classmethod
    def if_excessive(cls, delay: float | None, maximum: float, now: float) -> Self | None:
        if delay is not None and delay > maximum:
            return cls(delay, now + delay)
        return None


def _positive(value, *, integer=False):
    if type(value) not in ((int,) if integer else (int, float)) or not 0 < value <= 2**53:
        raise LimitError("expected a positive, finite count or duration")


@dataclass(frozen=True, slots=True)
class Limit:
    """A named quota. Use a factory, then bind it to a stable account or resource ID.

    Names identify policies for the lifetime of a client. Counters belong to
    the client. Sharing this object across clients does not coordinate their traffic.
    """

    name: str
    kind: str
    n: int
    seconds: float
    min_seconds: float = 0.001
    max_seconds: float = 60
    increase_factor: float = 2
    decrease_factor: float = 2
    success_threshold: int = 5

    def __post_init__(self):
        if type(self.name) is not str or not self.name.strip():
            raise LimitError("expected a static rule name")
        _positive(self.n, integer=True)
        _positive(self.seconds)
        if type(self.kind) is not str or self.kind not in ("window", "parallel", "adaptive"):
            raise LimitError("unknown rule")
        for value in (self.min_seconds, self.max_seconds, self.increase_factor, self.decrease_factor):
            _positive(value)
        _positive(self.success_threshold, integer=True)
        if self.kind == "adaptive" and (
            self.n != 1
            or not self.min_seconds <= self.seconds <= self.max_seconds
            or min(self.increase_factor, self.decrease_factor) <= 1
        ):
            raise LimitError("adaptive needs min <= initial <= max and factors > 1")

    @classmethod
    def every(cls, name: str, *, seconds: float) -> "Limit":
        """Allow one start per interval."""
        return cls.window(name, requests=1, seconds=seconds)

    @classmethod
    def window(cls, name: str, *, requests: int, seconds: float) -> "Limit":
        """Allow bursts up to the given count in any rolling interval."""
        return cls(name, "window", requests, seconds)

    @classmethod
    def concurrent(cls, name: str, *, max_in_flight: int) -> "Limit":
        """Cap simultaneous attempts including streaming responses."""
        return cls(name, "parallel", max_in_flight, 1)

    @classmethod
    def adaptive(
        cls,
        name: str,
        *,
        initial_seconds: float,
        min_seconds: float = 0.001,
        max_seconds: float = 60,
        increase_factor: float = 2,
        decrease_factor: float = 2,
        success_threshold: int = 5,
    ) -> "Limit":
        """Multiply the interval on overload and divide it after a streak of successes."""
        return cls(
            name,
            "adaptive",
            1,
            initial_seconds,
            min_seconds,
            max_seconds,
            increase_factor,
            decrease_factor,
            success_threshold,
        )

    def by(self, key: str | int) -> "Bound":
        """Bind this limit to a nonempty ID. Integer 1 and string "1" share one counter."""
        if type(key) is int:
            try:
                return Bound(self, str(key))
            except ValueError as exc:
                raise LimitError("integer key exceeds decimal conversion limit") from exc
        if not isinstance(key, str):
            raise LimitError("expected a nonempty string or integer key")
        return Bound(self, key)


@dataclass(frozen=True, slots=True, repr=False)
class Bound:
    """A limit bound to a key. Its representation omits the key."""

    spec: Limit
    key: str

    def __post_init__(self):
        if type(self.spec) is not Limit or type(self.key) is not str or not self.key.strip():
            raise LimitError("expected a limit and a nonempty string or integer key")


Limits = Bound | tuple[Bound, ...]
Rule = Callable[[Request], Limits]
