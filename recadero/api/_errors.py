"""Keep useful failure data while removing credentials from public diagnostics."""

import json
import re
from collections.abc import Iterable, Mapping
from copy import copy, deepcopy
from dataclasses import dataclass, field, fields, is_dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus
from weakref import WeakKeyDictionary

from multidict import CIMultiDict
from yarl import URL

from recadero.exceptions import ConnectionFailed, DNSError, HTTPException, ProxyError, TransportTimeout

from ._models import ApiError

_MIN_SUBSTRING_LENGTH = 4
_EXCHANGE_ERRORS = (ApiError, ConnectionFailed, DNSError, ProxyError, TransportTimeout)
# Match the exact exception raised by dispatch without keeping it or its frames alive.
_exchange_failures: WeakKeyDictionary[Exception, Exception] = WeakKeyDictionary()


def error_body(message: str) -> tuple[Any, bool]:
    text = message.lstrip("\ufeff \r\n\t")
    try:
        return json.loads(text), True
    except (ValueError, RecursionError):
        # A partial JSON document cannot be sanitized by field name.
        if text.endswith(" [truncated]") or text.startswith(("{", "[", '"')):
            return "[redacted]", False
        return message, False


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


def _detached(exc: Exception) -> Exception:
    # Called before raising, so the copy has no traceback, cause or hook-added notes.
    clean = copy(exc)
    if isinstance(clean, ApiError):
        clean.headers = CIMultiDict(clean.headers.items())
        clean.body = deepcopy(clean.body)
    return clean


def remember_failure(exc: Exception) -> None:
    # A hook can raise the same public exception types directly, or mutate an
    # exchange error before re-raising it. Only dispatch can vouch for these fields.
    if type(exc) in _EXCHANGE_ERRORS:
        _exchange_failures[exc] = _detached(exc)


def renewal_cause(exc: Exception) -> Exception:
    if type(exc) in _EXCHANGE_ERRORS:
        saved = _exchange_failures.get(exc)
        if saved is not None:
            return _detached(saved)
    return credential_cause(exc)


def credential_cause(exc: Exception) -> Exception:
    # A hook can fail before it discloses its secrets. Read only the innermost
    # frame's coordinates, never the source line, local values or exception text.
    message = f"{type(exc).__name__} in credential hook"
    tb = exc.__traceback__
    if tb is not None:
        while tb.tb_next is not None:
            tb = tb.tb_next
        code = tb.tb_frame.f_code
        message += f" at {Path(code.co_filename).name}:{tb.tb_lineno} in {code.co_name}"
    if isinstance(exc, OSError):
        return OSError(message)
    if isinstance(exc, TypeError):
        return TypeError(message)
    return ValueError(message)


def tokens(data: Any) -> Iterable[str]:
    # The mapper may fail before it produces JSON. Walk input models only
    # on the error path, without following arbitrary links between objects.
    if not isinstance(data, (Mapping, list, tuple)) and not is_dataclass(data):
        data = getattr(data, "__dict__", {})
    seen: set[int] = set()
    pending = [data]
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        entries: Iterable[tuple[Any, Any]]
        if is_dataclass(item) and not isinstance(item, type):
            entries = ((f.name, getattr(item, f.name, None)) for f in fields(item))
        elif isinstance(item, Mapping):
            entries = item.items()
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
            continue
        else:
            continue
        for key, value in entries:
            if isinstance(value, (Mapping, list, tuple)) or is_dataclass(value):
                pending.append(value)
            elif secret_key(str(key)) and value is not None:
                yield str(value)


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
            # A provider may use any name for its credentials. Only standard
            # representation and version metadata are public here.
            if key.lower() in {
                "accept",
                "accept-language",
                "accept-encoding",
                "user-agent",
                "content-type",
                "x-version",
                "x-github-api-version",
            }:
                continue
            values.add(value)
            if " " in value and (secret_key(key) or value.lower().startswith(("bearer ", "basic ", "token "))):
                values.add(value.split(" ", 1)[1].strip())
        for _, v in self.hidden:
            # yarl normalizes an already quoted query before the backend sends it.
            values.update((str(v), URL().with_query(x=str(v)).raw_query_string.removeprefix("x=")))
        for payload in self.payloads:
            values.update(tokens(payload))
        # JSON may contain isolated UTF-16 surrogates. Never let quoting
        # failures expose the original exception while trying to clean it.
        encoded = {
            item
            for value in values
            if value
            for item in (
                value,
                quote(value, safe="", errors="surrogatepass"),
                quote_plus(value, errors="surrogatepass"),
            )
        }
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
        if type(value) in (int, float) and str(value) in self.values:
            return "[redacted]"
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
            if isinstance(current, (json.JSONDecodeError, UnicodeError, HTTPException)):
                return True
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
        if isinstance(exc, json.JSONDecodeError):
            return ValueError(f"invalid JSON at line {exc.lineno}, column {exc.colno}")
        if isinstance(exc, HTTPException):
            data, is_json = error_body(exc.message)
            secrets = self.with_payload(data)
            clean = secrets.clean(data)
            message = json.dumps(clean) if is_json else clean
            return HTTPException(
                secrets.text(exc.url), exc.method, exc.status_code, secrets.headers(exc.headers), message
            )
        if self._sensitive_chain(exc):
            return ValueError(f"{type(exc).__name__}: sensitive exception details removed")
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
