import asyncio
import inspect
import sys
from dataclasses import replace
from types import TracebackType
from typing import Any, Callable, Coroutine, Never, ParamSpec, Self, TypeVar

from recadero.config import Config, load_config
from recadero.exceptions import ClientClosed, RecaderoError
from recadero.holders import MiddlewareHolder
from recadero.limits import DEFAULT_MAX_LIVE_KEYS, Rule
from recadero.types import Call, GroupBy, ShouldRetry

from .request_manager import RequestManager
from .session.factory import HttpClient, SessionMakerFactory, resolve_sessionmaker_factory

P = ParamSpec("P")
T = TypeVar("T")


async def _closed() -> Never:
    raise ClientClosed("Use fetch inside 'async with Client()'")


class Client:
    """Await typed endpoints on one shared HTTP session and scheduler.

    Enter the client once with ``async with``. All tasks on that event loop can share it.
    Leaving the block cancels unfinished calls and closes the session.

    Args:
        config (Config | None): Session and scheduler settings. Defaults to ``load_config()``.
        group_by (GroupBy | None): Set each request's key, interval and concurrency.
            Supplying this hook enables per-group limiting.
        should_retry (ShouldRetry | None): Decide whether to retry a failure of a retryable request.
        http_client (HttpClient | None): An existing HTTP client that stays open after exit.
        sessionmaker_factory (SessionMakerFactory | None): Build a custom session factory.

    Raises:
        ValueError: Both ``http_client`` and ``sessionmaker_factory`` were given.
    """

    def __init__(
        self,
        *,
        config: Config | None = None,
        rule: Rule | None = None,
        max_live_keys: int = DEFAULT_MAX_LIVE_KEYS,
        group_by: GroupBy | None = None,
        should_retry: ShouldRetry | None = None,
        http_client: HttpClient | None = None,
        sessionmaker_factory: SessionMakerFactory | None = None,
    ):
        self._sessionmaker_factory = resolve_sessionmaker_factory(http_client, sessionmaker_factory)

        config = config or load_config()
        if group_by is not None and not config.session.rate_limit.per_group:
            limits = replace(config.session.rate_limit, per_group=True)
            config = replace(config, session=replace(config.session, rate_limit=limits))

        self._config = config
        self._rule = rule
        self._max_live_keys = max_live_keys
        self._group_by = group_by
        self._should_retry = should_retry
        self._middleware = MiddlewareHolder()
        self._manager: RequestManager | None = None
        self._entered = False

    @property
    def middleware(self) -> MiddlewareHolder:
        "Register request middleware factories before entering the client."
        return self._middleware

    async def __aenter__(self) -> Self:
        if self._entered:
            raise RecaderoError("A Client can only be entered once")
        self._entered = True
        manager = RequestManager(
            self._config,
            sessionmaker=self._sessionmaker_factory(self._config.session),
            dependencies={"config": self._config},
            middleware_holder=self._middleware,
            rule=self._rule,
            max_live_keys=self._max_live_keys,
            group_by=self._group_by,
            should_retry=self._should_retry,
        )
        try:
            manager.start_listening()
        except BaseException:
            await manager.close()
            raise
        self._manager = manager
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        manager, self._manager = self._manager, None
        if manager is None:
            return

        # Stop synchronously. A cancellation during teardown must not strand the HTTP session.
        manager.stop()
        cleanup = manager.close()
        try:
            closing = asyncio.create_task(cleanup)
        except BaseException:
            # A rejecting task factory may already have closed the coroutine.
            cleanup.close()
            await manager.close()
            raise
        cancelled = None
        while not closing.done():
            try:
                await asyncio.shield(closing)
            except asyncio.CancelledError as error:
                cancelled = error
        closing.result()
        if cancelled is not None:
            raise cancelled

        if exc is None:
            for error in manager.error_collector.errors:
                if error.context == "close":
                    raise error.exception

    def fetch(self, endpoint: Callable[P, Call[T]], /, *args: P.args, **kwargs: P.kwargs) -> Coroutine[Any, Any, T]:
        """Return a coroutine that runs the endpoint and yields its parsed value or raises the final error.

        Create and await the coroutine inside the client context. Pass the endpoint and its arguments directly.
        Wrap the await in ``asyncio.timeout()`` to bound admission, retries and parsing together.
        Cancellation stops further attempts.

        Raises:
            ClientClosed: The client is outside its context or has stopped accepting calls.
            RecaderoError: A middleware or parser tries to await the same client inside an attempt.
        """
        manager = self._manager
        if manager is None:
            return _closed()
        return manager.fetch(endpoint, *args, **kwargs)

    if sys.version_info >= (3, 12):
        inspect.markcoroutinefunction(fetch)
