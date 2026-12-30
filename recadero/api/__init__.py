"""Declare typed HTTP endpoints with optional per-method authentication."""

from recadero.types.session import NoCookies

from ._endpoints import Api, Bound, Endpoint, PublicApi, delete, get, patch, post, put
from ._models import ApiError, Auth, Body, DecodeError, Dumper, Form, Header, Loader, Mapper, Problem, Query, Reply
from ._service import ServiceBuilder

__all__ = [
    "Api",
    "ApiError",
    "Auth",
    "Body",
    "Bound",
    "DecodeError",
    "Dumper",
    "Endpoint",
    "Form",
    "Header",
    "Loader",
    "Mapper",
    "NoCookies",
    "Problem",
    "PublicApi",
    "Query",
    "Reply",
    "ServiceBuilder",
    "delete",
    "get",
    "patch",
    "post",
    "put",
]
