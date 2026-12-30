"""Compile declarations into Call factories and awaitable bound methods."""

from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from enum import Enum, auto
from http import HTTPStatus
from types import MappingProxyType
from typing import (
    Any,
    ClassVar,
    Concatenate,
    Generic,
    Literal,
    ParamSpec,
    Protocol,
    TypeVar,
    cast,
    get_args,
    get_origin,
    get_type_hints,
    overload,
)
from urllib.parse import urlencode

from recadero import Call, Client, Limit, LimitError, Response

from ._dispatch import SafeRequest, _Attempt, parse_response
from ._errors import Secrets
from ._models import ApiError, Auth
from ._parameters import _FORBID, ArgumentError, _Parts, compile_fields, optional_type, result_type
from ._renew import Flight, flight
from ._service import ErrorHandler, Mode, S, Service, ServiceBuilder, Unwrap, validate_url

A = TypeVar("A", bound=Auth | None)
P = ParamSpec("P")
T = TypeVar("T")
Factory = Callable[..., Call[Any]]


@dataclass(frozen=True, repr=False)
class _Method:
    factory: Factory
    build_at: Factory
    renewable: bool


@dataclass(frozen=True, repr=False)
class _Definition:
    service: Service
    methods: Mapping[_Endpoint[Any, Any], _Method]


class Api(Generic[A]):
    """Borrow a Client and bind one context. Api[Token | None] also accepts an explicit guest."""

    _api_definition: ClassVar[_Definition | None] = None

    def __init__(self, client: Client, account: A, *, base_url: str | None = None):
        spec = _definition(type(self)).service
        spec.check_context(account, type(self).__name__)
        if base_url is not None:
            validate_url(type(self).__name__, base_url)
        self.__base_url = base_url if base_url is not None else spec.base_url
        self.__client = client
        self.__account = account

    def _bind(self, method: _Method) -> Bound[..., Any]:
        return Bound(method.build_at, self.__client, self.__account, method.renewable, self.__base_url)

    def __init_subclass__(cls, *, base_url: str | None = None) -> None:
        super().__init_subclass__()
        if "__api__" in vars(cls) or "_api_definition" in vars(cls):
            raise TypeError(f"{cls.__name__}: use a ServiceBuilder decorator for service settings")
        if sum(issubclass(base, Api) for base in cls.__bases__) > 1:
            raise TypeError(f"{cls.__name__}: cannot combine multiple API bases with different service settings")
        inherited = cls._api_definition
        if inherited is None:
            # The root decorator runs after __init_subclass__.
            if base_url is not None:
                raise TypeError(f"{cls.__name__}: base_url requires a configured base service")
            return
        spec = inherited.service
        if base_url is not None:
            spec = replace(spec, base_url=base_url)
        _compile(cls, spec)


class PublicApi(Api[None]):
    """Base for endpoints without credentials."""

    def __init__(self, client: Client, *, base_url: str | None = None):
        super().__init__(client, None, base_url=base_url)


def _definition(cls: type[Api[Any]]) -> _Definition:
    definition = cls._api_definition
    if definition is None:
        raise TypeError(f"{cls.__name__}: missing ServiceBuilder decorator")
    return definition


def _context(cls: type[Api[Any]]) -> tuple[type[Auth] | None, bool]:
    if issubclass(cls, PublicApi):
        return None, False
    for base in cls.__mro__:
        for original in vars(base).get("__orig_bases__", ()):
            if get_origin(original) is Api:
                declared = get_args(original)[0]
                context = optional_type(declared)
                if isinstance(context, type) and context is not Any and issubclass(context, Auth):
                    return context, context is not declared
    raise TypeError(f"{cls.__name__}: account: declare an Auth subclass in Api[Token] or Api[Token | None]")


def configure(
    cls: type[Api[Any]],
    builder: ServiceBuilder,
    base_url: str,
    limit: Limit | None,
    anonymous_key: str | int | None,
    unwrap: Unwrap | None,
    error: ErrorHandler | None,
) -> None:
    if not issubclass(cls, Api) or cls in (Api, PublicApi):
        raise TypeError(f"{cls.__name__}: expected an Api or PublicApi subclass")
    if cls._api_definition is not None:
        raise TypeError(f"{cls.__name__}: service already configured")
    context, guest = _context(cls)
    spec = Service(
        builder,
        base_url,
        context,
        guest,
        limit,
        anonymous_key,
        builder.unwrap if unwrap is None else unwrap,
        builder.error if error is None else error,
    )
    _compile(cls, spec)


def _compile(cls: type[Api[Any]], spec: Service) -> None:
    # Hidden descriptors can still be invoked through super() on this subclass.
    methods = [(k, v) for base in reversed(cls.__mro__) for k, v in vars(base).items() if isinstance(v, _Endpoint)]
    spec.validate(f"{cls.__name__}.{methods[0][0] if methods else '__init__'}")
    if not methods and spec.limit:
        spec.policy(f"{cls.__name__}.__init__", None, None)
    limits = {spec.limit.name: spec.limit} if spec.limit else {}
    compiled = {}
    for key, ep in methods:
        compiled[ep] = ep.compile(cls, key, spec)
        if ep.limit and limits.setdefault(ep.limit.name, ep.limit) != ep.limit:
            raise TypeError(f"{cls.__name__}.{key}: limit conflict")
    cls._api_definition = _Definition(spec, MappingProxyType(compiled))


def _auth(spec: Service, account: Auth | None, headers: Mapping[str, str]) -> dict[str, str]:
    auth: dict[str, str] = {}
    if account is not None and spec.context and spec.context.headers is not Auth.headers:
        auth = dict(account.headers())
    if account is not None and not auth and spec.context and spec.context.auth_segment is Auth.auth_segment:
        raise ArgumentError("credentials produced no headers")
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
        raise ArgumentError("invalid, duplicate or reserved header name or invalid header value")
    return auth


def _limits(spec: Service, account: Auth | None, limit: Limit | None):
    rules = [rule for rule in (spec.limit, limit) if rule]
    if not rules:
        return ()
    owner = spec.anonymous_key if account is None else account.limit_key()
    if owner is None:
        raise LimitError
    return tuple(rule.by(owner) for rule in rules)


def _target(spec: Service, account: Auth | None, path: str, parts: _Parts, base_url: str) -> tuple[str, str, str]:
    base = base_url.rstrip("/")
    url = base + path
    target = url
    segment = ""
    if account is not None and spec.context and spec.context.auth_segment is not Auth.auth_segment:
        segment = account.auth_segment()
        if not re.fullmatch(r"[a-zA-Z0-9_:-]+", segment):
            raise ArgumentError("expected one nonempty URL segment containing letters, digits or _:-")
        target = base + "/" + segment + path
    if parts.hidden:
        target += "?" + urlencode(list(parts.hidden.items()))
    return url, target, segment


def _hints(fn: Callable[..., Any], name: str) -> dict[str, Any]:
    try:
        return get_type_hints(fn, include_extras=True)
    except Exception as exc:
        missing = getattr(exc, "name", None)
        arg = next(
            (k for k, v in fn.__annotations__.items() if missing and missing in str(v)),
            "annotations",
        )
        raise TypeError(f"{name}: {arg}: cannot resolve type annotation") from exc


def _build_reason(exc: Exception, operation: str) -> str:
    # Never interpolate arbitrary mapper or user hook exceptions into the public error.
    if isinstance(exc, ArgumentError) or operation == "bind":
        return str(exc)
    if isinstance(exc, LimitError):
        return "expected a nonempty string or integer limit key"
    return f"{operation} failed ({type(exc).__name__})"


def _signature(fn: Callable[..., Any], name: str) -> inspect.Signature:
    sig = inspect.signature(fn)
    if (
        not inspect.iscoroutinefunction(fn)
        or next(iter(sig.parameters), None) != "self"
        or sig.parameters["self"].kind
        not in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ):
        raise TypeError(f"{name}: self / async: declare an async method with self as its first parameter")
    return sig


def _set_signatures(
    factory: Any,
    build_at: Any,
    sig: inspect.Signature,
    params: list[inspect.Parameter],
    result: Any,
    spec: Service,
    mode: Mode,
) -> None:
    # The scheduler inspects the signature to inject callback arguments.
    account_type: Any = spec.context if spec.context is not None else type(None)
    if spec.guest and mode != "required":
        account_type = account_type | None
    context = inspect.Parameter("account", inspect.Parameter.POSITIONAL_ONLY, annotation=account_type)
    factory.__signature__ = sig.replace(parameters=[context, *params], return_annotation=cast(Any, Call)[result])
    build_at.__signature__ = sig.replace(parameters=params)


class _Endpoint(Generic[P, T]):
    """Descriptor returning a Call factory on the class and a Bound method on an instance."""

    def __init__(
        self, fn: Callable[..., Awaitable[T]], verb: str, path: str, limit: Limit | None, auth: Mode | None = None
    ):
        self.fn, self.verb, self.path, self.limit = fn, verb, path, limit
        self.auth: Mode | None = auth

    def compile(self, cls: type[Api[Any]], key: str, spec: Service) -> _Method:
        name = f"{cls.__name__}.{key}"

        mode = spec.policy(name, self.auth, self.limit)
        sig = _signature(self.fn, name)
        hints = _hints(self.fn, name)
        params = list(sig.parameters.values())[1:]
        fields = compile_fields(name, self.verb, self.path, params, hints, spec.builder)
        inner, with_meta = result_type(name, hints, spec.loader)

        def build_at(base_url: str, account: Any, /, *args: Any, **kw: Any) -> Call[T]:
            spec.check_context(account, name)
            if account is None and mode == "required":
                raise TypeError(f"{name}: auth: credentials required")
            if mode == "none":
                account = None
            k = "arguments"
            pieces = _Parts()
            value: Any = None
            operation = "bind"
            try:
                bound = sig.bind(None, *args, **kw)
                bound.apply_defaults()
                operation = "dump"
                for param in fields:
                    k = param.name
                    value = bound.arguments[k]
                    param.apply(pieces, value)
                headers = pieces.headers
                operation = "credential hook"
                k = "headers"
                auth = _auth(spec, account, headers)
                k = "limit_key"
                limits = _limits(spec, account, self.limit)
                k = "auth_segment"
                url, target, segment = _target(spec, account, "/" + self.path.format_map(pieces.path), pieces, base_url)
                pieces.secret_items.extend(pieces.hidden.items())
                secrets = Secrets(auth, segment, tuple(pieces.secret_items), (pieces.form or pieces.body,))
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
                    middleware=_Attempt(name, spec, auth, url, target, self.verb, secrets),
                )
            except Exception as exc:
                error = LimitError if isinstance(exc, LimitError) else ValueError
                secrets = Secrets(hidden=tuple(pieces.secret_items), payloads=(value, account))
                cause = secrets.cause(exc)
                reason = _build_reason(exc, operation)
            else:

                async def parse(response: Response) -> Any:
                    return await parse_response(response, name, self.verb, spec, inner, secrets, with_meta=with_meta)

                return Call(req, parse)
            raise error(f"{name}: {k}: {reason}") from cause

        def build(account: Any, /, *args: Any, **kw: Any) -> Call[T]:
            return build_at(spec.base_url, account, *args, **kw)

        build_at.__qualname__ = build.__qualname__ = name
        _set_signatures(build, build_at, sig, params, hints["return"], spec, mode)
        renewable = mode != "none" and spec.context is not None and spec.context.renew is not Auth.renew
        return _Method(build, build_at, renewable)

    def _resolve(self, obj: Api[Any] | None, owner: type[Api[Any]]) -> Any:
        method = _definition(owner).methods[self]
        return method.factory if obj is None else Api._bind(obj, method)


class Endpoint(_Endpoint[P, T]):
    """Require a concrete context for authenticated factories, even on a mixed service."""

    @overload
    def __get__(self, obj: None, owner: type[Api[A | None]]) -> Callable[Concatenate[A, P], Call[T]]: ...
    @overload
    def __get__(self, obj: None, owner: type[Api[A]]) -> Callable[Concatenate[A, P], Call[T]]: ...
    @overload
    def __get__(self, obj: Api[Any], owner: type[Api[Any]]) -> Bound[P, T]: ...
    def __get__(self, obj: Any, owner: type[Api[Any]]) -> Any:
        return self._resolve(obj, owner)


class _GuestEndpoint(_Endpoint[P, T]):
    @overload
    def __get__(self, obj: None, owner: type[Api[A]]) -> Callable[Concatenate[A, P], Call[T]]: ...
    @overload
    def __get__(self, obj: Api[Any], owner: type[Api[Any]]) -> Bound[P, T]: ...
    def __get__(self, obj: Any, owner: type[Api[Any]]) -> Any:
        return self._resolve(obj, owner)


@dataclass(frozen=True, repr=False)
class Bound(Generic[P, T]):
    """An awaitable method with immutable per-operation overrides."""

    _factory: Callable[..., Call[T]]
    _client: Client
    _account: Auth | None
    _renewable: bool
    _base_url: str
    _priority: int = 0
    _timeout: float | None = None
    _retryable: bool | None = None

    @property
    def __signature__(self) -> inspect.Signature:
        return inspect.signature(self._factory)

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
        shared: Flight | None = None
        secrets = Secrets()

        def build() -> Call[T]:
            nonlocal shared, secrets
            call = self._factory(self._base_url, self._account, *args, **kwargs)
            req = call.request
            if self._renewable and self._account is not None and isinstance(req.middleware, _Attempt):
                shared = flight(self._client, self._account)
                secrets = req.middleware.secrets
            req.timeout = self._timeout
            req.priority = self._priority
            if self._retryable is not None:
                req.retryable = self._retryable
            return call

        try:
            return await self._client.fetch(build)
        except ApiError as err:
            if err.status_code != HTTPStatus.UNAUTHORIZED or self._account is None or not shared:
                raise
        try:
            await shared.refresh(self._client, self._account)
        except Exception as exc:
            cause = secrets.with_payload(self._account).cause(exc)
        else:
            return await self._client.fetch(build)
        raise RuntimeError(f"{self._factory.__qualname__}: token refresh failed") from cause


class Decorator(Protocol):
    def __call__(self, fn: Callable[Concatenate[S, P], Awaitable[T]], /) -> Endpoint[P, T]: ...


class _GuestDecorator(Protocol):
    def __call__(self, fn: Callable[Concatenate[S, P], Awaitable[T]], /) -> _GuestEndpoint[P, T]: ...


class _Default(Enum):
    INHERIT = auto()


class _Verb:
    def __init__(self, verb: str):
        self.verb = verb

    @overload
    def __call__(self, path: str, *, limit: Limit | None = None, auth: Literal["required"] = ...) -> Decorator: ...
    @overload
    def __call__(
        self, path: str, *, limit: Limit | None = None, auth: Literal["none", "optional"]
    ) -> _GuestDecorator: ...
    def __call__(
        self, path: str, *, limit: Limit | None = None, auth: Mode | _Default = _Default.INHERIT
    ) -> Decorator | _GuestDecorator:
        mode = None if auth is _Default.INHERIT else auth
        if auth in ("none", "optional"):

            def guest(fn: Callable[Concatenate[S, P], Awaitable[T]], /) -> _GuestEndpoint[P, T]:
                return _GuestEndpoint(fn, self.verb, path, limit, mode)

            return guest

        def wrap(fn: Callable[Concatenate[S, P], Awaitable[T]], /) -> Endpoint[P, T]:
            if auth is None:
                raise TypeError(f'{fn.__qualname__}: auth: use "none" for an anonymous request')
            return Endpoint(fn, self.verb, path, limit, mode)

        return wrap


get, post, put, patch, delete = (_Verb(v) for v in ("GET", "POST", "PUT", "PATCH", "DELETE"))
