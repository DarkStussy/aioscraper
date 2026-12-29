import logging
import random
import ssl as ssl_module
from dataclasses import dataclass
from enum import StrEnum, auto
from http import HTTPMethod
from typing import Callable

from recadero.exceptions import ConfigValidationError, ConnectionFailed, TransportTimeout
from recadero.types.session import DEFAULT_MAX_ERROR_BODY_SIZE, DEFAULT_MAX_RESPONSE_BODY_SIZE

from .field_validators import CustomValidator, ProxyValidator, RangeValidator
from .model_validator import field, validate


@dataclass(slots=True, frozen=True, kw_only=True)
@validate
class AdaptiveRateLimitConfig:
    """Adjusts each rate limit group's interval from how its requests end.

    The interval is multiplied on server pushback, once per burst of failures, and stepped back down
    after a run of successes, per group. Setting this leaves ``default_interval`` as the starting point.

    Args:
        min_interval (float): Floor for the interval, in seconds.
        max_interval (float): Ceiling for the interval, in seconds.
        increase_factor (float): The interval is multiplied by this on a failure.
        decrease_step (float): Seconds taken off after a run of successes.
        success_threshold (int): How many successes in a row it takes to step down.
        ewma_alpha (float): Weight of the newest latency sample, 0 to 1; higher follows the recent
            requests more closely.
        respect_retry_after (bool): Let a ``Retry-After`` on a 429 or 503 pause the group for as long
            as it says, up to ``RequestRetryConfig.max_retry_after``.
        inherit_retry_triggers (bool): Also treat what :class:`RequestRetryConfig` retries as
            pushback.
        custom_trigger_statuses (tuple[int, ...]): Statuses that count as pushback on top of the
            built-in ones.
        custom_trigger_exceptions (tuple[type[BaseException], ...]): Exceptions that count as
            pushback on top of the built-in ones.
    """

    min_interval: float = field(default=0.001, validator=RangeValidator(min_value=0.001))
    max_interval: float = field(default=5.0, validator=RangeValidator(min_value=0.001))
    increase_factor: float = field(default=2.0, validator=RangeValidator(min_value=1.0))
    decrease_step: float = field(default=0.01, validator=RangeValidator(min_value=0.001))
    success_threshold: int = field(default=5, validator=RangeValidator(min_value=1))
    ewma_alpha: float = field(default=0.3, validator=RangeValidator(min_value=0.0, max_value=1.0))
    respect_retry_after: bool = True
    inherit_retry_triggers: bool = True
    custom_trigger_statuses: tuple[int, ...] = ()
    custom_trigger_exceptions: tuple[type[BaseException], ...] = ()

    def __post_init__(self):
        if self.min_interval > self.max_interval:
            raise ConfigValidationError(
                f"AdaptiveRateLimitConfig.min_interval: {self.min_interval} exceeds max_interval {self.max_interval}",
            )


@dataclass(slots=True, frozen=True, kw_only=True)
@validate
class RateLimitConfig:
    """How requests are spaced out, per group of related targets.

    Args:
        per_group (bool): Pace each group separately rather than the run as a whole. Off by default,
            and ``default_interval`` applies in both cases.
        default_interval (float): Seconds between requests under the built-in hostname grouping,
            ``0`` for no pause.
            A ``Recadero(group_by=...)`` of your own returns the interval itself, so this is not
            consulted; with ``per_group`` off it is the flat delay between all requests.
        cleanup_timeout (float): Idle time after which a group is dropped.
        group_concurrency (int): Ceiling on one group's requests in flight, ``0`` for no ceiling.
            Not a reservation: groups still compete for ``SchedulerConfig.concurrent_requests``.
            Requires ``per_group``; a ``Recadero(group_by=...)`` of your own can override it
            per group.
        respect_retry_after (bool): Pause fixed-rate groups on a 429 or 503 with Retry-After.
            Off by default. Adaptive groups use their own setting.
        adaptive (AdaptiveRateLimitConfig | None): Adjust the intervals from how the requests
            actually go; ``None`` keeps them fixed. Requires ``per_group``, since it paces a group
            at a time.
    """

    per_group: bool = False
    default_interval: float = field(default=0.0, validator=RangeValidator(min_value=0.0))
    cleanup_timeout: float = field(default=60.0, validator=RangeValidator(min_value=0.1))
    group_concurrency: int = field(default=0, validator=RangeValidator(min_value=0))
    respect_retry_after: bool = False
    adaptive: AdaptiveRateLimitConfig | None = None

    def __post_init__(self):
        if self.respect_retry_after and not self.per_group:
            raise ConfigValidationError("RateLimitConfig.respect_retry_after: needs per_group")

        if self.adaptive is not None and not self.per_group:
            raise ConfigValidationError(
                "RateLimitConfig.adaptive: needs per_group, since it paces a group at a time",
            )

        if self.group_concurrency and not self.per_group:
            raise ConfigValidationError(
                "RateLimitConfig.group_concurrency: needs per_group, since it limits one group at a time",
            )


class BackoffStrategy(StrEnum):
    """How the delay before a retry grows with the attempt number.

    Attributes:
        CONSTANT: Always ``base_delay``.
        LINEAR: ``base_delay * attempt``, uncapped.
        EXPONENTIAL: ``base_delay * 2 ** attempt``, capped at ``max_delay``.
        EXPONENTIAL_JITTER: The same, with the second half of each delay randomized, so retries of
            a batch that failed together do not come back together.
    """

    CONSTANT = auto()
    LINEAR = auto()
    EXPONENTIAL = auto()
    EXPONENTIAL_JITTER = auto()


@dataclass(slots=True, frozen=True, kw_only=True)
@validate
class RequestRetryConfig:
    """Retry behavior applied by the dispatcher.

    Args:
        enabled (bool): Toggle retries on or off. On by default, which costs a failing endpoint
            ``attempts`` extra requests per URL.
        attempts (int): How many extra sends a request gets, on top of the first one.
        backoff (BackoffStrategy): How the delay grows from one attempt to the next.
        base_delay (float): Delay the backoff is computed from, in seconds.
        max_delay (float): Cap on a computed delay, in seconds. ``LINEAR`` ignores it.
        max_retry_after (float): Cap in seconds on a delay the server asked for through
            ``Retry-After``; a longer one is clamped to it. Bounds how long a run can be parked.
            Caps the pause of :class:`AdaptiveRateLimitConfig` too, with retries on or off.
        statuses (tuple[int, ...]): HTTP status codes that should trigger a retry.
        exceptions (tuple[type[BaseException], ...]): Exception types that should trigger a retry.
            Defaults to the transient transport failures, which every backend raises alike;
            :class:`~recadero.exceptions.TLSError` is left out.
        methods (tuple[str, ...]): HTTP methods eligible for a retry, case-insensitive.
            ``Request.retryable`` overrides it per request.
    """

    enabled: bool = True
    attempts: int = field(default=3, validator=RangeValidator(min_value=1))
    backoff: BackoffStrategy = BackoffStrategy.EXPONENTIAL_JITTER
    base_delay: float = field(default=0.5, validator=RangeValidator(min_value=0.001))
    max_delay: float = field(default=30.0, validator=RangeValidator(min_value=0.001))
    max_retry_after: float = field(default=600.0, validator=RangeValidator(min_value=0.001))
    statuses: tuple[int, ...] = (500, 502, 503, 504, 522, 524, 408, 429)
    exceptions: tuple[type[BaseException], ...] = (TransportTimeout, ConnectionFailed)
    methods: tuple[str, ...] = field(
        default=(HTTPMethod.GET, HTTPMethod.HEAD, HTTPMethod.OPTIONS, HTTPMethod.TRACE),
        validator=CustomValidator(lambda methods: tuple(method.upper() for method in methods)),
    )

    @property
    def delay_factory(self) -> Callable[[int], float]:
        if self.backoff == BackoffStrategy.LINEAR:
            return lambda attempt: self.base_delay * attempt
        elif self.backoff == BackoffStrategy.EXPONENTIAL:
            return lambda attempt: min(self.max_delay, self.base_delay * (2**attempt))
        elif self.backoff == BackoffStrategy.EXPONENTIAL_JITTER:

            def _factory(attempt: int) -> float:
                delay = self.base_delay * (2**attempt)
                return min(self.max_delay, (delay / 2) + random.uniform(0, delay / 2))  # noqa: S311

            return _factory

        return lambda _: self.base_delay


class HttpBackend(StrEnum):
    AIOHTTP = "aiohttp"
    HTTPX = "httpx"
    HTTPX2 = "httpx2"


@dataclass(slots=True, frozen=True, kw_only=True)
@validate
class SessionConfig:
    """HTTP session settings shared by every request.

    Args:
        timeout (float): Budget in seconds for the whole response - send, headers and body - unless
            the request carries its own; enforced by the framework on every backend
        ssl (ssl.SSLContext | bool): SSL handling; bool toggles verification, SSLContext can carry custom CAs
        proxy (str | dict[str, str | None] | None): Default proxy passed to the HTTP client. The run
            fails on a mapping with ``aiohttp``, which takes one URL
        trust_env (bool): Let the HTTP client read proxy environment variables, plus what its own
            ``trust_env`` covers: ``.netrc`` on ``aiohttp``, ``SSL_CERT_FILE``/``SSL_CERT_DIR`` on ``httpx``
        http_backend (HttpBackend | None): Force ``aiohttp``/``httpx``/``httpx2``; ``None`` lets the factory auto-detect
        max_response_body_size (int | None): Cap on a response body in bytes, 32 MiB by default;
            ``None`` disables it
        max_error_body_size (int): Bytes of a failed response read into the ``HTTPException`` message
        buffer_body (bool): Whether to read a response body before the callback runs, on by default:
            a failure reading it is then retried. ``Request.buffer_body`` overrides it per request,
            which a callback streaming a large body needs
        retry (RequestRetryConfig): Controls built-in retry behavior
        rate_limit (RateLimitConfig): Controls built-in rate limiting behavior
    """

    timeout: float = field(default=60.0, validator=RangeValidator(min_value=0.001))
    ssl: ssl_module.SSLContext | bool = True
    proxy: str | dict[str, str | None] | None = field(default=None, validator=ProxyValidator({"http", "https"}))
    trust_env: bool = False
    http_backend: HttpBackend | None = None
    max_response_body_size: int | None = field(
        default=DEFAULT_MAX_RESPONSE_BODY_SIZE,
        validator=RangeValidator(min_value=1),
    )
    max_error_body_size: int = field(
        default=DEFAULT_MAX_ERROR_BODY_SIZE,
        validator=RangeValidator(min_value=0),
    )
    buffer_body: bool = True
    retry: RequestRetryConfig = RequestRetryConfig()
    rate_limit: RateLimitConfig = RateLimitConfig()


@dataclass(slots=True, frozen=True, kw_only=True)
@validate
class SchedulerConfig:
    """Limits on active and queued requests.

    Args:
        concurrent_requests (int): Requests allowed in flight at once, across every rate limit
            group.
        concurrent_handlers (int): Run buffered callbacks and endpoint handlers outside request
            slots, up to this many at a time. Zero keeps handlers inside their request slots.
        pending_requests (int): How many attempts may sit inside the scheduler waiting for a free
            slot.
        close_timeout (float | None): Grace period a job gets when the scheduler is closed.
        ready_queue_max_size (int): Throttles the entrypoint at this many accepted but
            unscheduled requests (0 for unlimited); sends from inside a job are not blocked.
    """

    concurrent_requests: int = field(default=64, validator=RangeValidator(min_value=1))
    concurrent_handlers: int = field(default=0, validator=RangeValidator(min_value=0))
    pending_requests: int = field(default=1, validator=RangeValidator(min_value=1))
    close_timeout: float | None = field(default=0.1, validator=RangeValidator(min_value=0.01))
    ready_queue_max_size: int = field(default=0, validator=RangeValidator(min_value=0))


DEFAULT_MAX_RETAINED_ERRORS = 100


class ErrorPolicy(StrEnum):
    """What an unhandled error means for the exit code. Read by the CLI, and by nothing else.

    Attributes:
        LOG: Log it and exit ``0``.
        FAIL: Log it and exit ``1``.
    """

    LOG = auto()
    FAIL = auto()


@dataclass(slots=True, frozen=True, kw_only=True)
@validate
class ExecutionConfig:
    """How long the run may take and how it is stopped.

    Args:
        timeout (float | None): Budget for the whole run, in seconds; ``None`` gives it no
            deadline. Once it expires the run is cut short and ``RunResult.timed_out`` is set.
        shutdown_timeout (float): How long in-flight work gets to finish after SIGINT/SIGTERM or a
            ``shutdown()`` call, before it is canceled. An expired ``timeout`` cancels it at once.
        shutdown_check_interval (float): How long the queue listener may block before rechecking
            whether the run is over. Bounds how late a shutdown is noticed.
        on_error (ErrorPolicy): Whether unhandled errors make the CLI exit non-zero.
        log_level (int): Level the timeout message is logged at.
        max_retained_errors (int): How many exceptions ``RunResult.errors`` keeps; the counts stay
            exact either way. ``0`` keeps none, which frees the tracebacks a failing run holds.
    """

    timeout: float | None = field(default=None, validator=RangeValidator(min_value=0.01))
    shutdown_timeout: float = field(default=0.1, validator=RangeValidator(min_value=0.001))
    shutdown_check_interval: float = field(default=0.1, validator=RangeValidator(min_value=0.01))
    on_error: ErrorPolicy = ErrorPolicy.FAIL
    log_level: int = logging.ERROR
    max_retained_errors: int = field(
        default=DEFAULT_MAX_RETAINED_ERRORS,
        validator=RangeValidator(min_value=0),
    )


@dataclass(slots=True, frozen=True, kw_only=True)
@validate
class PipelineConfig:
    """
    Args:
        strict (bool): Raise :class:`PipelineException` for an item type nothing is registered
            for. Turning it off logs a warning and returns the item untouched.
    """

    strict: bool = True


@dataclass(slots=True, frozen=True, kw_only=True)
@validate
class Config:
    "Everything a run is configured with. Build one directly, or from the environment with :func:`load_config`."

    session: SessionConfig = SessionConfig()
    scheduler: SchedulerConfig = SchedulerConfig()
    execution: ExecutionConfig = ExecutionConfig()
    pipeline: PipelineConfig = PipelineConfig()
