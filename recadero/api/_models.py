"""Type markers, account configuration and safe results."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Generic, Protocol, TypeVar

from multidict import MultiMapping

from recadero import Client
from recadero.exceptions import HTTPException

T = TypeVar("T")


class Loader(Protocol):
    """Convert decoded response data to the declared Python type."""

    def load(self, data: Any, tp: Any, /) -> Any: ...


class Dumper(Protocol):
    """Convert a Python value to data suitable for a request."""

    def dump(self, value: Any, tp: Any, /) -> Any: ...


class Mapper(Loader, Dumper, Protocol):
    """The default converter for requests and responses."""


class Auth:
    """Credentials for one identity. Implement headers or auth_segment, or both."""

    def headers(self) -> Mapping[str, str]:
        """Return current credentials for one attempt."""
        return {}

    def auth_segment(self) -> str:
        """Optionally place a secret segment before the endpoint path."""
        raise NotImplementedError

    def limit_key(self) -> str | int:
        """Return a stable, non-secret ID for named limits."""
        raise NotImplementedError

    async def renew(self, client: Client) -> None:
        """Optionally refresh these credentials after a rejected request."""
        raise NotImplementedError


@dataclass(frozen=True)
class Header:
    name: str


@dataclass(frozen=True)
class Query:
    name: str | None = None
    secret: bool = False
    csv: bool = False


class _Body: ...


class _Form: ...


Body = Annotated[T, _Body()]
Form = Annotated[T, _Form()]


@dataclass(frozen=True, repr=False)
class Reply(Generic[T]):
    value: T
    status: int
    headers: MultiMapping[str]


@dataclass(frozen=True, repr=False)
class Problem(Exception):
    """Safe provider details. Raise from unwrap or return from error."""

    code: str | int | float | None = None
    retry_after: int | None = None


class ApiError(HTTPException):
    problem: Problem
    code: str | int | float | None
    body: Any


class DecodeError(ValueError):
    def __init__(self, method: str, field: str):
        self.method, self.field = method, field
        super().__init__(f"{method}: {field}: could not decode response")
