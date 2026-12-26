import asyncio
from functools import partial
from logging import getLogger
from typing import Any

from aioscraper._helpers.asyncio import execute_coroutines
from aioscraper._helpers.deps import RESERVED_DEPENDENCIES, reject_reserved
from aioscraper._helpers.func import get_func_kwargs
from aioscraper.config import Config
from aioscraper.holders import MiddlewareHolder
from aioscraper.types import GroupBy, Scraper, ShouldRetry

from .errors import ErrorCollector
from .pipeline import PipelineDispatcher
from .request_manager import RequestManager
from .session import SessionMaker
from .stats import RunStats

logger = getLogger(__name__)


class ScraperExecutor:
    "Runs the scraper callables and owns the request manager they send through."

    def __init__(
        self,
        config: Config,
        scrapers: list[Scraper],
        dependencies: dict[str, Any],
        middleware_holder: MiddlewareHolder,
        pipeline_dispatcher: PipelineDispatcher,
        sessionmaker: SessionMaker,
        error_collector: ErrorCollector | None = None,
        stats: RunStats | None = None,
        group_by: GroupBy | None = None,
        should_retry: ShouldRetry | None = None,
    ):
        self._error_collector = ErrorCollector() if error_collector is None else error_collector
        self._config = config
        self._scrapers = scrapers
        self._scraper_tasks: list[asyncio.Future[None]] = []
        self._scrapers_canceled = False
        # backstop for a direct build; AIOScraper checks before it wires anything
        reject_reserved(dependencies, RESERVED_DEPENDENCIES, "Dependency names")
        self._dependencies = {"config": config, "pipeline": pipeline_dispatcher.put_item, **dependencies}
        self._pipeline_dispatcher = pipeline_dispatcher
        self._request_manager = RequestManager(
            scheduler_config=self._config.scheduler,
            rate_limit_config=self._config.session.rate_limit,
            retry_config=self._config.session.retry,
            shutdown_check_interval=self._config.execution.shutdown_check_interval,
            max_error_body_size=self._config.session.max_error_body_size,
            buffer_body=self._config.session.buffer_body,
            group_by=group_by,
            should_retry=should_retry,
            sessionmaker=sessionmaker,
            dependencies=self._dependencies,
            middleware_holder=middleware_holder,
            error_collector=self._error_collector,
            stats=stats,
        )
        # the entrypoint sender waits for a free admission slot; the callbacks' does not
        self._scraper_dependencies = {
            "schedule_request": self._request_manager.sender,
            **self._dependencies,
        }

    async def run(self):
        """Run every scraper at once, then wait for the requests they scheduled, retries included.

        A failed scraper cancels the others, and what is already queued is still sent. A canceled run
        drops it. No scraper outlives the call either way.
        """
        self._request_manager.start_listening()
        try:
            try:
                logger.debug("Running %d scraper(s) concurrently", len(self._scrapers))
                await self._run_scrapers()
                logger.debug("Waiting for pending requests")
                await self._request_manager.wait()
                logger.info("Executor finished: all scrapers and requests completed")
            except Exception:
                # before the queue is drained: a scraper still producing would keep it from emptying
                self._request_manager.stop_accepting()
                self._cancel_scrapers()
                if self._scraper_tasks:
                    # unlike gather, lets a cancellation through at once, to stop the queue below
                    await asyncio.wait(self._scraper_tasks)

                await self._request_manager.wait()
                raise
        except BaseException:
            # the scrapers' cleanup can take a while, and nothing new may be sent meanwhile
            self._request_manager.stop()
            self._cancel_scrapers()
            # Another cancellation landing here reaches the cleanup too, and is raised once it is
            # over. Finished ones are included: asyncio logs an exception nobody retrieved.
            await asyncio.gather(*self._scraper_tasks, return_exceptions=True)
            raise

    async def _run_scrapers(self):
        "Run the scrapers until all are done, or raise what the first of them, or the listener, failed with."
        for scraper in self._scrapers:
            kwargs = get_func_kwargs(scraper, **self._scraper_dependencies)
            self._scraper_tasks.append(asyncio.ensure_future(scraper(**kwargs)))

        listener = self._request_manager.listener
        pending = set(self._scraper_tasks)
        while pending:
            done, _ = await asyncio.wait((*pending, listener), return_when=asyncio.FIRST_COMPLETED)
            for task in self._scraper_tasks:
                if task in done:
                    task.result()

            pending -= done
            if pending and listener in done:
                listener.result()
                raise RuntimeError("The queue listener stopped before the scrapers finished")

    def _cancel_scrapers(self):
        "Cancel the scrapers still running, once: a second time would interrupt their cleanup."
        if self._scrapers_canceled:
            return

        self._scrapers_canceled = True
        for task in self._scraper_tasks:
            task.cancel()

    async def close(self):
        "Close the request manager and the pipelines. A failure to close is recorded, not raised."
        await execute_coroutines(
            self._request_manager.close(),
            self._pipeline_dispatcher.close(),
            on_error=partial(self._error_collector.record, "close"),
        )
        logger.debug("Executor closed successfully")
