import os

from recadero.exceptions import ConfigValidationError

from . import env
from .converters import parse_exception, parse_ssl
from .models import (
    Config,
    ExecutionConfig,
    PipelineConfig,
    RequestRetryConfig,
    SchedulerConfig,
    SessionConfig,
)


def load_config() -> Config:
    """Build a :class:`Config` from the ``SESSION_*``, ``SCHEDULER_*``, ``EXECUTION_*`` and
    ``PIPELINE_*`` environment variables, falling back to the dataclass defaults.

    Removed environment settings fail explicitly to prevent silently losing a quota.

    Returns:
        Config: The resolved configuration, validated field by field.

    Raises:
        ValueError: A variable is set to something its field cannot be cast from.
        ConfigValidationError: A resolved value is out of range for its field.
    """
    if any(name.startswith("SESSION_RATE_LIMIT_") for name in os.environ):
        raise ConfigValidationError("SESSION_RATE_LIMIT_* was removed. Use Request.limit or rule instead.")
    default_config = Config()
    default_retry = default_config.session.retry

    raw_ssl_value = env.parse("SESSION_SSL", None)
    ssl_ctx = True if raw_ssl_value is None else parse_ssl(raw_ssl_value)

    if retry_exceptions_raw := env.parse_list("SESSION_RETRY_EXCEPTIONS", None):
        retry_exceptions = tuple(parse_exception(item) for item in retry_exceptions_raw)
    else:
        retry_exceptions = default_retry.exceptions

    return Config(
        session=SessionConfig(
            timeout=env.parse("SESSION_REQUEST_TIMEOUT", default_config.session.timeout),
            ssl=ssl_ctx,
            proxy=env.parse_proxy("SESSION_PROXY", None),
            trust_env=env.parse("SESSION_TRUST_ENV", default_config.session.trust_env),
            http_backend=env.parse("SESSION_HTTP_BACKEND", default_config.session.http_backend),
            max_response_body_size=env.parse_body_limit(
                "SESSION_MAX_RESPONSE_BODY_SIZE",
                default_config.session.max_response_body_size,
            ),
            max_error_body_size=env.parse(
                "SESSION_MAX_ERROR_BODY_SIZE",
                default_config.session.max_error_body_size,
                cast=int,
            ),
            buffer_body=env.parse("SESSION_BUFFER_BODY", default_config.session.buffer_body),
            retry=RequestRetryConfig(
                enabled=env.parse("SESSION_RETRY_ENABLED", default_retry.enabled),
                attempts=env.parse("SESSION_RETRY_ATTEMPTS", default_retry.attempts),
                backoff=env.parse("SESSION_RETRY_BACKOFF", default_retry.backoff),
                base_delay=env.parse("SESSION_RETRY_BASE_DELAY", default_retry.base_delay),
                max_delay=env.parse("SESSION_RETRY_MAX_DELAY", default_retry.max_delay),
                max_retry_after=env.parse("SESSION_RETRY_MAX_RETRY_AFTER", default_retry.max_retry_after),
                statuses=env.parse_tuple("SESSION_RETRY_STATUSES", default_retry.statuses, cast=int),
                exceptions=retry_exceptions,
                methods=env.parse_tuple("SESSION_RETRY_METHODS", default_retry.methods),
            ),
        ),
        scheduler=SchedulerConfig(
            concurrent_requests=env.parse(
                "SCHEDULER_CONCURRENT_REQUESTS",
                default_config.scheduler.concurrent_requests,
            ),
            concurrent_handlers=env.parse(
                "SCHEDULER_CONCURRENT_HANDLERS",
                default_config.scheduler.concurrent_handlers,
            ),
            pending_requests=env.parse(
                "SCHEDULER_PENDING_REQUESTS",
                default_config.scheduler.pending_requests,
            ),
            close_timeout=env.parse("SCHEDULER_CLOSE_TIMEOUT", default_config.scheduler.close_timeout),
            ready_queue_max_size=env.parse(
                "SCHEDULER_READY_QUEUE_MAX_SIZE",
                default_config.scheduler.ready_queue_max_size,
            ),
        ),
        execution=ExecutionConfig(
            timeout=env.parse("EXECUTION_TIMEOUT", default_config.execution.timeout),
            shutdown_timeout=env.parse("EXECUTION_SHUTDOWN_TIMEOUT", default_config.execution.shutdown_timeout),
            shutdown_check_interval=env.parse(
                "EXECUTION_SHUTDOWN_CHECK_INTERVAL",
                default_config.execution.shutdown_check_interval,
            ),
            on_error=env.parse("EXECUTION_ON_ERROR", default_config.execution.on_error),
            max_retained_errors=env.parse(
                "EXECUTION_MAX_RETAINED_ERRORS",
                default_config.execution.max_retained_errors,
            ),
            log_level=env.parse_log_level("EXECUTION_LOG_LEVEL", default_config.execution.log_level),
        ),
        pipeline=PipelineConfig(strict=env.parse("PIPELINE_STRICT", default_config.pipeline.strict)),
    )
