from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from http.cookies import BaseCookie, Morsel, SimpleCookie
from math import isfinite
from typing import Mapping

from yarl import URL

from recadero.exceptions import HTTPException
from recadero.types import QueryParams, RequestCookies


def parse_url(url: str, params: QueryParams | None) -> URL:
    parsed_url = URL(url)
    if params:
        return parsed_url.extend_query(params)

    return parsed_url


def to_simple_cookie(cookies: Mapping[str, str]):
    cookie = SimpleCookie()
    for name, value in cookies.items():
        cookie[name] = value

    return cookie


def parse_cookies(v: RequestCookies) -> dict[str, str]:
    cookies: dict[str, str] = {}

    for key, value in v.items():
        if isinstance(value, str):
            cookies[key] = value
        elif isinstance(value, Morsel):
            cookies[value.key] = value.value
        elif isinstance(value, BaseCookie):
            for name, morsel in value.items():
                cookies[name] = morsel.value
        else:
            raise TypeError(f"Unsupported cookie type: {type(value)!r}")

    return cookies


def parse_retry_after(exc: Exception) -> float | None:
    "Seconds the server asked for, from a 429 or 503 that carried a Retry-After. Others give None."
    return retry_after_seconds(exc.status_code, exc.headers) if isinstance(exc, HTTPException) else None


def retry_after_seconds(status: int, headers: Mapping[str, str]) -> float | None:
    if status not in (
        HTTPStatus.TOO_MANY_REQUESTS,
        HTTPStatus.SERVICE_UNAVAILABLE,
    ):
        return None

    retry_after = headers.get("Retry-After") or headers.get("retry-after")
    if not retry_after:
        return None

    try:
        seconds = float(retry_after)
    except ValueError:
        pass
    else:
        # hostile input: non-finite values park the request, negative ones drop pacing
        return seconds if isfinite(seconds) and seconds >= 0 else None

    try:
        retry_date = parsedate_to_datetime(retry_after)
        now = datetime.now(UTC)
        delay = (retry_date - now).total_seconds()
        return max(0.0, delay)
    except (ValueError, TypeError, OverflowError):
        return None
