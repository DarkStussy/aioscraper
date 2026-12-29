import asyncio
from collections.abc import AsyncIterable, Awaitable, Callable, Iterable
from typing import TypeVar

T = TypeVar("T")


async def each(
    items: Iterable[T] | AsyncIterable[T],
    process: Callable[[T], Awaitable[None]],
    *,
    limit: int,
) -> None:
    """Process a lazy source with at most ``limit`` concurrent operations.

    Each item runs in a fresh task. A slot covers everything ``process`` awaits,
    including saving the result. No results are collected. The caller owns the
    source and any resources it needs.

    Args:
        items: A synchronous or asynchronous iterable, read one item at a time.
        process: An async operation to run for each item.
        limit: Maximum number of unfinished operations in this call.

    Raises:
        TypeError: The limit is not an integer.
        ValueError: The limit is less than one.
        ExceptionGroup: An operation or the source failed. As with
            ``asyncio.TaskGroup``, sibling tasks are cancelled and awaited first.
    """
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise TypeError("limit must be an integer")
    if limit < 1:
        raise ValueError("limit must be positive")

    space = asyncio.Semaphore(limit)

    async def run(item: T) -> None:
        await process(item)

    async with asyncio.TaskGroup() as group:

        async def submit(item: T) -> None:
            operation = run(item)
            try:
                task = group.create_task(operation)
            except BaseException:
                operation.close()
                raise
            task.add_done_callback(lambda _: space.release())
            # Reserve the next slot before advancing the source, even for an async cursor.
            await space.acquire()

        await space.acquire()
        if isinstance(items, AsyncIterable):
            async for item in items:
                await submit(item)
        else:
            for item in items:
                await submit(item)
