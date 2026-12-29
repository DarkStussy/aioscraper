import asyncio
import inspect
from functools import partial
from logging import getLogger
from typing import Any

from recadero._helpers.asyncio import execute_coroutines
from recadero._helpers.deps import RESERVED_DEPENDENCIES, reject_reserved
from recadero.config import Config
from recadero.holders import HandlerHolder, MiddlewareHolder
from recadero.limits import DEFAULT_MAX_LIVE_KEYS, Rule
from recadero.types import Entrypoint, GroupBy, ShouldRetry

from .errors import ErrorCollector
from .pipeline import PipelineDispatcher
from .request_manager import RequestManager
from .session import SessionMaker
from .stats import RunStats

logger = getLogger(__name__)


class Executor:
    "Runs the entrypoints and owns the request manager they send through."

    def __init__(
        self,
        config: Config,
        entrypoints: list[Entrypoint],
        dependencies: dict[str, Any],
        middleware_holder: MiddlewareHolder,
        pipeline_dispatcher: PipelineDispatcher,
        sessionmaker: SessionMaker,
        error_collector: ErrorCollector | None = None,
        stats: RunStats | None = None,
        rule: Rule | None = None,
        max_live_keys: int = DEFAULT_MAX_LIVE_KEYS,
        group_by: GroupBy | None = None,
        should_retry: ShouldRetry | None = None,
        handler_holder: HandlerHolder | None = None,
    ):
        self._error_collector = ErrorCollector() if error_collector is None else error_collector
        self._entrypoints = entrypoints
        self._entrypoint_tasks: list[asyncio.Future[None]] = []
        self._entrypoints_canceled = False
        # backstop for a direct build; Recadero checks before it wires anything
        reject_reserved(dependencies, RESERVED_DEPENDENCIES, "Dependency names")
        self._dependencies = {"config": config, "pipeline": pipeline_dispatcher.put_item, **dependencies}
        self._pipeline_dispatcher = pipeline_dispatcher
        self._request_manager = RequestManager(
            config,
            rule=rule,
            max_live_keys=max_live_keys,
            group_by=group_by,
            should_retry=should_retry,
            sessionmaker=sessionmaker,
            dependencies=self._dependencies,
            middleware_holder=middleware_holder,
            handler_holder=handler_holder,
            error_collector=self._error_collector,
            stats=stats,
        )
        # Entrypoints can wait for admission and results. Handlers already hold a slot.
        self._entrypoint_dependencies = {
            "schedule_request": self._request_manager.sender,
            "schedule": self._request_manager.call_sender,
            **self._dependencies,
        }

    async def run(self):
        """Run every entrypoint at once, then wait for the requests they scheduled, retries included.

        A failed entrypoint cancels its peers and their awaited calls. Accepted work from
        ``schedule`` and ``schedule_request`` drains. Cancelling the run drops that work too.
        """
        self._request_manager.start_listening()
        try:
            try:
                logger.debug("Running %d entrypoint(s) concurrently", len(self._entrypoints))
                await self._run_entrypoints()
                logger.debug("Waiting for pending requests")
                await self._request_manager.wait()
                logger.info("Executor finished: all entrypoints and requests completed")
            except Exception:
                # before the queue is drained: an entrypoint still producing would keep it from emptying
                self._request_manager.stop_accepting()
                self._cancel_entrypoints()
                if self._entrypoint_tasks:
                    # unlike gather, lets a cancellation through at once, to stop the queue below
                    await asyncio.wait(self._entrypoint_tasks)

                await self._request_manager.wait()
                raise
        except BaseException:
            # the entrypoints' cleanup can take a while, and nothing new may be sent meanwhile
            self._request_manager.stop()
            self._cancel_entrypoints()
            # Another cancellation landing here reaches the cleanup too, and is raised once it is
            # over. Finished ones are included: asyncio logs an exception nobody retrieved.
            await asyncio.gather(*self._entrypoint_tasks, return_exceptions=True)
            raise

    async def _run_entrypoints(self):
        "Run the entrypoints until all are done, or raise what the first of them, or the listener, failed with."
        for entrypoint in self._entrypoints:
            parameters = inspect.signature(entrypoint).parameters
            kwargs = {
                name: self._entrypoint_dependencies[name]
                for name in parameters
                if name in self._entrypoint_dependencies
            }
            # Preserve optional flags named fetch and explicitly registered dependencies.
            param = parameters.get("fetch")
            if (
                param is not None
                and param.default is inspect.Parameter.empty
                and param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
            ):
                kwargs.setdefault("fetch", self._request_manager.fetch)
            self._entrypoint_tasks.append(asyncio.ensure_future(entrypoint(**kwargs)))

        listener = self._request_manager.listener
        pending = set(self._entrypoint_tasks)
        while pending:
            done, _ = await asyncio.wait((*pending, listener), return_when=asyncio.FIRST_COMPLETED)
            for task in self._entrypoint_tasks:
                if task in done:
                    task.result()

            pending -= done
            if pending and listener in done:
                listener.result()
                raise RuntimeError("The queue listener stopped before the entrypoints finished")

    def _cancel_entrypoints(self):
        "Cancel the entrypoints still running, once: a second time would interrupt their cleanup."
        if self._entrypoints_canceled:
            return

        self._entrypoints_canceled = True
        for task in self._entrypoint_tasks:
            task.cancel()

    async def close(self):
        "Close the request manager and the pipelines. A failure to close is recorded, not raised."
        await execute_coroutines(
            self._request_manager.close(),
            self._pipeline_dispatcher.close(),
            on_error=partial(self._error_collector.record, "close"),
        )
        logger.debug("Executor closed successfully")
