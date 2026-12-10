"""`Promise`: a result that a callback delivers later."""

import asyncio
import gc

import pytest

from dnetcrawl.utils.promise import Promise


async def test_wait_returns_the_result() -> None:
    promise = Promise[int]()
    promise.resolve(1)

    assert await promise == 1


async def test_wait_raises_the_error() -> None:
    promise = Promise[int]()
    promise.fail(RuntimeError("failed"))

    with pytest.raises(RuntimeError, match="failed"):
        await promise


async def test_only_the_first_result_counts() -> None:
    promise = Promise[int]()
    promise.resolve(1)
    promise.resolve(2)
    promise.fail(RuntimeError("ignored"))

    assert await promise == 1


async def test_cancelled_wait_leaves_promise_waitable() -> None:
    promise = Promise[int]()

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0):
            await promise
    promise.resolve(1)

    assert await promise == 1


async def test_error_nobody_waits_for_is_not_logged() -> None:
    promise = Promise[int]()
    promise.fail(RuntimeError("unseen"))

    del promise
    gc.collect()  # An unretrieved exception would be logged now.


async def test_resolve_threadsafe_from_another_thread() -> None:
    promise = Promise[int]()

    await asyncio.to_thread(promise.resolve_threadsafe, 1)

    assert await promise == 1


def test_resolve_threadsafe_after_loop_closed_does_nothing() -> None:
    async def create() -> Promise[int]:
        return Promise[int]()

    with asyncio.Runner() as runner:  # noqa: TID251 (a loop it can close)
        promise = runner.run(create())

    promise.resolve_threadsafe(1)
