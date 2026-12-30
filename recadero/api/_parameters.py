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
    Literal,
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

from ._errors import secret_key
from ._models import Dumper, Header, Loader, Query, Reply, _Body, _Form
from ._service import ServiceBuilder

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


class ArgumentError(ValueError):
    """A validation reason that can be shown without exposing argument values."""


def scalar(tp: Any) -> bool:
    if get_origin(tp) is Literal:
        choices = get_args(tp)
        return bool(choices) and all(isinstance(choice, (str, int, Enum)) for choice in choices)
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
    raise ArgumentError("dumper.dump must return a scalar")


def _check_header(value: Any) -> None:
    if value is not None and not re.fullmatch(r"[ -~]*", str(value)):
        raise ArgumentError("invalid header value")


def check_value(value: Any, tp: Any) -> None:
    if tp is File:
        if not isinstance(value, File) or type(value.value) is not bytes:
            raise ArgumentError("expected a File with a bytes payload")
        return
    expected = optional_type(tp)
    if value is None and expected is not tp:
        return
    if get_origin(expected) is Literal:
        if not any(type(value) is type(choice) and value == choice for choice in get_args(expected)):
            raise ArgumentError("expected one of the declared Literal choices")
        return
    if get_origin(expected) is list:
        if not isinstance(value, list):
            raise ArgumentError(f"expected list, got {type(value).__name__}")
        for index, item in enumerate(value):
            try:
                check_value(item, value_type(expected))
            except ArgumentError as exc:
                raise ArgumentError(f"element {index}: {exc}") from exc
        return
    if type(value) is not expected and not (type(value) is int and expected is float):
        raise ArgumentError(f"expected {expected.__name__}, got {type(value).__name__}")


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
        check_value(value, f.tp)
        if value in ("", ".", ".."):
            raise ArgumentError("path segment cannot be empty, '.' or '..'")
        text = str(wire_value(f.dumper.dump(value, f.tp)))
        if text in ("", ".", ".."):
            raise ArgumentError("dumper.dump produced an empty or dot path segment")
        self.path[f.name] = quote(text, safe="")

    def json(self, f: _Field, value: Any) -> None:
        self.body = f.dumper.dump(value, f.tp)

    def form_fields(self, f: _Field, value: Any) -> None:
        data = f.dumper.dump(value, f.tp)
        if not isinstance(data, Mapping) or any(
            type(a) is not str or (b is not None and not scalar(type(b))) for a, b in data.items()
        ):
            raise ArgumentError("dumper.dump must return a flat mapping with string keys and scalar values")
        self.form = {a: str(wire_value(b)) for a, b in data.items() if b is not None}

    def file(self, f: _Field, value: Any) -> None:
        check_value(value, File)
        self.files[f.name] = value

    def header(self, f: _Field, value: Any) -> None:
        _check_header(value)
        if secret_key(f.wire):
            self.secret_items.append((f.wire, value))
        self.headers[f.wire] = str(value)

    def query(self, f: _Field, value: Any) -> None:
        target = self.hidden if f.query.secret else self.params
        values = value if isinstance(value, list) else [value]
        if f.query.secret:
            self.secret_items.extend((f.wire, v) for v in values)
        items = [wire_value(f.dumper.dump(v, value_type(f.tp))) for v in values]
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
    dumper: Dumper
    write: Callable[[_Parts, _Field, Any], None]
    is_scalar: bool
    query: Query = field(default_factory=Query)

    def apply(self, parts: _Parts, value: Any) -> None:
        if self.is_scalar:
            check_value(value, self.tp)
            if value is None:
                return
        self.write(parts, self, value)


def _validate_field(
    name: str, p: inspect.Parameter, hints: dict[str, Any], path: set[str], builder: ServiceBuilder
) -> tuple[str, _Field]:
    k = p.name
    if k not in hints:
        raise TypeError(f"{name}: {k}: missing type annotation")
    if k in _RESERVED:
        raise TypeError(f"{name}: {k}: reserved for callback injection")
    if p.kind in (p.VAR_KEYWORD, p.VAR_POSITIONAL):
        raise TypeError(f"{name}: {k}: variadic arguments are not supported")
    tp = hints[k]
    marks: list[Any] = []
    if get_origin(tp) is Annotated:
        tp, *marks = get_args(tp)
    if len(marks) > 1:
        raise TypeError(f"{name}: {k}: use only one parameter marker")
    if not concrete(tp):
        raise TypeError(f"{name}: {k}: expected a concrete type without type variables")
    mark = marks[0] if marks else None
    if k in path:
        if marks or not scalar(tp):
            raise TypeError(f"{name}: {k}: path parameters require an unmarked, non-nullable scalar")
        if p.default in (None, "", ".", ".."):
            raise TypeError(f"{name}: {k}: invalid default for a path segment")
        return "path", _Field(
            k,
            k,
            tp,
            builder._dumper(builder.path_dumper),
            _Parts.segment,
            is_scalar=False,
        )
    if tp is File and not marks:
        return "file", _Field(k, k, tp, builder.mapper, _Parts.file, is_scalar=False)
    if isinstance(mark, _Body):
        if tp in (File, Any):
            raise TypeError(f"{name}: {k}: Body requires a concrete JSON type")
        return "json", _Field(
            k,
            k,
            tp,
            builder._dumper(builder.body_dumper),
            _Parts.json,
            is_scalar=False,
        )
    if isinstance(mark, _Form):
        if not flat_form(tp):
            raise TypeError(f"{name}: {k}: Form requires a flat model with annotated scalar fields")
        return "form", _Field(
            k,
            k,
            tp,
            builder._dumper(builder.form_dumper),
            _Parts.form_fields,
            is_scalar=False,
        )
    return _scalar_field(name, k, tp, mark, builder)


def _scalar_field(name: str, k: str, tp: Any, mark: Any, builder: ServiceBuilder) -> tuple[str, _Field]:
    if isinstance(mark, Header):
        wire = mark.name
        if optional_type(tp) not in (str, int):
            raise TypeError(f"{name}: {k}: a header requires str or int, optionally nullable")
        if not isinstance(wire, str) or not re.fullmatch("[a-zA-Z0-9-]+", wire) or wire.lower() in _FORBID:
            raise TypeError(f"{name}: {k}: invalid or reserved header name")
        return "header", _Field(k, wire, tp, builder.mapper, _Parts.header, is_scalar=True)
    if mark is None:
        mark = Query()
    if not isinstance(mark, Query):
        raise TypeError(f"{name}: {k}: unknown parameter marker")
    if not scalar(value_type(tp)):
        raise TypeError(f"{name}: {k}: this type is not supported in a query")
    if (
        type(mark.secret) is not bool
        or type(mark.csv) is not bool
        or (mark.name is not None and not isinstance(mark.name, str))
    ):
        raise TypeError(f"{name}: {k}: Query expects a string name and boolean secret and csv flags")
    wire = k if mark.name is None else mark.name
    return "query", _Field(
        k,
        wire,
        tp,
        builder._dumper(builder.query_dumper),
        _Parts.query,
        is_scalar=True,
        query=mark,
    )


def _check_path(name: str, template: str, params: list[inspect.Parameter]) -> set[str]:
    if not isinstance(template, str):
        raise TypeError(f"{name}: path: expected a relative path string")
    path = set()
    for segment in template.removesuffix("/").split("/"):
        if re.fullmatch(_LIT, segment):
            continue
        match = re.fullmatch(r"\{(" + _NAME + r")\}(?:\." + _LIT + r")?", segment)
        if not match:
            raise TypeError(f"{name}: path: invalid segment or placeholder in relative path")
        key = match[1]
        if key not in {p.name for p in params}:
            raise TypeError(f"{name}: {key}: path placeholder has no matching argument")
        path.add(key)
    return path


def compile_fields(
    name: str, verb: str, template: str, params: list[inspect.Parameter], hints: dict[str, Any], builder: ServiceBuilder
) -> list[_Field]:
    path = _check_path(name, template, params)
    fields: list[_Field] = []
    prior: set[str] = set()
    seen: set[tuple[str, str]] = set()
    for p in params:
        kind, plan = _validate_field(name, p, hints, path, builder)
        if kind in {"file", "form", "json"}:
            if verb not in {"POST", "PUT", "PATCH"}:
                raise TypeError(f"{name}: {p.name}: {verb} cannot send a body, form or file")
            if "json" in prior or (kind == "json" and prior & {"file", "form"}):
                raise TypeError(f"{name}: {p.name}: Body cannot be combined with another body, form or file")
            if kind == "form" and "form" in prior:
                raise TypeError(f"{name}: {p.name}: only one Form parameter is allowed")
            if kind != "file":
                prepare(name, p.name, plan.dumper, plan.tp)
        if kind not in {"form", "json"} and p.default is not p.empty:
            try:
                check_value(p.default, plan.tp)
                if kind == "header":
                    _check_header(p.default)
            except ArgumentError as exc:
                raise TypeError(f"{name}: {p.name}: invalid default, {exc}") from exc
        if kind in {"path", "query"}:
            prepare(name, p.name, plan.dumper, value_type(plan.tp))
        ident = (kind, plan.wire.lower() if kind == "header" else plan.wire)
        if ident in seen:
            raise TypeError(f"{name}: {p.name}: duplicate {kind} name")
        seen.add(ident)
        prior.add(kind)
        fields.append(plan)
    return fields


def prepare(name: str, label: str, converter: Dumper | Loader, tp: Any) -> None:
    hook = getattr(converter, "prepare", None)
    if hook is not None:
        try:
            hook(tp)
        except Exception as exc:
            raise TypeError(f"{name}: {label}: prepare rejected the declared type") from exc


def result_type(name: str, hints: dict[str, Any], loader: Loader) -> tuple[Any, bool]:
    result = hints.get("return", Any)
    with_meta = get_origin(result) is Reply
    inner = get_args(result)[0] if with_meta else result
    if not concrete(inner) or inner in (Any, File, Reply) or get_origin(inner) in (Annotated, Reply):
        raise TypeError(f"{name}: return: expected a concrete result type or Reply[T]")
    if inner not in (bytes, type(None)):
        prepare(name, "return", loader, inner)
    return inner, with_meta
