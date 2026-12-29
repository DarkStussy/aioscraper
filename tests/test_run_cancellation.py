import asyncio
import gc
import sys
from time import monotonic

import pytest

from recadero import Recadero
from recadero.config import (
    Config,
    ExecutionConfig,
    RequestRetryConfig,
    SchedulerConfig,
    SessionConfig,
)
from recadero.core.session import BaseRequestContextManager, BaseSession
from recadero.exceptions import ConnectionFailed
from recadero.limits import Limit, Rule
from recadero.types import Request, Response, ScheduleRequest
from tests.helpers import wait_for
from tests.manager import by_host
from tests.mocks import make_response

REQUESTS = 100
LATENCY = 0.05


class _SlowRequestContextManager(BaseRequestContextManager):
    async def __aenter__(self) -> Response:
        await asyncio.sleep(LATENCY)
        return make_response(url=self._request.url, method=self._request.method, headers={})


class _InstantRequestContextManager(BaseRequestContextManager):
    async def __aenter__(self) -> Response:
        return make_response(url=self._request.url, method=self._request.method, headers={})


class _StuckRequestContextManager(BaseRequestContextManager):
    async def __aenter__(self) -> Response:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class SlowSession(BaseSession):
    def __init__(self):
        self.sent: list[str] = []

    def make_request(self, request: Request) -> BaseRequestContextManager:
        self.sent.append(request.url)
        return _SlowRequestContextManager(request)

    async def _close_client(self): ...


def _app(
    session: SlowSession,
    rule: Rule | None,
    *,
    concurrent_requests: int = 1,
    timeout: float | None = None,
    pending_requests: int = 1,
    ready_queue_max_size: int = 0,
) -> Recadero:
    return Recadero(
        config=Config(
            scheduler=SchedulerConfig(
                concurrent_requests=concurrent_requests,
                pending_requests=pending_requests,
                ready_queue_max_size=ready_queue_max_size,
            ),
            session=SessionConfig(retry=RequestRetryConfig(enabled=False)),
            execution=ExecutionConfig(timeout=timeout),
        ),
        rule=rule,
        sessionmaker_factory=lambda _: lambda: session,
    )


async def _schedule_all(schedule_request: ScheduleRequest):
    for i in range(REQUESTS):
        await schedule_request(Request(f"https://api.test.com/{i}"))


@pytest.mark.parametrize(
    ("rule", "concurrent_requests"),
    [
        (None, 1),
        (lambda _: Limit.every("slow", seconds=LATENCY).by(1), 64),
        (by_host(Limit.concurrent("test", max_in_flight=64)), 1),
        (by_host(Limit.concurrent("test", max_in_flight=1)), 64),
    ],
    ids=["ungrouped", "paced", "per-group", "group-ceiling"],
)
@pytest.mark.parametrize("stop", ["timeout", "close", "shutdown"])
async def test_a_stopped_run_does_not_drain_the_queue(stop: str, rule: Rule | None, concurrent_requests: int):
    session = SlowSession()
    app = _app(
        session,
        rule,
        concurrent_requests=concurrent_requests,
        timeout=0.2 if stop == "timeout" else None,
    )
    app.entrypoint(_schedule_all)
    tasks = asyncio.all_tasks()

    async with app:
        if stop == "timeout":
            assert (await app.wait()).timed_out is True
        else:
            await wait_for(lambda: len(session.sent) >= 2)
            stopped = monotonic()
            await (app.close() if stop == "close" else app.shutdown())
            # the whole queue takes 5s
            assert monotonic() - stopped < 2.0

    assert 0 < len(session.sent) < REQUESTS / 2
    assert app.result.canceled is True
    assert app.result.ok is False
    # nothing outlives the run, and no request job is left unawaited
    assert asyncio.all_tasks() == tasks
    gc.collect()


async def test_a_failed_entrypoint_does_not_drop_what_was_queued():
    session = SlowSession()
    app = _app(session, None, concurrent_requests=64)

    @app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest):
        await _schedule_all(schedule_request)
        raise ValueError("entrypoint failed")

    app.start()
    with pytest.raises(ValueError, match="entrypoint failed"):
        await app.wait()

    assert len(session.sent) == REQUESTS

    with pytest.raises(ValueError, match="entrypoint failed"):
        await app.close()


async def test_a_request_to_stub_does_not_stop_its_group():
    """The group's stop sentinel used to be recognized by this URL."""
    session = SlowSession()
    app = _app(session, by_host(Limit.concurrent("test", max_in_flight=64)))

    @app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(Request("stub"))
        await schedule_request(Request("other"))

    async with app:
        result = await app.wait()

    assert session.sent == ["stub", "other"]
    assert result.requests_succeeded == 2


@pytest.mark.parametrize("limited", [False, True])
async def test_nothing_new_is_sent_while_an_entrypoint_cleans_up(limited: bool):
    session = SlowSession()
    app = _app(
        session, by_host(Limit.concurrent("test", max_in_flight=64)) if limited else None, concurrent_requests=10
    )
    sent_at_cancel = 0

    @app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest):
        nonlocal sent_at_cancel
        try:
            await _schedule_all(schedule_request)
            await asyncio.sleep(30)
        finally:
            sent_at_cancel = len(session.sent)
            await asyncio.sleep(LATENCY * 6)

    async with app:
        await wait_for(lambda: len(session.sent) == 10)

    assert len(session.sent) == sent_at_cancel
    assert app.result.requests_started == sent_at_cancel


async def test_a_cleanup_that_schedules_is_not_blocked_on_admission():
    """What a stopped run drops still gives its slot back."""
    session = SlowSession()
    app = _app(session, None, ready_queue_max_size=1)
    cleaned = False

    @app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest):
        nonlocal cleaned
        try:
            await _schedule_all(schedule_request)
        finally:
            for i in range(5):
                await schedule_request(Request(f"https://api.test.com/cleanup/{i}"))

            cleaned = True

    async with app:
        await wait_for(lambda: len(session.sent) >= 2)
        await asyncio.wait_for(app.close(), timeout=5.0)

    assert cleaned
    assert not [url for url in session.sent if "cleanup" in url]


async def test_a_run_that_canceled_itself_is_not_ok():
    session = SlowSession()
    app = _app(session, None)

    @app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest):
        await _schedule_all(schedule_request)
        raise asyncio.CancelledError

    async with app:
        result = await app.wait()

    assert result.canceled is True
    assert result.ok is False


async def test_a_close_during_teardown_does_not_mark_a_complete_run_canceled():
    closing = asyncio.Event()

    class SlowClosingSession(SlowSession):
        async def _close_client(self):
            closing.set()
            await asyncio.sleep(30)

    session = SlowClosingSession()
    app = _app(session, None)

    @app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(Request("https://api.test.com/1"))

    async with app:
        await asyncio.wait_for(closing.wait(), timeout=5.0)

    assert app.result.requests_succeeded == 1
    assert app.result.canceled is False
    assert app.result.ok is True


@pytest.mark.skipif(sys.version_info < (3, 12), reason="eager tasks are new in Python 3.12")
@pytest.mark.parametrize("limited", [False, True])
async def test_closing_runs_no_pending_request_under_eager_tasks(limited: bool):
    """Creating a task for a pending request during close would run it under an eager task factory."""

    class InstantSession(SlowSession):
        def make_request(self, request: Request) -> BaseRequestContextManager:
            self.sent.append(request.url)
            return _InstantRequestContextManager(request)

    called = 0

    async def callback():
        nonlocal called
        called += 1
        await asyncio.sleep(30)

    session = InstantSession()
    app = _app(
        session, by_host(Limit.concurrent("test", max_in_flight=64)) if limited else None, pending_requests=REQUESTS
    )

    @app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest):
        for i in range(REQUESTS):
            await schedule_request(Request(f"https://api.test.com/{i}", callback=callback))

    loop = asyncio.get_running_loop()
    loop.set_task_factory(getattr(asyncio, "eager_task_factory"))  # noqa: B009
    try:
        async with app:
            await wait_for(lambda: called == 1)
            # lets the rest reach the scheduler
            await asyncio.sleep(0.1)
    finally:
        loop.set_task_factory(None)

    assert called == 1
    assert len(session.sent) == 1


@pytest.mark.parametrize("limited", [False, True])
async def test_a_cleanup_that_schedules_does_not_wait_for_a_stuck_request(limited: bool):
    """The request in flight is canceled only after the cleanup, so it cannot be what frees the slot."""

    class StuckSession(SlowSession):
        def make_request(self, request: Request) -> BaseRequestContextManager:
            self.sent.append(request.url)
            return _StuckRequestContextManager(request)

    session = StuckSession()
    app = _app(
        session, by_host(Limit.concurrent("test", max_in_flight=64)) if limited else None, ready_queue_max_size=1
    )
    cleaned = False

    @app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest):
        nonlocal cleaned
        # not canceled with the entrypoint: it has to be let go by the stop itself
        producer = asyncio.create_task(_schedule_all(schedule_request))
        try:
            await asyncio.sleep(30)
        finally:
            await schedule_request(Request("https://api.test.com/cleanup"))
            await producer
            cleaned = True

    app.start()
    await wait_for(lambda: len(session.sent) == 1)
    # lets the producer fill the queue
    await asyncio.sleep(0.1)
    await asyncio.wait_for(app.close(), timeout=5.0)

    assert cleaned
    assert len(session.sent) == 1


@pytest.mark.parametrize("stop", ["close", "self-cancel", "failure"])
async def test_no_entrypoint_outlives_the_run(stop: str):
    session = SlowSession()
    app = _app(session, None)
    started = asyncio.Event()
    cleaned = False
    tasks = asyncio.all_tasks()

    @app.entrypoint
    async def first():
        await started.wait()
        if stop == "self-cancel":
            raise asyncio.CancelledError
        if stop == "failure":
            raise ValueError("entrypoint failed")

        await asyncio.sleep(30)

    @app.entrypoint
    async def second():
        nonlocal cleaned
        started.set()
        try:
            await asyncio.sleep(30)
        finally:
            await asyncio.sleep(0.2)
            cleaned = True

    app.start()
    await started.wait()
    if stop == "close":
        await app.close()
    elif stop == "self-cancel":
        assert (await asyncio.wait_for(app.wait(), timeout=5.0)).canceled is True
    else:
        with pytest.raises(ValueError, match="entrypoint failed"):
            await asyncio.wait_for(app.wait(), timeout=5.0)

    assert cleaned
    assert asyncio.all_tasks() == tasks


async def test_a_second_cancellation_interrupts_the_cleanup_and_still_waits_for_it():
    """What a second SIGINT does."""
    session = SlowSession()
    app = _app(session, None)
    cleaning = asyncio.Event()
    tasks = asyncio.all_tasks()

    @app.entrypoint
    async def entrypoint():
        try:
            await asyncio.sleep(30)
        finally:
            cleaning.set()
            await asyncio.sleep(30)

    app.start()
    await asyncio.sleep(0)
    closing = asyncio.create_task(app.close())
    await asyncio.wait_for(cleaning.wait(), timeout=5.0)
    closing.cancel()
    await asyncio.wait((closing,), timeout=5.0)

    assert closing.done()
    assert asyncio.all_tasks() == tasks


@pytest.mark.parametrize("limited", [False, True])
@pytest.mark.parametrize("ready_queue_max_size", [0, 1])
async def test_a_failure_is_not_held_back_by_an_entrypoint_that_keeps_producing(
    limited: bool,
    ready_queue_max_size: int,
):
    session = SlowSession()
    app = _app(
        session,
        by_host(Limit.concurrent("test", max_in_flight=64)) if limited else None,
        concurrent_requests=10,
        ready_queue_max_size=ready_queue_max_size,
    )
    accepted = 0

    @app.entrypoint
    async def failing():
        await wait_for(lambda: len(session.sent) >= 5)
        raise ValueError("entrypoint failed")

    @app.entrypoint
    async def producing(schedule_request: ScheduleRequest):
        nonlocal accepted
        while True:
            await schedule_request(Request(f"https://api.test.com/{accepted}"))
            accepted += 1
            await asyncio.sleep(0.005)

    app.start()
    with pytest.raises(ValueError, match="entrypoint failed"):
        await asyncio.wait_for(app.wait(), timeout=5.0)

    # what was accepted is still sent
    assert len(session.sent) == accepted


async def test_a_failure_keeps_the_retries_and_follow_ups_of_accepted_requests():
    class FlakySession(SlowSession):
        def make_request(self, request: Request) -> BaseRequestContextManager:
            context = super().make_request(request)
            if self.sent.count(request.url) == 1:
                raise ConnectionFailed(request.url, request.method, "refused")

            return context

    session = FlakySession()
    app = Recadero(
        config=Config(session=SessionConfig(retry=RequestRetryConfig(attempts=1, base_delay=0.05))),
        sessionmaker_factory=lambda _: lambda: session,
    )

    async def follow_up(schedule_request: ScheduleRequest):
        await schedule_request(Request("https://api.test.com/follow-up"))

    @app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(Request("https://api.test.com/first", callback=follow_up))
        raise ValueError("entrypoint failed")

    app.start()
    with pytest.raises(ValueError, match="entrypoint failed"):
        await asyncio.wait_for(app.wait(), timeout=5.0)

    assert [url.rsplit("/", 1)[-1] for url in session.sent] == ["first", "first", "follow-up", "follow-up"]
    assert app.result.requests_succeeded == 2


async def test_a_timeout_during_the_cleanup_after_a_failure_stops_the_queue():
    """The cleanup is already under way: it is not interrupted, and nothing new is sent under it."""
    session = SlowSession()
    app = _app(session, None, concurrent_requests=2)
    cleaned = False

    @app.entrypoint
    async def failing(schedule_request: ScheduleRequest):
        await _schedule_all(schedule_request)
        await wait_for(lambda: len(session.sent) >= 2)
        raise ValueError("entrypoint failed")

    @app.entrypoint
    async def cleaning():
        nonlocal cleaned
        try:
            await asyncio.sleep(30)
        finally:
            await asyncio.sleep(1.0)
            cleaned = True

    app.start()
    # the rest of the queue takes 2.5s
    result = await asyncio.wait_for(app.wait(timeout=0.2), timeout=5.0)

    assert result.timed_out is True
    assert cleaned
    assert len(session.sent) < 20


@pytest.mark.parametrize("limited", [False, True])
@pytest.mark.parametrize("stop", ["timeout", "close"])
async def test_stopping_the_drain_after_a_failure_does_not_depend_on_grouping(stop: str, limited: bool):
    """Ungrouped, the listener is canceled mid hand-off and used to swallow the cancellation."""
    session = SlowSession()
    app = _app(session, by_host(Limit.concurrent("test", max_in_flight=64)) if limited else None)

    @app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest):
        await _schedule_all(schedule_request)
        raise ValueError("entrypoint failed")

    app.start()
    if stop == "timeout":
        result = await asyncio.wait_for(app.wait(timeout=0.12), timeout=5.0)
    else:
        await wait_for(lambda: len(session.sent) >= 2)
        await asyncio.wait_for(app.close(), timeout=5.0)
        result = app.result

    assert result.timed_out is (stop == "timeout")
    assert result.canceled is True
    assert len(session.sent) < REQUESTS / 2


async def test_close_timeout_interrupts_stalled_callback_cleanup():
    started = asyncio.Event()
    interrupted = asyncio.Event()

    async def callback():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                interrupted.set()
                raise

    app = _app(SlowSession(), None)

    @app.entrypoint
    async def entrypoint(schedule_request: ScheduleRequest):
        await schedule_request(Request("https://api.test.com/1", callback=callback))

    async with asyncio.timeout(3), app:
        await started.wait()

    assert interrupted.is_set()
