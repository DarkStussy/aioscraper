"""Validate declarations once and compile argument writers."""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import (
    Annotated,
    Any,
    TypeVar,
    get_args,
    get_origin,
    get_type_hints,
)
from urllib.parse import quote

from recadero import File

from ._models import Codec, Header, Query, Reply, _Body, _Form

_OPTIONAL_ARITY = 2
_NAME = r"[A-Za-z_]\w*"
_LIT = r"[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*"
_RESERVED = {"account", "request", "response", "result", "exc", "schedule", "schedule_request", "pipeline"}
_FORBID = {"authorization", "proxy-authorization", "host", "cookie", "content-length", "transfer-encoding"}


def scalar(tp: Any) -> bool:
    return tp in (str, int) or (
        type(None) in get_args(tp)
        and len(get_args(tp)) == _OPTIONAL_ARITY
        and all(t in (str, int, type(None)) for t in get_args(tp))
    )


def concrete(tp: Any) -> bool:
    if isinstance(tp, TypeVar) or getattr(tp, "__parameters__", None):
        return False
    return all(concrete(arg) for arg in get_args(tp))


def flat_form(tp: Any) -> bool:
    try:
        if not isinstance(tp, type):
            return False
        fields = get_type_hints(tp)
        return bool(fields) and all(scalar(t) for t in fields.values())
    except Exception:
        return False


@dataclass(repr=False)
class _Parts:
    path: dict[str, str] = field(default_factory=dict)
    params: dict[str, str | int | float] = field(default_factory=dict)
    hidden: dict[str, str | int] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    files: dict[str, File] = field(default_factory=dict)
    body: Any = None
    form: dict[str, str] | None = None

    def segment(self, f: _Field, value: Any) -> None:
        if type(value) is not f.tp or str(value) in ("", ".", ".."):
            raise ValueError
        self.path[f.name] = quote(str(value), safe="")

    def json(self, f: _Field, value: Any) -> None:
        self.body = f.codec.dump(value, f.tp)

    def form_fields(self, f: _Field, value: Any) -> None:
        data = f.codec.dump(value, f.tp)
        if not isinstance(data, Mapping) or any(
            type(a) is not str or type(b) not in (str, int, type(None)) for a, b in data.items()
        ):
            raise ValueError
        self.form = {a: str(b) for a, b in data.items() if b is not None}

    def file(self, f: _Field, value: Any) -> None:
        if not isinstance(value, File) or type(value.value) is not bytes:
            raise ValueError
        self.files[f.name] = value

    def header(self, f: _Field, value: Any) -> None:
        self.headers[f.wire] = str(value)

    def query(self, f: _Field, value: Any) -> None:
        self.params[f.wire] = value

    def secret(self, f: _Field, value: Any) -> None:
        self.hidden[f.wire] = value


@dataclass(frozen=True)
class _Field:
    name: str
    wire: str
    tp: Any
    codec: Codec
    write: Callable[[_Parts, _Field, Any], None]
    is_scalar: bool

    def apply(self, parts: _Parts, value: Any) -> None:
        if self.is_scalar:
            if type(value) is not self.tp and type(value) not in get_args(self.tp):
                raise ValueError
            if value is None:
                return
        self.write(parts, self, value)


def _validate_field(
    name: str, p: inspect.Parameter, hints: dict[str, Any], path: list[str], codec: Codec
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
    if "{" + k + "}" in path:
        if marks or tp not in (str, int) or p.default in (None, "", ".", ".."):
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
    if not scalar(tp):
        raise TypeError(f"{name}: {k}")
    if isinstance(mark, Header):
        wire = mark.name
        if not isinstance(wire, str) or not re.fullmatch("[a-zA-Z0-9-]+", wire) or wire.lower() in _FORBID:
            raise TypeError(f"{name}: {k}")
        return "header", _Field(k, wire, tp, codec, _Parts.header, is_scalar=True)
    if not isinstance(mark, Query) or type(mark.secret) is not bool:
        raise TypeError(f"{name}: {k}")
    wire = k if mark.name is None else mark.name
    if not isinstance(wire, str) or not re.fullmatch(_NAME, wire):
        raise TypeError(f"{name}: {k}")
    return "query", _Field(k, wire, tp, codec, _Parts.secret if mark.secret else _Parts.query, is_scalar=True)


def _check_path(name: str, template: str, params: list[inspect.Parameter]) -> list[str]:
    if not isinstance(template, str):
        raise TypeError(f"{name}: path")
    path = template.split("/")
    for segment in path:
        if re.fullmatch(_LIT, segment):
            continue
        if not re.fullmatch(r"\{" + _NAME + r"\}", segment):
            raise TypeError(f"{name}: path")
        if segment[1:-1] not in {p.name for p in params}:
            raise TypeError(f"{name}: {segment[1:-1]}")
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
                verb != "POST"
                or "json" in prior
                or (kind == "json" and prior & {"file", "form"})
                or (kind == "form" and "form" in prior)
            ):
                raise TypeError(f"{name}: {p.name}")
            if kind != "file":
                prepare(name, p.name, codec, plan.tp)
        elif p.default is not p.empty and type(p.default) is not plan.tp and type(p.default) not in get_args(plan.tp):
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
        except Exception:
            pass
        else:
            return
        raise TypeError(f"{name}: {label}")


def result_type(name: str, hints: dict[str, Any], codec: Codec) -> tuple[Any, bool]:
    result = hints.get("return", Any)
    with_meta = get_origin(result) is Reply
    inner = get_args(result)[0] if with_meta else result
    if not concrete(inner) or inner in (Any, File, Reply) or get_origin(inner) in (Annotated, Reply):
        raise TypeError(f"{name}: return")
    if inner not in (bytes, type(None)):
        prepare(name, "return", codec, inner)
    return inner, with_meta
