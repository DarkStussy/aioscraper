"""Keep useful failure data while removing credentials from public diagnostics."""

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields, is_dataclass, replace
from functools import cached_property
from typing import Any
from urllib.parse import quote, quote_plus

from multidict import CIMultiDict
from yarl import URL

from recadero.exceptions import HTTPException

from ._models import Auth

_MIN_SUBSTRING_LENGTH = 4


def secret_key(key: str) -> bool:
    return key.lower().replace("-", "_") in {
        "authorization",
        "proxy_authorization",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "client_secret",
        "api_key",
        "x_api_key",
        "password",
    }


def tokens(data: Any) -> Iterable[str]:
    credentials = isinstance(data, Auth)
    # The mapper may fail before it produces JSON. Include input fields
    # without following arbitrary links between objects.
    if is_dataclass(data) and not isinstance(data, type):
        data = {f.name: getattr(data, f.name, None) for f in fields(data)}
    elif not isinstance(data, (Mapping, list)):
        data = getattr(data, "__dict__", {})
    seen: set[int] = set()
    pending = [data]
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, Mapping):
            for key, value in item.items():
                # Hooks may fail before they return an authorization header or segment.
                auth_field = credentials and item is data and key in ("key", "value")
                if (auth_field or secret_key(str(key))) and value is not None:
                    yield str(value)
                elif isinstance(value, (Mapping, list)):
                    pending.append(value)
        elif isinstance(item, list):
            pending.extend(item)


@dataclass(frozen=True, repr=False)
class Secrets:
    auth: Mapping[str, str] = field(default_factory=dict)
    segment: str = ""
    hidden: tuple[tuple[str, Any], ...] = ()
    payloads: tuple[Any, ...] = ()

    @cached_property
    def names(self) -> frozenset[str]:
        return frozenset(key for key, _ in self.hidden)

    @cached_property
    def values(self) -> tuple[str, ...]:
        # Only diagnostics need a traversal. Reuse it for the body, headers and cause.
        values = {self.segment, self.segment.partition(":")[-1]}
        for key, value in self.auth.items():
            if secret_key(key) or "token" in key.lower() or "key" in key.lower():
                values.update((value, value.partition(" ")[-1]))
        for _, v in self.hidden:
            # yarl normalizes an already quoted query before the backend sends it.
            values.update((str(v), URL().with_query(x=str(v)).raw_query_string.removeprefix("x=")))
        for payload in self.payloads:
            values.update(tokens(payload))
        encoded = {item for value in values if value for item in (value, quote(value, safe=""), quote_plus(value))}
        return tuple(sorted(encoded, key=len, reverse=True))

    def with_payload(self, data: Any) -> "Secrets":
        return replace(self, payloads=(*self.payloads, data))

    def text(self, value: str) -> str:
        for secret in self.values:
            if secret in value:
                value = (
                    re.sub(r"(?<!\w)" + re.escape(secret) + r"(?!\w)", "[redacted]", value)
                    if len(secret) < _MIN_SUBSTRING_LENGTH
                    else value.replace(secret, "[redacted]")
                )
        return value

    def clean(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {
                self.text(k): "[redacted]" if secret_key(k) or k in self.names else self.clean(v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [self.clean(item) for item in value]
        if isinstance(value, str):
            return self.text(value)
        return value

    def headers(self, headers: Mapping[str, str]) -> CIMultiDict[str]:
        return CIMultiDict((key, "[redacted]" if secret_key(key) else self.text(v)) for key, v in headers.items())

    def _sensitive_chain(self, exc: BaseException) -> bool:
        seen: set[int] = set()
        pending = [exc]
        while pending:
            current = pending.pop()
            if id(current) in seen:
                continue
            seen.add(id(current))
            parts = (str(current), repr(current), *getattr(current, "__notes__", ()))
            if any(self.text(str(part)) != str(part) for part in parts):
                return True
            if isinstance(current, BaseExceptionGroup):
                pending.extend(current.exceptions)
            if nested := current.__cause__ or current.__context__:
                pending.append(nested)
        return False

    def cause(self, exc: Exception) -> Exception:
        # Keep the original exception and traceback when safe. A provider exception may
        # also store credentials in its URL, input data, attributes or nested causes.
        if isinstance(exc, HTTPException):
            try:
                payload = json.loads(exc.message)
            except ValueError:
                message = self.text(exc.message)
            else:
                clean = self.clean(payload)
                message = exc.message if clean == payload else json.dumps(clean)
            url, headers = self.text(exc.url), self.headers(exc.headers)
            if url != exc.url or message != exc.message or headers != exc.headers:
                return HTTPException(url, exc.method, exc.status_code, headers, message)
        if self._sensitive_chain(exc):
            return ValueError(f"{type(exc).__name__}: {self.text(str(exc))}")
        return exc


def _location(exc: BaseException) -> tuple[str, ...]:
    if isinstance(exc, KeyError) and exc.args:
        return (str(exc.args[0]),)
    errors: Any = getattr(exc, "errors", None)
    if callable(errors):
        try:
            details: Any = errors()
            return tuple(map(str, details[0]["loc"]))
        except (IndexError, KeyError, TypeError):
            pass
    if field_name := getattr(exc, "field", None):
        return (str(field_name),)
    # A missing required field has no input value to carry a trail.
    missing = getattr(exc, "fields", None)
    if isinstance(missing, (set, frozenset)) and missing:
        return (min(map(str, missing)),)
    return ()


def error_field(exc: Exception) -> str:
    """Return the first located error, assembling a path across nested groups."""
    seen: set[int] = set()
    pending: list[tuple[BaseException, tuple[str, ...]]] = [(exc, ())]
    while pending:
        current, prefix = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        # Adaptix adds one structured trail per exception, including group nodes.
        trail = getattr(current, "_adaptix_struct_trail", ())
        path = prefix + tuple(str(getattr(part, "name", part)) for part in trail)
        if isinstance(current, BaseExceptionGroup):
            pending.extend((child, path) for child in reversed(current.exceptions))
            continue
        location = path + _location(current)
        if location:
            return ".".join(location)
        if current.__cause__ is not None:
            pending.append((current.__cause__, path))
    return "response"
