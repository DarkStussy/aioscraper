"""Declare typed HTTP endpoints for one account per API instance."""

from recadero.types.session import NoCookies

from ._dispatch import oauth_retry
from ._endpoints import Api, Bound, Endpoint, PublicApi, delete, get, post
from ._models import ApiError, Body, Codec, DecodeError, Form, Header, Problem, Query, Reply, Settings

__all__ = [
    "Api",
    "ApiError",
    "Body",
    "Bound",
    "Codec",
    "DecodeError",
    "Endpoint",
    "Form",
    "Header",
    "NoCookies",
    "Problem",
    "PublicApi",
    "Query",
    "Reply",
    "Settings",
    "delete",
    "get",
    "oauth_retry",
    "post",
]
