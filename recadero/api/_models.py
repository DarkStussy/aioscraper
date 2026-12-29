"""Type markers, account configuration and safe results."""

from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import (
    Annotated,
    Any,
    Generic,
    Protocol,
    TypeVar,
    get_type_hints,
)
from urllib.parse import urlsplit

from multidict import MultiMapping

from recadero import Client, Limit
from recadero.exceptions import HTTPException

A = TypeVar("A")
T = TypeVar("T")


class Codec(Protocol):
    """The application chooses a mapper. The type may be a parameterized Python type."""

    def load(self, data: Any, tp: Any, /) -> Any: ...
    def dump(self, data: Any, tp: Any, /) -> Any: ...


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


@dataclass(frozen=True, repr=False)
class Settings(Generic[A]):
    """Per-class configuration. Credentials are computed synchronously on every build."""

    base_url: str
    codec: Codec
    headers: Callable[[A], Mapping[str, str]] | None = None
    auth_segment: Callable[[A], str] | None = None
    limit: Limit | None = None
    limit_by: Callable[[A], str | int] | None = None
    unwrap: Callable[[Any], Any] | None = None
    error: Callable[[int, Any], Problem] | None = None
    renew: Callable[[Client, A], Awaitable[None]] | None = None


def check_account(expected: type, account: Any, name: str) -> None:
    if not isinstance(account, expected):
        raise TypeError(f"{name}: account: expected {expected.__name__}, got {type(account).__name__}")


def valid_hook(expected: type, key: str, fn: Any, n: int) -> bool:
    try:
        sig = inspect.signature(fn)
        sig.bind(*([None] * n))
        if (key == "renew") != inspect.iscoroutinefunction(fn):
            return False
        if key in ("headers", "auth_segment", "limit_by", "renew"):
            param = list(sig.parameters)[int(key == "renew")]
            tp = get_type_hints(fn).get(param)
            return tp is None or tp is Any or issubclass(expected, tp)
    except Exception:
        return False
    return True


def validate_url(name: str, base_url: str) -> None:
    try:
        u = urlsplit(base_url)
        valid = (
            u.hostname
            and u.scheme in ("https", "http")
            and u.username is None
            and not u.query
            and not u.fragment
            and u.port != 0
            and not re.search(r"[\s\\?#]", base_url)
            and ".." not in u.path.split("/")
        )
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise TypeError(f"{name}: base_url: expected an HTTP(S) URL without credentials, query or fragment")


def validate_settings(name: str, spec: Settings[Any], expected: type) -> None:
    validate_url(name, spec.base_url)
    for key, fn, n in [
        ("codec.load", getattr(spec.codec, "load", None), 2),
        ("codec.dump", getattr(spec.codec, "dump", None), 2),
        ("headers", spec.headers, 1),
        ("auth_segment", spec.auth_segment, 1),
        ("limit_by", spec.limit_by, 1),
        ("unwrap", spec.unwrap, 1),
        ("error", spec.error, 2),
        ("renew", spec.renew, 2),
    ]:
        if fn is None and not key.startswith("codec"):
            continue
        if not valid_hook(expected, key, fn, n):
            raise TypeError(f"{name}: {key}: incompatible hook signature, account type or async mode")
    if spec.limit is not None and (not isinstance(spec.limit, Limit) or not spec.limit_by):
        raise TypeError(f"{name}: limit: expected a Limit and a limit_by account key function")
