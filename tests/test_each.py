import asyncio
import sys
from contextvars import ContextVar
from typing import Any

import pytest

from recadero import Client, each
from recadero.config import Config, SchedulerConfig
from recadero.exceptions import HTTPException
from tests.helpers import wait_for
from tests.test_calls import MemorySession
from tests.test_ticket import text

pytestmark = pytest.mark.timeout(5)


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_each_pulls_only_as_many_items_as_it_can_process(asynchronous: bool):
    read: list[int] = []
    saved: list[int] = []
    gates = [asyncio.Event() for _ in range(4)]

    def source():
        for i in range(len(gates)):
            read.append(i)
            yield i

    async def cursor():
        for item in source():
            await asyncio.sleep(0)
            yield item

    async def process(item: int):
        await gates[item].wait()
        saved.append(item)

    task = asyncio.create_task(each(cursor() if asynchronous else source(), process, limit=2))
    await wait_for(lambda: len(read) >= 2)
    assert read == [0, 1]
    gates[1].set()
    await wait_for(lambda: len(read) >= 3)
    assert read == [0, 1, 2]
    assert saved == [1]
    for gate in gates:
        gate.set()
    await task
    assert sorted(saved) == list(range(4))


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
async def test_invalid_limit_fails_before_reading_input(limit: Any):
    def source():
        pytest.fail("read before validating the limit")
        yield 1

    async def process(i: int):
        pytest.fail("unexpected item")

    with pytest.raises((TypeError, ValueError), match="limit"):
        await each(source(), process, limit=limit)


@pytest.mark.parametrize("eager", [False, True])
async def test_each_gives_every_item_its_own_context(eager: bool):
    if eager and sys.version_info < (3, 12):
        pytest.skip("eager tasks require Python 3.12")
    current = ContextVar("account", default=-1)
    seen: list[int] = []

    async def process(item: int):
        assert current.get() == -1
        current.set(item)
        seen.append(item)

    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    if eager:
        loop.set_task_factory(getattr(asyncio, "eager_task_factory"))  # noqa: B009
    try:
        await each([], process, limit=1)
        await each(range(100), process, limit=1)
    finally:
        loop.set_task_factory(previous)
    assert current.get() == -1
    assert seen == list(range(100))


async def test_each_cancels_siblings_and_runs_cleanup_on_failure():
    started = asyncio.Event()
    cleaned = asyncio.Event()

    async def process(item: int):
        if item == 0:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                cleaned.set()
        elif item == 1:
            await started.wait()
            raise ValueError("save failed")
        else:
            pytest.fail("read past a failed operation")

    with pytest.raises(ExceptionGroup) as failure:
        await each(range(1000), process, limit=2)
    assert cleaned.is_set()
    (error,) = failure.value.exceptions
    assert isinstance(error, ValueError)
    assert str(error) == "save failed"


async def test_each_cancels_active_work_when_the_cursor_fails():
    started = asyncio.Event()
    cleaned = asyncio.Event()

    async def cursor():
        yield 1
        await started.wait()
        raise OSError("cursor lost")

    async def process(item: int):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    with pytest.raises(ExceptionGroup) as failure:
        await each(cursor(), process, limit=2)
    assert isinstance(failure.value.exceptions[0], OSError)
    assert cleaned.is_set()


async def test_each_cancels_every_operation_when_the_caller_is_cancelled():
    active: set[int] = set()

    async def process(item: int):
        active.add(item)
        try:
            await asyncio.Event().wait()
        finally:
            active.remove(item)

    task = asyncio.create_task(each(range(1_000_000), process, limit=3))
    await wait_for(lambda: len(active) == 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not active


async def test_each_shares_client_limits_and_can_handle_one_account_locally():
    session = MemorySession(statuses={"disabled": [401]})
    config = Config(scheduler=SchedulerConfig(concurrent_requests=1, ready_queue_max_size=1))
    saved: list[str] = []

    async with Client(config=config, sessionmaker_factory=lambda _: lambda: session) as client:

        async def collect(account: str) -> None:
            try:
                await client.fetch(text, account)
            except HTTPException as exc:
                if exc.status_code != 401:
                    raise
                return
            await client.fetch(text, account + "/next")
            saved.append(account)

        await each(["one", "disabled", "two"], collect, limit=3)

    assert sorted(saved) == ["one", "two"]
    assert sorted(session.paths) == ["disabled", "one", "one/next", "two", "two/next"]


async def test_each_closes_coroutine_if_task_factory_rejects_it():
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    rejected = []

    def reject(loop, coro, **kwargs):
        rejected.append(coro)
        raise RuntimeError("no tasks")

    async def process(item: int):
        pytest.fail("unexpected item")

    try:
        loop.set_task_factory(reject)
        with pytest.raises(ExceptionGroup) as raised:
            await each([1], process, limit=1)
    finally:
        loop.set_task_factory(previous)
    assert isinstance(raised.value.exceptions[0], RuntimeError)
    assert rejected[0].cr_frame is None
