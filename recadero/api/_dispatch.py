"""Attach credentials only at dispatch and sanitize transport results."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from email.utils import format_datetime, parsedate_to_datetime
from http import HTTPStatus
from typing import Any, get_args

from multidict import CIMultiDict, CIMultiDictProxy

from recadero import LimitError, Request, Response
from recadero.exceptions import (
    ClientException,
    HTTPException,
    RecaderoError,
    ResponseTooLarge,
    TooManyRedirects,
    TransportError,
    UnsupportedRequestOption,
)
from recadero.types import RequestHandler

from ._errors import Secrets, error_body, error_field, remember_failure
from ._models import ApiError, DecodeError, Problem, Reply
from ._parameters import _FORBID
from ._service import Service


class SafeRequest(Request):
    def __repr__(self) -> str:
        return f"<Request {self.method}>"


@dataclass(frozen=True, repr=False)
class _Attempt:
    name: str
    spec: Service
    auth: Mapping[str, str]
    public_url: str
    target: str
    verb: str
    secrets: Secrets

    async def __call__(self, call_next: RequestHandler, request: Request) -> Response | None:
        if (
            request.middleware is not self
            or request.url != self.public_url
            or request.method != self.verb
            or request.allow_redirects
            or request.auth
            or request.cookies
        ):
            raise ValueError(f"{self.name}: changed request")
        headers = CIMultiDict(request.headers or {})
        if any(h.lower() in _FORBID for h in headers) or any(h in headers for h in self.auth):
            raise ValueError(f"{self.name}: headers: middleware added a reserved or conflicting header")
        headers.update(self.auth)
        outgoing = replace(
            request, url=self.target, headers=headers, stateless=True, same_origin_redirects=self.verb == "GET"
        )
        try:
            response = await call_next(outgoing)
            if response is None or response.url == self.public_url:
                return response
            # Keep the original stream's size checks. Cache it before exposing a callback.
            safe = Response(
                self.public_url,
                response.method,
                response.status,
                response.headers,
                response.cookies,
                response.iter_bytes,
            )
            await safe.read()
        except HTTPException as raw:
            error: Exception
            cause: Exception
            try:
                error, cause = self.http_error(raw)
            except Exception:
                # The original exception contains the transport URL. Never let a
                # malformed body or a failing sanitizer expose it via __context__.
                error = failure(self.name, self.verb, raw.status_code, Problem(), Secrets(), "[redacted]")
                cause = HTTPException(self.public_url, self.verb, raw.status_code, {}, "[redacted]")
        except RecaderoError as exc:
            error, cause = clean_failure(self.name, request.method, exc, self.secrets)
            if error is exc:
                raise
        except Exception as exc:
            error = ClientException(f"{self.name}: transport failed")
            cause = self.secrets.cause(exc)
        else:
            return safe
        raise error from cause

    def http_error(self, raw: HTTPException) -> tuple[ApiError, HTTPException]:
        problem = Problem()
        data, is_json = error_body(raw.message)
        if is_json and self.spec.error is not None:
            # Give the hook its own copy. A mutating hook must not erase the
            # credentials needed to sanitize the original body and error code.
            with suppress(Exception):
                candidate = self.spec.error(raw.status_code, error_body(raw.message)[0])
                if isinstance(candidate, Problem):
                    problem = candidate
        secrets = self.secrets.with_payload(data)
        error = failure(self.name, self.verb, raw.status_code, problem, secrets, data, raw.headers)
        message = json.dumps(error.body) if is_json else error.body
        cause = HTTPException(secrets.text(raw.url), raw.method, raw.status_code, secrets.headers(raw.headers), message)
        return error, cause


def failure(
    name: str,
    verb: str,
    status: int,
    problem: Problem,
    secrets: Secrets,
    data: Any = None,
    raw_headers: Mapping[str, str] | None = None,
) -> ApiError:
    body = secrets.clean(data)
    headers = secrets.headers(raw_headers or {})
    delay = headers.popall("Retry-After", [None])[0]
    if delay:
        try:
            seconds = float(delay)
        except ValueError:
            with suppress(TypeError, ValueError, OverflowError):
                headers["Retry-After"] = format_datetime(parsedate_to_datetime(delay))
        else:
            if math.isfinite(seconds) and seconds >= 0:
                headers["Retry-After"] = str(seconds)
    retry_after = secrets.clean(problem.retry_after)
    if type(retry_after) is not int:
        retry_after = None
    if "Retry-After" not in headers and retry_after is not None and retry_after > 0:
        headers["Retry-After"] = str(retry_after)
    code = problem.code
    if code is None and isinstance(body, dict):
        code = body.get("code", body.get("error_code"))
        if code is None and isinstance(body.get("error"), dict):
            code = body["error"].get("code")
    if type(code) not in (int, str, float):
        code = None
    code = secrets.clean(code)
    message = body.get("message") if isinstance(body, dict) else body
    err = ApiError(name, verb, status, headers, message if isinstance(message, str) and message else "API error")
    err.code = code
    err.body = body
    err.problem = Problem(code, retry_after)
    remember_failure(err)
    return err


def clean_failure(name: str, verb: str, exc: RecaderoError, secrets: Secrets) -> tuple[RecaderoError, Exception]:
    cause = secrets.cause(exc)
    if isinstance(exc, (TransportError, TooManyRedirects)):
        error = type(exc)(name, verb, "transport failed")
        remember_failure(error)
        return error, cause
    if isinstance(exc, ResponseTooLarge):
        return ResponseTooLarge(name, verb, exc.limit), cause
    if isinstance(exc, UnsupportedRequestOption):
        return UnsupportedRequestOption(
            secrets.text(exc.backend), secrets.text(exc.option), secrets.text(exc.hint)
        ), cause
    if isinstance(exc, ClientException):
        return ClientException(f"{name}: client failure"), cause
    # Keep control exceptions and limit metadata when the original chain is safe.
    if cause is exc:
        return exc, cause
    if isinstance(exc, LimitError):
        return LimitError(f"{name}: limit failed"), cause
    return RecaderoError(f"{name}: transport failed"), cause


async def parse_response(
    response: Response, name: str, verb: str, spec: Service, inner: Any, secrets: Secrets, *, with_meta: bool
) -> Any:
    status = response.status
    if not HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES and not (
        status == HTTPStatus.NOT_MODIFIED and with_meta and type(None) in get_args(inner)
    ):
        raise failure(name, verb, status, Problem(), secrets, raw_headers=response.headers)
    try:
        payload = await response.read()
    except RecaderoError as exc:
        error: Exception
        error, cause = clean_failure(name, verb, exc, secrets)
        if error is exc:
            raise
    else:
        data: Any = None
        try:
            if status == HTTPStatus.NOT_MODIFIED or inner is type(None):
                value = None
            elif inner is bytes:
                value = payload
            else:
                data = await response.json()
                value = spec.loader.load(spec.unwrap(data) if spec.unwrap is not None else data, inner)
        except Problem as e:
            # Hooks may have mutated the decoded object. The response is
            # already buffered, so recover the original only after failure.
            data = await response.json()
            secrets = secrets.with_payload(data)
            error = failure(name, verb, status, e, secrets, data, response.headers)
            cause = error.problem
        except Exception as exc:
            if data is not None:
                data = await response.json()
            secrets = secrets.with_payload(data)
            error = DecodeError(name, secrets.text(error_field(exc)))
            cause = secrets.cause(exc)
        else:
            if with_meta:
                return Reply(value, status, CIMultiDictProxy(CIMultiDict(response.headers.items())))
            return value
    raise error from cause
