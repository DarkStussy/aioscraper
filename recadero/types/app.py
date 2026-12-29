from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Hashable

from .session import Request

Entrypoint = Callable[..., Awaitable[Any]]


@dataclass(slots=True, frozen=True, kw_only=True)
class GroupPolicy:
    """How one request is paced and how much of the concurrency its group may take.

    What a ``group_by`` returns. An invalid policy during initial routing stops the scheduler.
    An invalid policy while rechecking a ``fetch`` attempt fails only that call.

    Args:
        key (Hashable): What the request is grouped by.
        interval (float): Minimum seconds between starts of HTTP attempts in this group.
            A value of ``0`` allows immediate dispatch.
        concurrency (int | None): Ceiling on the group's requests in flight; ``None`` takes
            ``RateLimitConfig.group_concurrency``, ``0`` is no ceiling.
    """

    key: Hashable
    interval: float
    concurrency: int | None = None


GroupBy = Callable[[Request], GroupPolicy]
ShouldRetry = Callable[[Request, Exception, int], bool | None]
