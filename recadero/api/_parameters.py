"""Validate declarations once and compile argument writers."""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from types import UnionType
from typing import (
    Annotated,
    Any,
    TypeVar,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)
from urllib.parse import quote
from uuid import UUID

from multidict import MultiDict

from recadero import File

from ._models import Codec, Header, Query, Reply, _Body, _Form

_OPTIONAL_ARITY = 2
_NAME = r"[A-Za-z_]\w*"
_LIT = r"[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*"
_RESERVED = {"account", "request", "response", "result", "exc", "schedule", "schedule_request", "pipeline"}
_FORBID = {"authorization", "proxy-authorization", "host", "cookie", "content-length", "transfer-encoding"}


def optional_type(tp: Any) -> Any:
    args = get_args(tp)
    if get_origin(tp) in (Union, UnionType) and len(args) == _OPTIONAL_ARITY and type(None) in args:
        return next(t for t in args if t is not type(None))
    return tp


def scalar(tp: Any) -> bool:
    return tp in (str, int, bool, float, date, datetime, UUID) or (isinstance(tp, type) and issubclass(tp, Enum))


def value_type(tp: Any) -> Any:
    inner = optional_type(tp)
    if get_origin(inner) is list:
        return get_args(inner)[0] if get_args(inner) else None
    return inner


def wire_value(raw: Any) -> str | int | float:
    if isinstance(raw, Enum):
        raw = raw.value
    if isinstance(raw, bool):
        return "true" if raw else "false"
    if isinstance(raw, date):
        return raw.isoformat()
    if isinstance(raw, UUID):
        return str(raw)
    if isinstance(raw, (str, int, float)):
        return raw
    raise TypeError("expected a scalar from codec.dump")


def matches(value: Any, tp: Any) -> bool:
    if value is None:
        return optional_type(tp) is not tp
    if get_origin(optional_type(tp)) is list:
        return isinstance(value, list) and all(matches(v, value_type(tp)) for v in value)
    expected = optional_type(tp)
    return type(value) is expected or (type(value) is int and expected is float)


def concrete(tp: Any) -> bool:
    if isinstance(tp, TypeVar) or getattr(tp, "__parameters__", None):
        return False
    return all(concrete(arg) for arg in get_args(tp))


def flat_form(tp: Any) -> bool:
    try:
        if not isinstance(tp, type):
            return False
        fields = get_type_hints(tp)
        return bool(fields) and all(scalar(optional_type(t)) for t in fields.values())
    except Exception:
        return False


@dataclass(repr=False)
class _Parts:
    path: dict[str, str] = field(default_factory=dict)
    params: MultiDict[str | int | float] = field(default_factory=MultiDict[str | int | float])
    hidden: MultiDict[str | int | float] = field(default_factory=MultiDict[str | int | float])
    secret_items: list[tuple[str, Any]] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    files: dict[str, File] = field(default_factory=dict)
    body: Any = None
    form: dict[str, str] | None = None

    def segment(self, f: _Field, value: Any) -> None:
        if not matches(value, f.tp) or value in ("", ".", ".."):
            raise ValueError
        text = str(wire_value(f.codec.dump(value, f.tp)))
        if text in ("", ".", ".."):
            raise ValueError
        self.path[f.name] = quote(text, safe="")

    def json(self, f: _Field, value: Any) -> None:
        self.body = f.codec.dump(value, f.tp)

    def form_fields(self, f: _Field, value: Any) -> None:
        data = f.codec.dump(value, f.tp)
        if not isinstance(data, Mapping) or any(
            type(a) is not str or (b is not None and not scalar(type(b))) for a, b in data.items()
        ):
            raise ValueError
        self.form = {a: str(wire_value(b)) for a, b in data.items() if b is not None}

    def file(self, f: _Field, value: Any) -> None:
        if not isinstance(value, File) or type(value.value) is not bytes:
            raise ValueError
        self.files[f.name] = value

    def header(self, f: _Field, value: Any) -> None:
        self.headers[f.wire] = str(value)

    def query(self, f: _Field, value: Any) -> None:
        target = self.hidden if f.query.secret else self.params
        values = value if isinstance(value, list) else [value]
        if f.query.secret:
            self.secret_items.extend((f.wire, v) for v in values)
        items = [wire_value(f.codec.dump(v, value_type(f.tp))) for v in values]
        if f.query.secret:
            self.secret_items.extend((f.wire, v) for v in items)
        if f.query.csv and items:
            target.add(f.wire, ",".join(map(str, items)))
        else:
            for item in items:
                target.add(f.wire, item)


@dataclass(frozen=True)
class _Field:
    name: str
    wire: str
    tp: Any
    codec: Codec
    write: Callable[[_Parts, _Field, Any], None]
    is_scalar: bool
    query: Query = field(default_factory=Query)

    def apply(self, parts: _Parts, value: Any) -> None:
        if self.is_scalar:
            if not matches(value, self.tp):
                raise ValueError
            if value is None:
                return
        self.write(parts, self, value)


def _validate_field(
    name: str, p: inspect.Parameter, hints: dict[str, Any], path: set[str], codec: Codec
) -> tuple[str, _Field]:
    k = p.name
    if k not in hints or k in _RESERVED or p.kind in (p.VAR_KEYWORD, p.VAR_POSITIONAL):
        raise TypeError(f"{name}: {k}")
    tp = hints[k]
    marks: list[Any] = []
    if get_origin(tp) is Annotated:
        tp, *marks = get_args(tp)
    if len(marks) > 1 or not concrete(tp):
        raise TypeError(f"{name}: {k}")
    mark = marks[0] if marks else None
    if k in path:
        if marks or not scalar(tp) or p.default in (None, "", ".", ".."):
            raise TypeError(f"{name}: {k}")
        return "path", _Field(k, k, tp, codec, _Parts.segment, is_scalar=False)
    if tp is File and not marks:
        return "file", _Field(k, k, tp, codec, _Parts.file, is_scalar=False)
    if isinstance(mark, _Body) and tp is not File and tp is not Any:
        return "json", _Field(k, k, tp, codec, _Parts.json, is_scalar=False)
    if isinstance(mark, _Form) and flat_form(tp):
        return "form", _Field(k, k, tp, codec, _Parts.form_fields, is_scalar=False)
    return _scalar_field(name, k, tp, mark, codec)


def _scalar_field(name: str, k: str, tp: Any, mark: Any, codec: Codec) -> tuple[str, _Field]:
    if isinstance(mark, Header):
        wire = mark.name
        if (
            optional_type(tp) not in (str, int)
            or not isinstance(wire, str)
            or not re.fullmatch("[a-zA-Z0-9-]+", wire)
            or wire.lower() in _FORBID
        ):
            raise TypeError(f"{name}: {k}")
        return "header", _Field(k, wire, tp, codec, _Parts.header, is_scalar=True)
    if mark is None:
        mark = Query()
    if (
        not isinstance(mark, Query)
        or not scalar(value_type(tp))
        or type(mark.secret) is not bool
        or type(mark.csv) is not bool
        or (mark.name is not None and not isinstance(mark.name, str))
    ):
        raise TypeError(f"{name}: {k}")
    wire = k if mark.name is None else mark.name
    return "query", _Field(k, wire, tp, codec, _Parts.query, is_scalar=True, query=mark)


def _check_path(name: str, template: str, params: list[inspect.Parameter]) -> set[str]:
    if not isinstance(template, str):
        raise TypeError(f"{name}: path")
    path = set()
    for segment in template.removesuffix("/").split("/"):
        if re.fullmatch(_LIT, segment):
            continue
        match = re.fullmatch(r"\{(" + _NAME + r")\}(?:\." + _LIT + r")?", segment)
        if not match:
            raise TypeError(f"{name}: path")
        key = match[1]
        if key not in {p.name for p in params}:
            raise TypeError(f"{name}: {key}")
        path.add(key)
    return path


def compile_fields(
    name: str, verb: str, template: str, params: list[inspect.Parameter], hints: dict[str, Any], codec: Codec
) -> list[_Field]:
    path = _check_path(name, template, params)
    fields: list[_Field] = []
    prior: set[str] = set()
    seen: set[tuple[str, str]] = set()
    for p in params:
        kind, plan = _validate_field(name, p, hints, path, codec)
        if kind in {"file", "form", "json"}:
            if (
                verb not in {"POST", "PUT", "PATCH"}
                or "json" in prior
                or (kind == "json" and prior & {"file", "form"})
                or (kind == "form" and "form" in prior)
            ):
                raise TypeError(f"{name}: {p.name}")
            if kind != "file":
                prepare(name, p.name, codec, plan.tp)
        elif p.default is not p.empty and not matches(p.default, plan.tp):
            raise TypeError(f"{name}: {p.name}")
        ident = (kind, plan.wire.lower() if kind == "header" else plan.wire)
        if ident in seen:
            raise TypeError(f"{name}: {p.name}")
        seen.add(ident)
        prior.add(kind)
        fields.append(plan)
    return fields


def prepare(name: str, label: str, codec: Codec, tp: Any) -> None:
    hook = getattr(codec, "prepare", None)
    if hook is not None:
        try:
            hook(tp)
        except Exception as exc:
            raise TypeError(f"{name}: {label}") from exc


def result_type(name: str, hints: dict[str, Any], codec: Codec) -> tuple[Any, bool]:
    result = hints.get("return", Any)
    with_meta = get_origin(result) is Reply
    inner = get_args(result)[0] if with_meta else result
    if not concrete(inner) or inner in (Any, File, Reply) or get_origin(inner) in (Annotated, Reply):
        raise TypeError(f"{name}: return")
    if inner not in (bytes, type(None)):
        prepare(name, "return", codec, inner)
    return inner, with_meta
