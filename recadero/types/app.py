from typing import Any, Awaitable, Callable

from .session import Request

Entrypoint = Callable[..., Awaitable[Any]]

ShouldRetry = Callable[[Request, Exception, int], bool | None]
