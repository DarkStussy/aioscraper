"""Reusable conversion settings and per-service authentication policy."""

from __future__ import annotations

import inspect
import re
import sys
from collections.abc import Callable
from dataclasses import KW_ONLY, dataclass
from functools import partial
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
        if sys.version_info >= (3, 14):
            from annotationlib import Format

            signature = inspect.signature(fn, annotation_format=Format.STRING)
        else:
            signature = inspect.signature(fn)
        signature.bind(*([None] * count))
    except (TypeError, ValueError) as exc:
        raise TypeError(f"{label}: expected a callable accepting {count} positional arguments") from exc
    while isinstance(fn, partial):
        fn = fn.func
    is_async = inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(type(fn).__call__)
    if is_async != asynchronous or inspect.isasyncgenfunction(fn) or inspect.isasyncgenfunction(type(fn).__call__):
        expected = "an async" if asynchronous else "a synchronous"
        raise TypeError(f"{label}: expected {expected} function")


def _validate_converter(name: str, converter: object, method: str) -> None:
    _validate_hook(f"{name}.{method}", getattr(converter, method, None), 2)
    if (prepare := getattr(converter, "prepare", None)) is not None:
        _validate_hook(f"{name}.prepare", prepare, 1)


def _validate_response_hooks(prefix: str, unwrap: Unwrap | None, error: ErrorHandler | None) -> None:
    if unwrap is not None:
        _validate_hook(f"{prefix}unwrap", unwrap, 1)
    if error is not None:
        _validate_hook(f"{prefix}error", error, 2)


def _validate_limit(name: str, limit: Limit | None) -> None:
    if limit is not None and not isinstance(limit, Limit):
        raise TypeError(f"{name}: limit: expected a Limit")


def _validate_auth(name: str, context: type[Auth], base: type[Auth] = Auth) -> None:
    if context.headers is Auth.headers and context.auth_segment is Auth.auth_segment:
        raise TypeError(f"{name}: {context.__name__}: implement headers or auth_segment")
    for hook in ("headers", "auth_segment", "limit_key", "renew"):
        fn = inspect.getattr_static(context, hook)
        if fn is inspect.getattr_static(base, hook):
            continue
        label = f"{name}: {context.__name__}.{hook}"
        if isinstance(fn, (classmethod, staticmethod)) or fn is getattr(Auth, hook):
            raise TypeError(f"{label}: expected an instance method")
        _validate_hook(label, fn, 2 if hook == "renew" else 1, asynchronous=hook == "renew")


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
        _validate_response_hooks("", self.unwrap, self.error)

    def _dumper(self, override: Dumper | None) -> Dumper:
        return self.mapper if override is None else override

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
        from ._endpoints import configure, service_context

        if not isinstance(base_url, str):
            raise TypeError('ServiceBuilder: base_url must be a string. Use @service("https://api.example.com")')

        def decorate(cls: type[S]) -> type[S]:
            context, guest = service_context(cls)
            spec = Service(
                builder=self,
                base_url=base_url,
                context=context,
                guest=guest,
                limit=limit,
                anonymous_key=anonymous_key,
                unwrap=self.unwrap if unwrap is None else unwrap,
                error=self.error if error is None else error,
            )
            configure(cls, spec)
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


@dataclass(frozen=True)
class AuthPolicy:
    mode: Mode
    account_type: Any
    headers: bool
    segment: bool
    renewable: bool

    def credentials(self, name: str, account: Auth | None) -> Auth | None:
        if account is None and self.mode == "required":
            raise TypeError(f"{name}: auth: credentials required")
        return None if self.mode == "none" else account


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
        _validate_response_hooks(f"{name}: ", self.unwrap, self.error)
        _validate_limit(name, self.limit)
        key = self.anonymous_key
        if key is not None and (type(key) not in (int, str) or not str(key).strip()):
            raise TypeError(f"{name}: anonymous_key: expected a nonempty string or integer")
        if self.context is not None:
            _validate_auth(name, self.context)

    def check_context(self, account: Auth | None, name: str) -> None:
        if account is None and (self.guest or self.context is None):
            return
        expected = self.context or type(None)
        if not isinstance(account, expected):
            raise TypeError(f"{name}: account: expected {expected.__name__}, got {type(account).__name__}")

        if self.context is not None and account is not None and type(account) is not self.context:
            _validate_auth(name, type(account), self.context)

    def policy(self, name: str, auth: Mode | None, limit: Limit | None) -> AuthPolicy:
        if auth is None:
            auth = "none" if self.context is None else "required"
        if auth not in ("required", "optional", "none"):
            raise TypeError(f"{name}: auth: expected 'required', 'optional' or 'none'")
        if self.context is None and auth != "none":
            raise TypeError(f"{name}: auth: PublicApi has no credentials")
        if auth == "optional" and not self.guest:
            raise TypeError(f"{name}: auth: optional requires Api[Token | None]")
        _validate_limit(name, limit)
        if limit or self.limit:
            if auth != "required" and self.anonymous_key is None:
                raise TypeError(f"{name}: limit: declare anonymous_key for anonymous requests")
            if auth != "none" and self.context and self.context.limit_key is Auth.limit_key:
                raise TypeError(f"{name}: limit: implement limit_key on {self.context.__name__}")
        context = self.context if auth != "none" else None
        account_type: Any = self.context if self.context is not None else type(None)
        if self.guest and auth != "required":
            account_type = account_type | None
        return AuthPolicy(
            mode=auth,
            account_type=account_type,
            headers=context is not None and context.headers is not Auth.headers,
            segment=context is not None and context.auth_segment is not Auth.auth_segment,
            renewable=context is not None and context.renew is not Auth.renew,
        )
