from typing import Any

from yarl import URL

from recadero.config import Config, ExecutionConfig, RequestRetryConfig, SchedulerConfig, SessionConfig
from recadero.core.errors import ErrorCollector
from recadero.core.request_manager import RequestManager
from recadero.core.session import SessionMaker
from recadero.core.stats import RunStats
from recadero.holders import MiddlewareHolder
from recadero.limits import Limit, Rule


def by_host(limit: Limit) -> Rule:
    return lambda r: limit.by(URL(r.url).host or "local")


def make_manager(
    *,
    sessionmaker: SessionMaker,
    scheduler_config: SchedulerConfig | None = None,
    retry_config: RequestRetryConfig | None = None,
    shutdown_check_interval: float = 0.01,
    middleware_holder: MiddlewareHolder | None = None,
    dependencies: dict[str, Any] | None = None,
    rule: Rule | None = None,
    stats: RunStats | None = None,
    error_collector: ErrorCollector | None = None,
) -> RequestManager:
    """Use a short shutdown poll and no retries unless the test asks for them."""
    config = Config(
        scheduler=scheduler_config or SchedulerConfig(),
        session=SessionConfig(
            retry=retry_config or RequestRetryConfig(enabled=False),
        ),
        execution=ExecutionConfig(shutdown_check_interval=shutdown_check_interval),
    )
    return RequestManager(
        config,
        sessionmaker=sessionmaker,
        dependencies={} if dependencies is None else dependencies,
        middleware_holder=MiddlewareHolder() if middleware_holder is None else middleware_holder,
        rule=rule,
        stats=stats,
        error_collector=error_collector,
    )
