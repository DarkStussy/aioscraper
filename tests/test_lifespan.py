from unittest.mock import AsyncMock

import pytest

from recadero.core import Recadero


async def test_lifespan_startup_shutdown():
    startup_mock = AsyncMock()
    shutdown_mock = AsyncMock()

    async def lifespan(app: Recadero):
        await startup_mock()
        yield
        await shutdown_mock()

    app = Recadero(lifespan=lifespan)
    app._run = AsyncMock()

    async with app:
        startup_mock.assert_called_once()
        shutdown_mock.assert_not_called()

    shutdown_mock.assert_called_once()


async def test_lifespan_decorator():
    events = []

    app = Recadero()
    app._run = AsyncMock()

    @app.lifespan
    async def lifespan(instance: Recadero):
        assert instance is app
        events.append("startup")
        yield
        events.append("shutdown")

    async with app:
        assert events == ["startup"]

    assert events == ["startup", "shutdown"]


async def test_lifespan_error_in_startup():
    async def simple_lifespan(app: Recadero):
        raise ValueError("Startup error")
        yield

    app = Recadero(lifespan=simple_lifespan)
    app._run = AsyncMock()

    with pytest.raises(ValueError, match="Startup error"):
        async with app:
            pass


async def test_lifespan_error_in_shutdown():
    async def simple_lifespan(app: Recadero):
        yield
        raise ValueError("Shutdown error")

    app = Recadero(lifespan=simple_lifespan)
    app._run = AsyncMock()

    with pytest.raises(ValueError, match="Shutdown error"):
        async with app:
            pass


async def test_multiple_lifespans_override():
    # Only the last registered lifespan should be active
    events = []

    async def lifespan1(app: Recadero):
        events.append("1_start")
        yield
        events.append("1_stop")

    async def lifespan2(app: Recadero):
        events.append("2_start")
        yield
        events.append("2_stop")

    app = Recadero(lifespan=lifespan1)
    # This manually overwrites the internal handler via the decorator method
    app.lifespan(lifespan2)
    app._run = AsyncMock()

    async with app:
        assert events == ["2_start"]

    assert events == ["2_start", "2_stop"]


async def test_lifespan_execution_order():
    events = []

    async def lifespan(app: Recadero):
        events.append("startup")
        yield
        events.append("shutdown")

    app = Recadero(lifespan=lifespan)

    # Mock the start method to verify it runs after startup
    original_start = app._start
    app._start = lambda: events.append("start") or original_start()
    app._run = AsyncMock()

    async with app:
        assert events == ["startup", "start"]

    assert events == ["startup", "start", "shutdown"]
