"""Keep useful failure data while removing credentials from public diagnostics."""

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields, is_dataclass
from typing import Any
from urllib.parse import quote, quote_plus

from multidict import CIMultiDict
from yarl import URL

from recadero.exceptions import HTTPException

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
    # The codec may fail before it produces JSON. Include fields of the input
    # model in that case, without following arbitrary links between objects.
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
                if secret_key(str(key)) and value is not None:
                    yield str(value)
                elif isinstance(value, (Mapping, list)):
                    pending.append(value)
        elif isinstance(item, list):
            pending.extend(item)


@dataclass(frozen=True, repr=False)
class Secrets:
    values: tuple[str, ...] = ()
    names: frozenset[str] = frozenset()

    @classmethod
    def collect(
        cls, headers: Mapping[str, str], segment: str, hidden: Iterable[tuple[str, Any]], body: Any
    ) -> "Secrets":
        values = {segment, segment.partition(":")[-1]}
        names = set()
        for key, value in headers.items():
            if secret_key(key) or "token" in key.lower() or "key" in key.lower():
                values.update((value, value.partition(" ")[-1]))
        for key, v in hidden:
            names.add(key)
            # yarl normalizes an already quoted query before the backend sends it.
            values.update((str(v), URL().with_query(x=str(v)).raw_query_string.removeprefix("x=")))
        values.update(tokens(body))
        encoded = {item for value in values if value for item in (value, quote(value, safe=""), quote_plus(value))}
        return cls(tuple(sorted(encoded, key=len, reverse=True)), frozenset(names))

    def with_payload(self, data: Any) -> "Secrets":
        extra = self.collect({}, "", (), data)
        return Secrets(self.values + extra.values, self.names)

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
        seen = set()
        while id(exc) not in seen:
            seen.add(id(exc))
            nested = exc.__cause__ or exc.__context__
            if nested is None:
                break
            if self.text(str(nested)) != str(nested) or self.text(repr(nested)) != repr(nested):
                return True
            exc = nested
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
        message = str(exc)
        safe = self.text(message)
        if safe != message or self.text(repr(exc)) != repr(exc) or self._sensitive_chain(exc):
            return ValueError(f"{type(exc).__name__}: {safe}")
        return exc


def error_field(exc: Exception) -> str:
    if isinstance(exc, KeyError) and exc.args:
        return str(exc.args[0])
    errors: Any = getattr(exc, "errors", None)
    if callable(errors):
        try:
            details: Any = errors()
            path = details[0]["loc"]
            if path:
                return ".".join(map(str, path))
        except (IndexError, KeyError, TypeError):
            pass
    return str(getattr(exc, "field", "response"))
