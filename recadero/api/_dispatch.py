"""Attach credentials only at dispatch and sanitize transport results."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from email.utils import format_datetime, parsedate_to_datetime
from http import HTTPStatus
from typing import (
    Any,
    get_args,
)

from multidict import CIMultiDict, CIMultiDictProxy

from recadero import Request, Response
from recadero.exceptions import (
    ClientException,
    HTTPException,
    RecaderoError,
    ResponseTooLarge,
    TransportError,
    UnsupportedRequestOption,
)
from recadero.types import RequestHandler

from ._models import ApiError, DecodeError, Problem, Reply, Settings
from ._parameters import _FORBID


class SafeRequest(Request):
    def __repr__(self) -> str:
        return f"<Request {self.method}>"


@dataclass(frozen=True, repr=False)
class _Attempt:
    name: str
    spec: Settings[Any]
    auth: Mapping[str, str]
    public_url: str
    target: str
    verb: str
    version: int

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
            raise ValueError(f"{self.name}: headers")
        headers.update(self.auth)
        outgoing = replace(request, url=self.target, headers=headers, stateless=True)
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
            problem = Problem()
            if self.spec.error:
                try:
                    problem = self.spec.error(raw.status_code, json.loads(raw.message))
                except Exception:
                    problem = Problem()
            error: Exception = failure(
                self.name, request.method, raw.status_code, problem, raw.headers.get("Retry-After")
            )
        except UnsupportedRequestOption:
            raise
        except ClientException as exc:
            error = clean_failure(self.name, request.method, exc)
        except RecaderoError:
            # Limit errors and scheduler refusals must reach the retry policy unchanged.
            raise
        except Exception:
            error = ClientException(f"{self.name}: transport failed")
        else:
            return safe
        raise error


def failure(name: str, verb: str, status: int, problem: Problem, delay: str | None = None) -> ApiError:
    headers = CIMultiDict[str]()
    if delay:
        try:
            seconds = float(delay)
        except ValueError:
            with suppress(TypeError, ValueError, OverflowError):
                headers["Retry-After"] = format_datetime(parsedate_to_datetime(delay))
        else:
            if math.isfinite(seconds) and seconds >= 0:
                headers["Retry-After"] = str(seconds)
    if "Retry-After" not in headers and type(problem.retry_after) is int and problem.retry_after > 0:
        headers["Retry-After"] = str(problem.retry_after)
    err = ApiError(name, verb, status, headers, "API error")
    err.problem = Problem(
        problem.code if type(problem.code) is int else None,
        problem.retry_after if type(problem.retry_after) is int else None,
    )
    return err


def oauth_retry(request: Request, exc: Exception, retries: int) -> bool | None:
    """Opt in to one external exchange only after the scheduler authorizes replay."""
    ctx = request.middleware
    if (
        isinstance(ctx, _Attempt)
        and ctx.spec.renew
        and ctx.verb == "GET"
        and isinstance(exc, ApiError)
        and exc.status_code == HTTPStatus.UNAUTHORIZED
    ):
        exc.renew_allowed = True
        return False
    return None


def clean_failure(name: str, verb: str, exc: ClientException) -> ClientException:
    if isinstance(exc, TransportError):
        return type(exc)(name, verb, "transport failed")
    if isinstance(exc, ResponseTooLarge):
        return ResponseTooLarge(name, verb, exc.limit)
    return ClientException(f"{name}: client failure")


async def parse_response(
    response: Response, name: str, verb: str, spec: Settings[Any], inner: Any, *, with_meta: bool
) -> Any:
    status = response.status
    if not HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES and not (
        status == HTTPStatus.NOT_MODIFIED and with_meta and type(None) in get_args(inner)
    ):
        raise failure(name, verb, status, Problem())
    try:
        payload = await response.read()
    except ClientException as exc:
        error: Exception = clean_failure(name, verb, exc)
    else:
        try:
            if status == HTTPStatus.NOT_MODIFIED or inner is type(None):
                value = None
            elif inner is bytes:
                value = payload
            else:
                data = await response.json()
                value = spec.codec.load(spec.unwrap(data) if spec.unwrap else data, inner)
        except Problem as e:
            error = failure(name, verb, status, e)
        except Exception:
            error = DecodeError(f"{name}: response")
        else:
            if with_meta:
                return Reply(value, status, CIMultiDictProxy(CIMultiDict(response.headers.items())))
            return value
    raise error
