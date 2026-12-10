"""`Scope`: background tasks that can't outlive their owner."""

import asyncio

import pytest

from dnetcrawl.utils.scope import Scope


async def wait_forever() -> None:
    await asyncio.Event().wait()


async def fail() -> None:
    raise RuntimeError("task failed")


async def test_failing_task_cancels_body_and_raises() -> None:
    body_finished = False

    async def run() -> None:
        nonlocal body_finished
        async with Scope() as scope:
            scope.spawn(fail(), "fail")
            await wait_forever()  # Cancelled by the failing task.
            body_finished = True

    with pytest.raises(ExceptionGroup) as error:
        await run()

    assert not body_finished
    assert error.group_contains(RuntimeError, match="task failed")


async def test_exit_cancels_running_tasks() -> None:
    cancelled = False

    async def task() -> None:
        nonlocal cancelled
        try:
            await wait_forever()
        except asyncio.CancelledError:
            cancelled = True
            raise

    # Without cancelling on exit, the scope would wait for the task forever.
    async with Scope() as scope:
        scope.spawn(task(), "task")
        await asyncio.sleep(0)  # Let the task start.

    assert cancelled


async def test_outer_cancellation_propagates() -> None:
    # `asyncio.timeout` only raises `TimeoutError` when its cancellation comes
    # back out of the scope, i.e. the scope doesn't swallow it.
    async def run() -> None:
        async with asyncio.timeout(0), Scope() as scope:
            scope.spawn(wait_forever(), "wait")
            await wait_forever()

    with pytest.raises(TimeoutError):
        await run()
