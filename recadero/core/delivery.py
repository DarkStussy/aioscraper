from logging import getLogger
from typing import Any, Awaitable, Callable, NamedTuple

from recadero._helpers.deps import CALLBACK_ARGUMENTS, reject_reserved_cb_kwargs
from recadero._helpers.func import get_func_kwargs, get_handler_kwargs
from recadero.limits import contains_limit_error
from recadero.types import Request, Response
from recadero.types.session import Attempt

from .calls import ScheduledCall
from .errors import ErrorCollector

logger = getLogger(__name__)


class Received(NamedTuple):
    "The response returned by middleware and the parsed value, which may itself be None."

    response: Response
    value: Any


class Delivery:
    """Bind and invoke application handlers after the scheduler decides where to run them."""

    def __init__(self, dependencies: dict[str, Any], error_collector: ErrorCollector):
        self._dependencies = dependencies
        self._error_collector = error_collector

    async def success(self, attempt: Attempt, received: Received):
        request, call = attempt.request, attempt.call
        if call is None:
            await self._callback(request, received.response)
            return

        kwargs = {**self._dependencies, **call.values, "request": request, "response": received.response}
        await call.on(received.value, **get_handler_kwargs(call.on, **kwargs))

    async def _callback(self, request: Request, response: Response):
        if request.callback is None:
            return

        # a middleware can have changed them since the request was sent, or answered without sending it
        reject_reserved_cb_kwargs(request.cb_kwargs)

        # built rather than unpacked at the call: duplicate keys across two ** is a TypeError,
        # and cb_kwargs is free-form
        kwargs = {**self._dependencies, **request.cb_kwargs, "request": request, "response": response}
        await request.callback(**get_func_kwargs(request.callback, **kwargs))

    def _get_errback(
        self,
        request: Request,
        exc: Exception,
        call: ScheduledCall | None,
    ) -> Callable[[], Awaitable[Any]] | None:
        "What handles the failure, with its arguments filled in when it is called, or ``None``."
        if call is not None:
            on_error = call.on_error
            if on_error is None:
                return None

            kwargs = {**self._dependencies, **call.values, "request": request}
            return lambda: on_error(exc, **get_handler_kwargs(on_error, **kwargs))

        errback = request.errback
        if errback is None:
            return None

        # dropped rather than rejected: raising here would hide the failure being handled
        cb_kwargs = {name: value for name, value in request.cb_kwargs.items() if name not in CALLBACK_ARGUMENTS}
        kwargs = {**self._dependencies, **cb_kwargs, "request": request, "exc": exc}
        return lambda: errback(**get_func_kwargs(errback, **kwargs))

    async def failure(self, request: Request, exc: Exception, call: ScheduledCall | None = None):
        errback = self._get_errback(request, exc, call)
        if errback is not None:
            try:
                await errback()
            except Exception as errback_exc:
                logger.exception(
                    "Errback failed for %s %s: original=%s, errback=%s",
                    request.method,
                    request.url,
                    type(exc).__name__,
                    type(errback_exc).__name__,
                    exc_info=not (contains_limit_error(exc) or contains_limit_error(errback_exc)),
                )
                raise ExceptionGroup("Errback failed", [exc, errback_exc]) from None
        else:
            if contains_limit_error(exc):
                logger.error("Request limit failed (%s)", type(exc).__name__)
            else:
                logger.error("%s: %s: %s", request.method, request.url, exc, exc_info=exc)
            self._error_collector.record("request", exc)
