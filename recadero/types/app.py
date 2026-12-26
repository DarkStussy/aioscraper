from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Hashable

from .session import Request

Entrypoint = Callable[..., Awaitable[Any]]


@dataclass(slots=True, frozen=True, kw_only=True)
class GroupPolicy:
    """How one request is paced and how much of the concurrency its group may take.

    What a ``group_by`` returns. An invalid value fails the run.

    Args:
        key (Hashable): What the request is grouped by.
        interval (float): Seconds to wait after handing off one request of the group, ``0`` for
            no pause.
        concurrency (int | None): Ceiling on the group's requests in flight; ``None`` takes
            ``RateLimitConfig.group_concurrency``, ``0`` is no ceiling.
    """

    key: Hashable
    interval: float
    concurrency: int | None = None


GroupBy = Callable[[Request], GroupPolicy]
ShouldRetry = Callable[[Request, Exception, int], bool | None]
