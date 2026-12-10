import asyncio
from collections.abc import Coroutine
from types import TracebackType
from typing import Any, Self


class Scope:
    """A `TaskGroup` for background tasks that live as long as the scope.

    Like a `TaskGroup`, a failing task cancels the body of the `async with`, and
    its exception is raised from the `async with` in an `ExceptionGroup`.
    Unlike a `TaskGroup`, leaving the scope cancels the tasks that are still
    running instead of waiting for them, so endless tasks never outlive it.
    """

    def __init__(self) -> None:
        self._group = asyncio.TaskGroup()
        self._tasks = set[asyncio.Task[Any]]()

    def spawn(self, coroutine: Coroutine[Any, Any, Any], name: str) -> None:
        task = self._group.create_task(coroutine, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def __aenter__(self) -> Self:
        await self._group.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        for task in self._tasks:
            task.cancel()
        await self._group.__aexit__(exc_type, exc_val, exc_tb)
