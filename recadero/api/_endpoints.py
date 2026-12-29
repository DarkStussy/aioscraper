"""Bind a signature to a per-class factory or an awaitable instance method."""

from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import (
    Any,
    Concatenate,
    Generic,
    Never,
    ParamSpec,
    Protocol,
    TypeVar,
    get_args,
    get_origin,
    get_type_hints,
    overload,
)
from urllib.parse import urlencode

from recadero import Call, Client, Limit, LimitError, Response

from ._dispatch import SafeRequest, _Attempt, parse_response
from ._models import ApiError, Settings, check_account, validate_settings
from ._parameters import _FORBID, _Parts, compile_fields, result_type

A = TypeVar("A")
P = ParamSpec("P")
T = TypeVar("T")
S = TypeVar("S", bound="Api[Any]")


class _ApiMeta(type):
    def __setattr__(cls, key: str, value: Any) -> None:
        if key == "__api__" or isinstance(value, Settings):
            raise TypeError(f"{cls.__name__}: declare __api__ in the class body")
        super().__setattr__(key, value)

    def __delattr__(cls, key: str) -> None:
        if key == "__api__":
            raise TypeError(f"{cls.__name__}: cannot delete __api__")
        super().__delattr__(key)


class Api(Generic[A], metaclass=_ApiMeta):
    """An API instance owns one account and borrows its application's Client."""

    __api__: Settings[A]
    __api_endpoints__: dict[Any, Any]

    def __init__(self, client: Client, account: A):
        check_account(self.__api__, account, type(self).__name__)
        self.__client = client
        self.__account = account

    def __setattr__(self, key: str, value: Any) -> None:
        if key == "__api__":
            raise TypeError(f"{type(self).__name__}: declare __api__ in the class body")
        super().__setattr__(key, value)

    def __api_bind__(self, factory: Callable[..., Call[Any]]) -> Bound[..., Any]:
        return Bound(factory, self.__client, self.__account, type(self).__api__.renew)

    def __init_subclass__(cls) -> None:
        super().__init_subclass__()
        if cls.__module__ == __name__ and cls.__name__ == "PublicApi":
            return
        spec = getattr(cls, "__api__", None)
        # Hidden descriptors are still callable through super(), with the subclass origin.
        methods = [(k, v) for base in reversed(cls.__mro__) for k, v in vars(base).items() if isinstance(v, Endpoint)]
        name = f"{cls.__name__}.{methods[0][0] if methods else '__init__'}"
        if any(isinstance(v, Settings) and k != "__api__" for k, v in vars(cls).items()):
            raise TypeError(f"{name}: expected __api__")
        if not isinstance(spec, Settings):
            raise TypeError(f"{name}: __api__")
        declared = next(
            (
                get_args(b)[0]
                for base in cls.__mro__
                for b in vars(base).get("__orig_bases__", ())
                if get_origin(b) is Api
            ),
            None,
        )
        if not isinstance(spec.account, type) or declared is not spec.account:
            raise TypeError(f"{name}: account")
        validate_settings(name, spec)
        cls.__api_endpoints__ = {}
        limits = {spec.limit.name: spec.limit} if spec.limit else {}
        for key, ep in methods:
            ep.validate(cls, key, spec)
            if ep.limit and limits.setdefault(ep.limit.name, ep.limit) != ep.limit:
                raise TypeError(f"{cls.__name__}.{key}: limit conflict")


class PublicApi(Api[None]):
    """Base for endpoints without an account. Use Settings(NoneType, ...)."""

    def __init__(self, client: Client):
        super().__init__(client, None)


def _auth(spec: Settings[Any], account: Any, headers: Mapping[str, str]) -> dict[str, str]:
    auth = dict(spec.headers(account)) if spec.headers else {}
    names = {h.lower() for h in auth}
    if (
        names & (_FORBID - {"authorization"})
        or len(names) != len(auth)
        or names & {h.lower() for h in headers}
        or any(
            not re.fullmatch("[a-zA-Z0-9-]+", h) or not re.fullmatch(r"[ -~]*", v)
            for h, v in {**auth, **headers}.items()
        )
    ):
        raise ValueError
    return auth


def _limits(spec: Settings[Any], account: Any, limit: Limit | None):
    rules = [rule for rule in (spec.limit, limit) if rule]
    if not rules:
        return ()
    if spec.limit_by is None:
        raise LimitError
    owner = spec.limit_by(account)
    return tuple(rule.by(owner) for rule in rules)


def _target(spec: Settings[Any], account: Any, path: str, parts: _Parts) -> tuple[str, str]:
    base = spec.base_url.rstrip("/")
    url = base + path
    target = url
    if spec.auth_segment:
        segment = spec.auth_segment(account)
        if not re.fullmatch(r"[a-zA-Z0-9_:-]+", segment):
            raise ValueError
        target = base + "/" + segment + path
    if parts.hidden:
        target += "?" + urlencode(parts.hidden)
    return url, target


class Endpoint(Generic[P, T]):
    """Descriptor returning a Call factory on the class and a Bound method on an instance."""

    def __init__(self, fn: Callable[..., Awaitable[T]], verb: str, path: str, limit: Limit | None):
        self.fn, self.verb, self.path, self.limit = fn, verb, path, limit

    def validate(self, cls: type[Api[Any]], key: str, spec: Settings[Any]) -> None:
        name = f"{cls.__name__}.{key}"

        def bad(arg: str) -> Never:
            raise TypeError(f"{name}: {arg}") from None

        if self.limit is not None and (not isinstance(self.limit, Limit) or not spec.limit_by):
            bad("limit / limit_by")
        sig = inspect.signature(self.fn)
        if (
            not inspect.iscoroutinefunction(self.fn)
            or next(iter(sig.parameters), None) != "self"
            or sig.parameters["self"].kind
            not in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ):
            bad("self / async")
        try:
            hints = get_type_hints(self.fn, include_extras=True)
        except Exception as exc:
            missing = getattr(exc, "name", None)
            bad(
                next(
                    (k for k, v in self.fn.__annotations__.items() if missing and missing in str(v)),
                    "annotations",
                )
            )
            return
        params = list(sig.parameters.values())[1:]
        fields = compile_fields(name, self.verb, self.path, params, hints, spec.codec)
        inner, with_meta = result_type(name, hints, spec.codec)

        def build(account: Any, /, *args: Any, **kw: Any) -> Call[T]:
            check_account(spec, account, name)
            k = "arguments"
            try:
                bound = sig.bind(None, *args, **kw)
                bound.apply_defaults()
                pieces = _Parts()
                for param in fields:
                    k = param.name
                    param.apply(pieces, bound.arguments[k])
                headers = pieces.headers
                k = "headers"
                auth = _auth(spec, account, headers)
                k = "limit_by"
                limits = _limits(spec, account, self.limit)
                k = "auth_segment"
                url, target = _target(spec, account, "/" + self.path.format_map(pieces.path), pieces)
                k = "version"
                version = spec.version(account) if spec.version else 0
                req = SafeRequest(
                    url,
                    params=pieces.params,
                    method=self.verb,
                    allow_redirects=False,
                    stateless=True,
                    headers=headers,
                    files=pieces.files or None,
                    data=pieces.form,
                    json_data=pieces.body,
                    limit=limits,
                    retryable=False if self.verb != "GET" else None,
                    middleware=_Attempt(name, spec, auth, url, target, self.verb, version),
                )
            except LimitError:
                build_error: Exception = LimitError(f"{name}: {k}")
            except Exception:
                build_error = ValueError(f"{name}: {k}")
            else:
                return Call(req, parse)
            raise build_error

        async def parse(response: Response) -> Any:
            return await parse_response(response, name, self.verb, spec, inner, with_meta=with_meta)

        build.__qualname__ = name
        # The scheduler inspects the runtime signature to inject callback arguments.
        factory: Any = build
        factory.__signature__ = sig.replace(
            parameters=[inspect.Parameter("account", inspect.Parameter.POSITIONAL_ONLY), *params]
        )
        cls.__api_endpoints__[self] = build

    @overload
    def __get__(self, obj: None, owner: type[Api[A]]) -> Callable[Concatenate[A, P], Call[T]]: ...
    @overload
    def __get__(self, obj: Api[Any], owner: type[Api[Any]]) -> Bound[P, T]: ...
    def __get__(self, obj: Any, owner: type[Api[Any]]) -> Any:
        factory = owner.__api_endpoints__[self]
        return factory if obj is None else obj.__api_bind__(factory)


@dataclass(frozen=True, repr=False)
class Bound(Generic[P, T]):
    """An awaitable method with immutable per-operation overrides."""

    _factory: Callable[..., Call[T]]
    _client: Client
    _account: Any
    _renew: Callable[[Client, Any, int], Awaitable[None]] | None
    _priority: int = 0
    _timeout: float | None = None
    _retryable: bool | None = None

    def options(
        self, *, priority: int | None = None, timeout: float | None = None, retryable: bool | None = None
    ) -> Bound[P, T]:
        """Return a new binding. None leaves the current option unchanged."""
        return replace(
            self,
            _priority=self._priority if priority is None else priority,
            _timeout=self._timeout if timeout is None else timeout,
            _retryable=self._retryable if retryable is None else retryable,
        )

    async def __call__(self, *args: P.args, **kwargs: P.kwargs) -> T:
        last = 0

        def build() -> Call[T]:
            nonlocal last
            call = self._factory(self._account, *args, **kwargs)
            req = call.request
            if isinstance(req.middleware, _Attempt):
                last = req.middleware.version
            req.timeout = self._timeout
            req.priority = self._priority
            if self._retryable is not None:
                req.retryable = self._retryable
            return call

        try:
            return await self._client.fetch(build)
        except ApiError as err:
            renew = self._renew
            if not renew or not err.renew_allowed:
                raise
        try:
            await renew(self._client, self._account, last)
        except Exception:
            error = RuntimeError(f"{self._factory.__qualname__}: token refresh failed")
        else:
            return await self._client.fetch(build)
        raise error


class Decorator(Protocol):
    def __call__(self, fn: Callable[Concatenate[S, P], Awaitable[T]], /) -> Endpoint[P, T]: ...


class _Verb:
    def __init__(self, verb: str):
        self.verb = verb

    def __call__(self, path: str, *, limit: Limit | None = None) -> Decorator:
        def wrap(fn: Callable[Concatenate[S, P], Awaitable[T]], /) -> Endpoint[P, T]:
            return Endpoint(fn, self.verb, path, limit)

        return wrap


get, post, delete = _Verb("GET"), _Verb("POST"), _Verb("DELETE")
