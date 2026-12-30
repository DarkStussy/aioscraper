"""Reusable conversion settings and per-service authentication policy."""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable
from dataclasses import KW_ONLY, dataclass
from typing import TYPE_CHECKING, Any, Literal, TypeVar
from urllib.parse import urlsplit

from recadero import Limit

from ._models import Auth, Dumper, Loader, Mapper, Problem

if TYPE_CHECKING:
    from ._endpoints import Api

S = TypeVar("S", bound="Api[Any]")
Unwrap = Callable[[Any], Any]
ErrorHandler = Callable[[int, Any], Problem]
Mode = Literal["required", "optional", "none"]


def _validate_hook(label: str, fn: Any, count: int, *, asynchronous: bool = False) -> None:
    try:
        inspect.signature(fn).bind(*([None] * count))
    except (TypeError, ValueError) as exc:
        raise TypeError(f"{label}: expected a callable accepting {count} positional arguments") from exc
    if inspect.iscoroutinefunction(fn) != asynchronous:
        expected = "an async" if asynchronous else "a synchronous"
        raise TypeError(f"{label}: expected {expected} function")


def _validate_converter(name: str, converter: object, method: str) -> None:
    _validate_hook(f"{name}.{method}", getattr(converter, method, None), 2)
    if (prepare := getattr(converter, "prepare", None)) is not None:
        _validate_hook(f"{name}.prepare", prepare, 1)


@dataclass(frozen=True, repr=False)
class ServiceBuilder:
    """Shared defaults for services. Use dataclasses.replace to derive another builder."""

    mapper: Mapper
    _: KW_ONLY
    path_dumper: Dumper | None = None
    query_dumper: Dumper | None = None
    body_dumper: Dumper | None = None
    form_dumper: Dumper | None = None
    response_loader: Loader | None = None
    unwrap: Unwrap | None = None
    error: ErrorHandler | None = None

    def __post_init__(self) -> None:
        _validate_converter("mapper", self.mapper, "load")
        _validate_converter("mapper", self.mapper, "dump")
        for role in ("path_dumper", "query_dumper", "body_dumper", "form_dumper"):
            converter = getattr(self, role)
            if converter is not None:
                _validate_converter(role, converter, "dump")
        if self.response_loader is not None:
            _validate_converter("response_loader", self.response_loader, "load")
        if self.unwrap is not None:
            _validate_hook("unwrap", self.unwrap, 1)
        if self.error is not None:
            _validate_hook("error", self.error, 2)

    def __call__(
        self,
        base_url: str,
        *,
        limit: Limit | None = None,
        anonymous_key: str | int | None = None,
        unwrap: Unwrap | None = None,
        error: ErrorHandler | None = None,
    ) -> Callable[[type[S]], type[S]]:
        """Configure a class without replacing it or changing its constructor."""
        from ._endpoints import configure

        def decorate(cls: type[S]) -> type[S]:
            configure(cls, self, base_url, limit, anonymous_key, unwrap, error)
            return cls

        return decorate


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


@dataclass(frozen=True, repr=False)
class Service:
    builder: ServiceBuilder
    base_url: str
    context: type[Auth] | None
    guest: bool
    limit: Limit | None
    anonymous_key: str | int | None
    unwrap: Unwrap | None
    error: ErrorHandler | None

    @property
    def loader(self) -> Loader:
        override = self.builder.response_loader
        return self.builder.mapper if override is None else override

    def validate(self, name: str) -> None:
        validate_url(name, self.base_url)
        if self.unwrap is not None:
            _validate_hook(f"{name}: unwrap", self.unwrap, 1)
        if self.error is not None:
            _validate_hook(f"{name}: error", self.error, 2)
        if self.limit is not None and not isinstance(self.limit, Limit):
            raise TypeError(f"{name}: limit: expected a Limit")
        key = self.anonymous_key
        if key is not None and (type(key) not in (int, str) or not str(key).strip()):
            raise TypeError(f"{name}: anonymous_key: expected a nonempty string or integer")
        context = self.context
        if context is None:
            return
        if context.headers is Auth.headers and context.auth_segment is Auth.auth_segment:
            raise TypeError(f"{name}: {context.__name__}: implement headers or auth_segment")
        for hook in ("headers", "auth_segment", "limit_key", "renew"):
            fn = inspect.getattr_static(context, hook)
            if fn is getattr(Auth, hook):
                continue
            label = f"{name}: {context.__name__}.{hook}"
            if isinstance(fn, (classmethod, staticmethod)):
                raise TypeError(f"{label}: expected an instance method")
            _validate_hook(label, fn, 2 if hook == "renew" else 1, asynchronous=hook == "renew")

    def check_context(self, account: object, name: str) -> None:
        if account is None and (self.guest or self.context is None):
            return
        expected = self.context or type(None)
        if not isinstance(account, expected):
            raise TypeError(f"{name}: account: expected {expected.__name__}, got {type(account).__name__}")

    def policy(self, name: str, auth: Mode | None, limit: Limit | None) -> Mode:
        if auth is None:
            auth = "none" if self.context is None else "required"
        if auth not in ("required", "optional", "none"):
            raise TypeError(f"{name}: auth: expected 'required', 'optional' or 'none'")
        if self.context is None and auth != "none":
            raise TypeError(f"{name}: auth: PublicApi has no credentials")
        if auth == "optional" and not self.guest:
            raise TypeError(f"{name}: auth: optional requires Api[Token | None]")
        if limit is not None and not isinstance(limit, Limit):
            raise TypeError(f"{name}: limit: expected a Limit")
        if limit or self.limit:
            if auth != "required" and self.anonymous_key is None:
                raise TypeError(f"{name}: limit: declare anonymous_key for anonymous requests")
            if auth != "none" and self.context and self.context.limit_key is Auth.limit_key:
                raise TypeError(f"{name}: limit: implement limit_key on {self.context.__name__}")
        return auth
