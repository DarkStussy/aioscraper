import asyncio
from time import monotonic
from unittest.mock import AsyncMock

import pytest

from recadero._helpers.http import parse_retry_after
from recadero.config import AdaptiveRateLimitConfig, Config, RateLimitConfig, RequestRetryConfig, SessionConfig
from recadero.core.rate_limiter import (
    AdaptiveMetrics,
    AdaptiveStrategy,
    RateLimitManager,
    RequestGroup,
    RequestOutcome,
)
from recadero.exceptions import HTTPException
from recadero.types import Response, ScheduleRequest
from recadero.types.session import Attempt, Request
from tests.helpers import wait_for
from tests.mocks import MockRecadero, MockResponse


class TestAdaptiveMetrics:
    """Tests for AdaptiveMetrics EWMA tracking."""

    def test_ewma_calculation_first_request(self):
        """Test that first request initializes EWMA directly."""
        metrics = AdaptiveMetrics(ewma_alpha=0.3)
        metrics.record_success(latency=1.0)

        assert metrics.ewma_latency == 1.0
        assert metrics.total_requests == 1
        assert metrics.success_count == 1
        assert metrics.failure_count == 0

    def test_ewma_calculation_smoothing(self):
        """Test that EWMA smoothing works correctly."""
        metrics = AdaptiveMetrics(ewma_alpha=0.3)

        # First request
        metrics.record_success(latency=1.0)
        assert metrics.ewma_latency == 1.0

        # Second request: EWMA = 0.3 * 2.0 + 0.7 * 1.0 = 1.3
        metrics.record_success(latency=2.0)
        assert abs(metrics.ewma_latency - 1.3) < 0.001

        # Third request: EWMA = 0.3 * 0.5 + 0.7 * 1.3 = 1.06
        metrics.record_success(latency=0.5)
        assert abs(metrics.ewma_latency - 1.06) < 0.001

    def test_success_count_tracking(self):
        """Test that consecutive success count is tracked correctly."""
        metrics = AdaptiveMetrics()

        metrics.record_success(1.0)
        assert metrics.success_count == 1
        assert metrics.failure_count == 0

        metrics.record_success(1.0)
        assert metrics.success_count == 2
        assert metrics.failure_count == 0

        metrics.record_failure(1.0)
        assert metrics.success_count == 0
        assert metrics.failure_count == 1

    def test_failure_count_tracking(self):
        """Test that consecutive failure count is tracked correctly."""
        metrics = AdaptiveMetrics()

        metrics.record_failure(1.0)
        assert metrics.failure_count == 1
        assert metrics.success_count == 0

        metrics.record_failure(1.0)
        assert metrics.failure_count == 2
        assert metrics.success_count == 0

        metrics.record_success(1.0)
        assert metrics.failure_count == 0
        assert metrics.success_count == 1


class TestAdaptiveStrategy:
    """Tests for AdaptiveStrategy AIMD logic."""

    def test_multiplicative_increase_on_failure(self):
        """Test that interval increases multiplicatively on failure."""
        strategy = AdaptiveStrategy(
            min_interval=0.001,
            max_interval=5.0,
            increase_factor=2.0,
            decrease_step=0.01,
            success_threshold=5,
        )

        outcome = RequestOutcome(group_key="test", started_at=0.0, latency=1.0, status_code=503)

        # First failure: 0.1 * 2.0 = 0.2
        new_interval = strategy.calculate_interval("test", current_interval=0.1, outcome=outcome)
        assert new_interval == 0.2

        # Second failure, sent after the first came back: 0.2 * 2.0 = 0.4
        outcome = RequestOutcome(group_key="test", started_at=1.5, latency=1.0, status_code=503)
        new_interval = strategy.calculate_interval("test", current_interval=0.2, outcome=outcome)
        assert new_interval == 0.4

    def test_additive_decrease_on_success(self):
        """Test that interval decreases additively after success threshold."""
        strategy = AdaptiveStrategy(
            min_interval=0.001,
            max_interval=5.0,
            increase_factor=2.0,
            decrease_step=0.01,
            success_threshold=3,
        )

        outcome = RequestOutcome(group_key="test", started_at=0.0, latency=0.5)

        current_interval = 1.0

        # First success: not enough, interval unchanged
        new_interval = strategy.calculate_interval("test", current_interval, outcome)
        assert new_interval == 1.0

        # Second success: not enough, interval unchanged
        new_interval = strategy.calculate_interval("test", current_interval, outcome)
        assert new_interval == 1.0

        # Third success: threshold reached, decrease by 0.01
        new_interval = strategy.calculate_interval("test", current_interval, outcome)
        assert new_interval == 0.99

        # Fourth success: continue decreasing
        new_interval = strategy.calculate_interval("test", 0.99, outcome)
        assert new_interval == 0.98

    def test_respects_min_max_bounds(self):
        """Test that interval respects min/max bounds."""
        strategy = AdaptiveStrategy(
            min_interval=0.01,
            max_interval=1.0,
            increase_factor=10.0,
            decrease_step=0.5,
        )

        # Test max bound
        failure_outcome = RequestOutcome(group_key="test", started_at=0.0, latency=1.0, status_code=429)

        new_interval = strategy.calculate_interval("test", current_interval=0.5, outcome=failure_outcome)
        assert new_interval <= 1.0  # Should not exceed max

        # Build up success count
        success_outcome = RequestOutcome(group_key="test", started_at=1.5, latency=0.1)
        for _ in range(5):
            strategy.calculate_interval("test", 0.5, success_outcome)

        # Test min bound
        new_interval = strategy.calculate_interval("test", current_interval=0.02, outcome=success_outcome)
        assert new_interval >= 0.01  # Should not go below min

    def test_a_burst_of_failures_counts_once(self):
        """Test that requests in flight when the interval went up do not raise it again."""
        strategy = AdaptiveStrategy(increase_factor=2.0)
        # sent 0.1s apart, each failing 2s later: all of them were in flight at the first failure
        interval = 0.1
        for i in range(20):
            outcome = RequestOutcome(group_key="test", started_at=i * 0.1, latency=2.0, status_code=429)
            interval = strategy.calculate_interval("test", interval, outcome)

        assert interval == 0.2

        # sent after the increase, so the new pace is too fast as well
        outcome = RequestOutcome(group_key="test", started_at=2.5, latency=2.0, status_code=429)
        assert strategy.calculate_interval("test", interval, outcome) == 0.4

    def test_a_burst_within_one_clock_tick_counts_once(self):
        """Test that requests sharing a clock reading with the first failure do not raise the interval again."""
        strategy = AdaptiveStrategy(increase_factor=2.0)
        interval = 0.1
        for _ in range(5):
            outcome = RequestOutcome(group_key="test", started_at=1.0, latency=0.0, status_code=429)
            interval = strategy.calculate_interval("test", interval, outcome)

        assert interval == 0.2

    def test_successes_from_before_the_increase_do_not_undo_it(self):
        """Test that only requests sent at the new pace count towards stepping down."""
        strategy = AdaptiveStrategy(success_threshold=2, decrease_step=0.01)
        failure = RequestOutcome(group_key="test", started_at=0.0, latency=1.0, status_code=429)
        interval = strategy.calculate_interval("test", 0.1, failure)

        for _ in range(10):
            outdated = RequestOutcome(group_key="test", started_at=0.5, latency=1.0, status_code=200)
            interval = strategy.calculate_interval("test", interval, outdated)

        assert interval == 0.2
        assert strategy.get_or_create_metrics("test").success_count == 0

        for _ in range(2):
            fresh = RequestOutcome(group_key="test", started_at=1.5, latency=1.0, status_code=200)
            interval = strategy.calculate_interval("test", interval, fresh)

        assert interval == pytest.approx(0.19)

    def test_retry_after_raises_the_interval_like_any_failure(self):
        """Test that Retry-After is a pause and not a pace."""
        strategy = AdaptiveStrategy(increase_factor=2.0)
        outcome = RequestOutcome(group_key="test", started_at=0.0, latency=1.0, retry_after=3.5, status_code=429)

        assert strategy.calculate_interval("test", current_interval=0.1, outcome=outcome) == 0.2
        assert strategy.calculate_pause(outcome) == 3.5

    @pytest.mark.parametrize(
        ("strategy", "status_code", "retry_after", "expected"),
        [
            (AdaptiveStrategy(max_retry_after=30.0), 429, 100.0, 30.0),
            (AdaptiveStrategy(), 429, None, 0.0),
            (AdaptiveStrategy(), 429, 0.0, 0.0),
            (AdaptiveStrategy(respect_retry_after=False), 429, 5.0, 0.0),
            (AdaptiveStrategy(trigger_statuses=(500,)), 429, 5.0, 0.0),
        ],
        ids=["capped", "absent", "zero", "disabled", "not-a-trigger"],
    )
    def test_pause(self, strategy: AdaptiveStrategy, status_code: int, retry_after: float | None, expected: float):
        outcome = RequestOutcome(
            group_key="test",
            started_at=0.0,
            latency=1.0,
            retry_after=retry_after,
            status_code=status_code,
        )

        assert strategy.calculate_pause(outcome) == expected

    def test_per_group_independence(self):
        """Test that metrics are tracked independently per group."""
        strategy = AdaptiveStrategy(success_threshold=2)

        outcome_a = RequestOutcome(group_key="group-a", started_at=0.0, latency=0.5)

        # Build up success count for group-a
        strategy.calculate_interval("group-a", 1.0, outcome_a)
        strategy.calculate_interval("group-a", 1.0, outcome_a)

        metrics_a = strategy.get_or_create_metrics("group-a")
        metrics_b = strategy.get_or_create_metrics("group-b")

        assert metrics_a.success_count == 2
        assert metrics_b.success_count == 0

    def test_reset_metrics(self):
        """Test that metrics can be reset for a group."""
        strategy = AdaptiveStrategy()

        outcome = RequestOutcome(group_key="test", started_at=0.0, latency=0.5)
        strategy.calculate_interval("test", 1.0, outcome)

        metrics = strategy.get_or_create_metrics("test")
        assert metrics.total_requests == 1

        strategy.reset_metrics("test")
        metrics = strategy.get_or_create_metrics("test")
        assert metrics.total_requests == 0  # Should be fresh metrics


class TestAdaptiveRateLimiterIntegration:
    """Integration tests for adaptive rate limiting."""

    @pytest.mark.asyncio
    async def test_adaptive_slows_down_on_failures(self):
        """Test that adaptive strategy slows down when encountering failures."""

        call_intervals = []
        last_call_time = None

        async def mock_schedule(attempt: Attempt):
            nonlocal last_call_time
            start = monotonic()
            current_time = asyncio.get_event_loop().time()
            if last_call_time is not None:
                call_intervals.append(current_time - last_call_time)
            last_call_time = current_time

            # Simulate server error on first two requests
            if len(call_intervals) < 2:
                exc = HTTPException(
                    url=attempt.request.url,
                    method="GET",
                    headers={},
                    status_code=503,
                    message="Service Unavailable",
                )
                # Simulate RequestManager feedback
                latency = monotonic() - start
                outcome = RequestOutcome(
                    group_key="example.com",
                    started_at=start,
                    latency=latency,
                    retry_after=None,
                    status_code=503,
                    exception_type=HTTPException,
                )
                manager.on_request_outcome(outcome)
                raise exc

        config = RateLimitConfig(
            per_group=True,
            default_interval=0.05,
            cleanup_timeout=2.0,
            adaptive=AdaptiveRateLimitConfig(
                min_interval=0.01,
                max_interval=1.0,
                increase_factor=2.0,
            ),
        )

        manager = RateLimitManager(config, retry_config=RequestRetryConfig(), schedule=mock_schedule)

        for i in range(4):
            attempt = Attempt(priority=i, request=Request(url=f"https://example.com/{i}"))
            await manager(attempt)

        await asyncio.sleep(1.0)

        # Verify that intervals increased after failures
        # After 1st failure, interval should double: 0.05 -> 0.1
        # After 2nd failure, interval should double again: 0.1 -> 0.2
        assert len(call_intervals) >= 2
        if len(call_intervals) >= 3:
            # Second interval should be larger than first (after first failure)
            assert call_intervals[1] > call_intervals[0]

        await manager.close()

    @pytest.mark.asyncio
    async def test_adaptive_respects_retry_after(self):
        """Test that adaptive strategy respects Retry-After headers."""

        call_times = []

        async def mock_schedule(attempt: Attempt):
            start = monotonic()
            call_times.append(asyncio.get_event_loop().time())

            if len(call_times) == 1:
                exc = HTTPException(
                    url=attempt.request.url,
                    method="GET",
                    headers={"Retry-After": "0.2"},
                    status_code=429,
                    message="Too Many Requests",
                )
                # Simulate RequestManager feedback
                latency = monotonic() - start
                outcome = RequestOutcome(
                    group_key="example.com",
                    started_at=start,
                    latency=latency,
                    retry_after=parse_retry_after(exc),
                    status_code=429,
                    exception_type=HTTPException,
                )
                manager.on_request_outcome(outcome)
                raise exc

        config = RateLimitConfig(
            per_group=True,
            default_interval=0.01,
            adaptive=AdaptiveRateLimitConfig(respect_retry_after=True),
        )

        manager = RateLimitManager(config, retry_config=RequestRetryConfig(), schedule=mock_schedule)

        attempt1 = Attempt(priority=1, request=Request(url="https://example.com/1"))
        attempt2 = Attempt(priority=2, request=Request(url="https://example.com/2"))

        await manager(attempt1)
        await manager(attempt2)

        await asyncio.sleep(0.5)

        # Second request should wait approximately the Retry-After duration
        if len(call_times) >= 2:
            interval = call_times[1] - call_times[0]
            assert interval >= 0.2 - 0.05  # Allow some tolerance

        await manager.close()

    @pytest.mark.asyncio
    async def test_adaptive_with_retry_config_triggers(self):
        """Test that adaptive strategy inherits triggers from retry config."""
        retry_config = RequestRetryConfig(
            enabled=True,
            statuses=(500, 503),
            exceptions=(asyncio.TimeoutError,),
        )

        config = RateLimitConfig(
            per_group=True,
            default_interval=0.01,
            adaptive=AdaptiveRateLimitConfig(inherit_retry_triggers=True),
        )

        manager = RateLimitManager(config, schedule=AsyncMock(), retry_config=retry_config)

        # Verify that triggers were inherited
        assert manager.adaptive_strategy is not None
        assert 500 in manager.adaptive_strategy.trigger_statuses
        assert 503 in manager.adaptive_strategy.trigger_statuses
        assert asyncio.TimeoutError in manager.adaptive_strategy.trigger_exceptions

        await manager.close()

    @pytest.mark.asyncio
    async def test_non_adaptive_mode_unchanged(self, monkeypatch: pytest.MonkeyPatch):
        """Test that without adaptive the pause between requests stays the same, failures or not."""
        events: list[str | float] = []
        test_task = asyncio.current_task()
        real_sleep = asyncio.sleep

        # The patch reaches every asyncio.sleep, the polling below included; the limiter sleeps in its own task.
        # What it asks for is checked, not the time that passes: a sleep has no upper bound.
        async def fake_sleep(delay: float):
            if asyncio.current_task() is test_task:
                await real_sleep(delay)
                return

            events.append(delay)
            await real_sleep(0)

        async def mock_schedule(attempt: Attempt):
            events.append(attempt.request.url)
            # a failure the adaptive strategy would slow down on
            manager.on_request_outcome(
                RequestOutcome(
                    group_key="example.com",
                    started_at=monotonic(),
                    latency=0.0,
                    retry_after=None,
                    status_code=503,
                    exception_type=HTTPException,
                ),
            )

        monkeypatch.setattr("recadero.core.rate_limiter.asyncio.sleep", fake_sleep)

        config = RateLimitConfig(per_group=True, default_interval=0.05)
        manager: RateLimitManager = RateLimitManager(config, retry_config=RequestRetryConfig(), schedule=mock_schedule)

        try:
            for i in range(3):
                await manager(Attempt(priority=i, request=Request(url=f"https://example.com/{i}")))

            await wait_for(lambda: len(events) >= 6)

            assert events == [
                "https://example.com/0",
                0.05,
                "https://example.com/1",
                0.05,
                "https://example.com/2",
                0.05,
            ]
        finally:
            await manager.close()


class AdaptiveRateLimitEntrypoint:
    """Test entrypoint that tracks request timing for adaptive rate limiting tests."""

    def __init__(self, num_requests: int = 10):
        self.num_requests = num_requests
        self.request_times = []
        self.responses = []
        self.errors = []

    async def __call__(self, schedule_request: ScheduleRequest):
        for i in range(self.num_requests):
            await schedule_request(
                Request(
                    url=f"https://api.example.com/item/{i}",
                    callback=self.handle_response,
                    errback=self.handle_error,
                ),
            )

    async def handle_response(self, response: Response):
        self.request_times.append(asyncio.get_event_loop().time())
        self.responses.append(response)

    async def handle_error(self, exc: Exception):
        self.request_times.append(asyncio.get_event_loop().time())
        self.errors.append(exc)

    @property
    def intervals(self):
        """Calculate time intervals between consecutive requests."""
        if len(self.request_times) < 2:
            return []

        return [self.request_times[i] - self.request_times[i - 1] for i in range(1, len(self.request_times))]


@pytest.mark.asyncio
async def test_adaptive_rate_limiting_full_flow(mock_app: MockRecadero):
    """
    Full end-to-end test: adaptive rate limiting increases interval on server overload,
    then decreases on sustained success.
    """
    mock_app.server.add(
        "https://api.example.com/item/0",
        handler=lambda _: MockResponse(status=429, headers={"Retry-After": "0.1"}),
    )
    mock_app.server.add(
        "https://api.example.com/item/1",
        handler=lambda _: MockResponse(status=503),
    )
    mock_app.server.add(
        "https://api.example.com/item/2",
        handler=lambda _: MockResponse(status=429),
    )
    for i in range(3, 10):
        mock_app.server.add(
            f"https://api.example.com/item/{i}",
            handler=lambda _: {"status": "ok", "data": "test"},
        )

    entrypoint = AdaptiveRateLimitEntrypoint(num_requests=10)
    mock_app.entrypoint(entrypoint)

    mock_app.config = Config(
        session=SessionConfig(
            rate_limit=RateLimitConfig(
                per_group=True,
                default_interval=0.05,  # Start with 50ms
                adaptive=AdaptiveRateLimitConfig(
                    min_interval=0.01,
                    max_interval=1.0,
                    increase_factor=2.0,
                    decrease_step=0.05,
                    success_threshold=2,  # Decrease after 2 successes
                    respect_retry_after=True,
                ),
            ),
        ),
    )

    async with mock_app:
        await mock_app.wait()

    mock_app.server.assert_all_routes_handled()

    assert len(entrypoint.request_times) == 10
    assert len(entrypoint.errors) == 3
    assert len(entrypoint.responses) == 7

    # The queue is first in, first out, so the three failures come first and take the interval
    # from 50ms to 100ms, 200ms and 400ms; the successes then step it down to 200ms.
    # The interval is read before the outcome arrives, so each one shows up a gap later.
    intervals = entrypoint.intervals
    assert len(intervals) == 9

    peak = max(intervals)
    assert peak >= 0.38, f"Expected the failures to back off to 400ms: {intervals}"
    assert intervals[0] < peak / 2, f"Expected the interval to grow: {intervals}"
    assert intervals[-1] < peak * 0.75, f"Expected the interval to recover: {intervals}"


@pytest.mark.asyncio
async def test_a_burst_of_429_pauses_the_group_and_backs_off_once(
    mock_app: MockRecadero,
    monkeypatch: pytest.MonkeyPatch,
):
    """Ten requests are in flight when the first 429 lands; the group stops, then goes on at twice the interval."""
    burst = 10
    sent: list[float] = []
    failed: list[float] = []
    intervals: list[float] = []
    set_intervals = RequestGroup.set_intervals

    def capture(self: RequestGroup, interval: float, cleanup_timeout: float):
        intervals.append(interval)
        set_intervals(self, interval, cleanup_timeout)

    monkeypatch.setattr(RequestGroup, "set_intervals", capture)

    async def handler(_: object) -> MockResponse:
        sent.append(monotonic())
        if len(sent) > burst:
            return MockResponse(text="ok")

        # nothing comes back until the whole burst is in flight
        await wait_for(lambda: len(sent) >= burst)
        failed.append(monotonic())
        return MockResponse(status=429, headers={"Retry-After": "0.5"})

    mock_app.server.add("https://api.example.com/item", handler=handler, repeat=burst + 2)

    @mock_app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest):
        for _ in range(burst):
            await schedule_request(Request("https://api.example.com/item"))

        # the pause has to hold requests scheduled once it is on, not only the ones queued before
        await wait_for(lambda: len(failed) == burst)
        await asyncio.sleep(0.1)
        for _ in range(2):
            await schedule_request(Request("https://api.example.com/item"))

    mock_app.config = Config(
        session=SessionConfig(
            retry=RequestRetryConfig(enabled=False),
            rate_limit=RateLimitConfig(
                per_group=True,
                default_interval=0.01,
                adaptive=AdaptiveRateLimitConfig(),
            ),
        ),
    )

    # not wait_for: on Python 3.11 it starts wait() a tick late, and that is what picks the mocked backend
    async with mock_app, asyncio.timeout(10.0):
        await mock_app.wait()

    assert len(sent) == burst + 2
    assert intervals == [0.02]
    # the timers and the server clock may disagree by a tick
    assert sent[burst] - failed[0] >= 0.45
