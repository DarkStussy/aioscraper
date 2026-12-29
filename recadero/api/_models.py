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
from recadero.exceptions import (
    HTTPException,
)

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

    code: int | None = None
    retry_after: int | None = None


class ApiError(HTTPException):
    problem: Problem
    renew_allowed = False


class DecodeError(ValueError): ...


@dataclass(frozen=True, repr=False)
class Settings(Generic[A]):
    """Per-class configuration. Credentials are computed synchronously on every build."""

    account: type[A]
    base_url: str
    codec: Codec
    headers: Callable[[A], Mapping[str, str]] | None = None
    auth_segment: Callable[[A], str] | None = None
    limit: Limit | None = None
    limit_by: Callable[[A], str | int] | None = None
    unwrap: Callable[[Any], Any] | None = None
    error: Callable[[int, Any], Problem] | None = None
    version: Callable[[A], int] | None = None
    renew: Callable[[Client, A, int], Awaitable[None]] | None = None


def check_account(spec: Settings[Any], account: Any, name: str) -> None:
    if type(account) is not spec.account:
        raise TypeError(f"{name}: account")


def valid_hook(spec: Settings[Any], key: str, fn: Any, n: int) -> bool:
    try:
        sig = inspect.signature(fn)
        sig.bind(*([None] * n))
        if (key == "renew") != inspect.iscoroutinefunction(fn):
            return False
        if key in ("headers", "auth_segment", "limit_by", "version", "renew"):
            param = list(sig.parameters)[int(key == "renew")]
            tp = get_type_hints(fn).get(param)
            return tp is None or tp is Any or issubclass(spec.account, tp)
    except Exception:
        return False
    return True


def validate_settings(name: str, spec: Settings[Any]) -> None:
    try:
        u = urlsplit(spec.base_url)
        valid = (
            u.hostname
            and (u.scheme == "https" or (u.scheme == "http" and u.hostname == "127.0.0.1"))
            and u.username is None
            and not u.query
            and not u.fragment
            and u.port != 0
            and re.fullmatch(r"[A-Za-z0-9._:/-]+", spec.base_url)
            and ".." not in u.path
        )
    except Exception:
        valid = False
    if not valid:
        raise TypeError(f"{name}: base_url")
    if (spec.version is None) != (spec.renew is None):
        raise TypeError(f"{name}: renew / version")
    for key, fn, n in [
        ("codec.load", getattr(spec.codec, "load", None), 2),
        ("codec.dump", getattr(spec.codec, "dump", None), 2),
        ("headers", spec.headers, 1),
        ("auth_segment", spec.auth_segment, 1),
        ("limit_by", spec.limit_by, 1),
        ("unwrap", spec.unwrap, 1),
        ("error", spec.error, 2),
        ("version", spec.version, 1),
        ("renew", spec.renew, 3),
    ]:
        if fn is None and not key.startswith("codec"):
            continue
        if not valid_hook(spec, key, fn, n):
            raise TypeError(f"{name}: {key} argument")
    if spec.limit is not None and (not isinstance(spec.limit, Limit) or not spec.limit_by):
        raise TypeError(f"{name}: limit / limit_by")
