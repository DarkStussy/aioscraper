import asyncio
import os
import signal
import sys
from contextlib import suppress
from types import FrameType
from unittest.mock import AsyncMock

import pytest

from recadero.config import Config, ExecutionConfig
from recadero.core import Recadero
from recadero.core.errors import RunResult
from recadero.core.runner import _run_app, _run_without_force_exit, run


def make_app_mock() -> AsyncMock:
    app = AsyncMock()
    app.entered = False
    app.exited = False
    app.started = False
    app.canceled = False
    app.canceled_by_timeout = False
    app._stop = asyncio.Event()
    app.result = RunResult()

    async def aenter():
        app.entered = True
        return app

    async def aexit(exc_type, exc_val, exc_tb):
        app.exited = True

    async def wait():
        app.started = True
        try:
            await asyncio.wait_for(app._stop.wait(), app.config.execution.timeout)
        except TimeoutError:
            app.canceled = True
            app.canceled_by_timeout = True
        except asyncio.CancelledError:
            app.canceled = True
            raise

    app.__aenter__.side_effect = aenter
    app.__aexit__.side_effect = aexit
    app.wait.side_effect = wait
    app.stop = app._stop.set
    return app


@pytest.mark.asyncio
async def test_shutdown_event_cancels_app():
    app = make_app_mock()
    app.config = Config(execution=ExecutionConfig(timeout=None, shutdown_timeout=0.05))
    shutdown = asyncio.Event()

    async def trigger_shutdown():
        await asyncio.sleep(0.01)
        shutdown.set()

    trigger = asyncio.create_task(trigger_shutdown())
    await _run_without_force_exit(app, shutdown)
    trigger.cancel()
    with suppress(asyncio.CancelledError):
        await trigger

    assert app.entered is True
    assert app.exited is True
    assert app.started is True
    assert app.canceled is True


@pytest.mark.asyncio
async def test_shutdown_grants_grace_period_to_in_flight_work():
    """In-flight work that finishes inside shutdown_timeout must not be canceled."""
    app = make_app_mock()
    app.config = Config(execution=ExecutionConfig(timeout=None, shutdown_timeout=0.5))
    shutdown = asyncio.Event()

    async def trigger_shutdown():
        await asyncio.sleep(0.01)
        shutdown.set()
        # 150ms of work after the signal, well inside the 500ms grace period.
        await asyncio.sleep(0.15)
        app.stop()

    trigger = asyncio.create_task(trigger_shutdown())
    await _run_without_force_exit(app, shutdown)
    await trigger

    assert app.started is True
    assert app.exited is True
    assert app.canceled is False


@pytest.mark.asyncio
async def test_execution_timeout_cancels_app():
    app = make_app_mock()
    app.config = Config(execution=ExecutionConfig(timeout=0.02, shutdown_timeout=0.01))
    shutdown = asyncio.Event()

    await _run_without_force_exit(app, shutdown)

    assert app.canceled is True
    assert app.canceled_by_timeout is True


@pytest.mark.asyncio
async def test_force_exit_path():
    app = make_app_mock()
    app.config = Config(execution=ExecutionConfig(timeout=None, shutdown_timeout=0.05))
    shutdown = asyncio.Event()
    force_exit = asyncio.Event()

    async def trigger_force_exit():
        shutdown.set()
        await asyncio.sleep(0.01)
        force_exit.set()

    trigger = asyncio.create_task(trigger_force_exit())
    await _run_app(
        app,
        shutdown_event=shutdown,
        force_exit_event=force_exit,
        install_signal_handlers=False,
    )
    trigger.cancel()
    with suppress(asyncio.CancelledError):
        await trigger

    assert app.canceled is True


def _app_handler(signum: int, frame: FrameType | None):
    pass


@pytest.fixture
def app_sigterm_handler():
    "Stands in for an application's SIGTERM handler."
    original = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, _app_handler)
    try:
        yield _app_handler
    finally:
        signal.signal(signal.SIGTERM, original)


@pytest.mark.asyncio
async def test_run_puts_the_previous_handler_back(app_sigterm_handler):
    await run(Recadero(config=Config()))

    assert signal.getsignal(signal.SIGTERM) is app_sigterm_handler


@pytest.mark.asyncio
async def test_run_can_leave_signals_alone(app_sigterm_handler):
    seen: list[object] = []
    app = Recadero(config=Config())

    @app.entrypoint
    async def entrypoint():
        seen.append(signal.getsignal(signal.SIGTERM))

    await run(app, install_signal_handlers=False)

    assert seen == [app_sigterm_handler]


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="os.kill cannot deliver SIGTERM to a handler on Windows")
async def test_run_turns_sigterm_into_a_graceful_shutdown(app_sigterm_handler):
    app = Recadero(config=Config(execution=ExecutionConfig(shutdown_timeout=0.05)))

    @app.entrypoint
    async def entrypoint():
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(30)

    result = await asyncio.wait_for(run(app), timeout=5.0)

    assert result.interrupted is True
    assert signal.getsignal(signal.SIGTERM) is app_sigterm_handler


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="os.kill cannot deliver SIGTERM to a handler on Windows")
async def test_a_run_ending_early_keeps_the_handlers_of_one_still_going(app_sigterm_handler):
    first = Recadero(config=Config())
    second = Recadero(config=Config(execution=ExecutionConfig(shutdown_timeout=0.05)))
    second_started = asyncio.Event()

    @first.entrypoint
    async def first_entrypoint():
        await second_started.wait()

    @second.entrypoint
    async def second_entrypoint():
        second_started.set()
        await asyncio.sleep(30)

    second_run = asyncio.create_task(run(second))
    await run(first)

    os.kill(os.getpid(), signal.SIGTERM)
    result = await asyncio.wait_for(second_run, timeout=5.0)

    assert result.interrupted is True
    assert signal.getsignal(signal.SIGTERM) is app_sigterm_handler


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="os.kill cannot deliver SIGTERM to a handler on Windows")
async def test_a_signal_reaches_every_overlapping_run(app_sigterm_handler):
    apps = [Recadero(config=Config(execution=ExecutionConfig(shutdown_timeout=0.05))) for _ in range(2)]
    started = [asyncio.Event() for _ in apps]

    for app, event in zip(apps, started, strict=True):

        @app.entrypoint
        async def entrypoint(event: asyncio.Event = event):
            event.set()
            await asyncio.sleep(30)

    runs = [asyncio.create_task(run(app)) for app in apps]
    for event in started:
        await event.wait()

    os.kill(os.getpid(), signal.SIGTERM)
    results = await asyncio.wait_for(asyncio.gather(*runs), timeout=5.0)

    assert [result.interrupted for result in results] == [True, True]
    assert signal.getsignal(signal.SIGTERM) is app_sigterm_handler
