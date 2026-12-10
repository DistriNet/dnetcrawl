import asyncio
import contextlib
from collections.abc import Generator
from typing import Any


class Promise[T]:
    """A result that a callback delivers later."""

    def __init__(self) -> None:
        self.__loop = asyncio.get_running_loop()
        self.__future: asyncio.Future[T] = self.__loop.create_future()

    def resolve(self, result: T) -> None:
        if not self.__future.done():
            self.__future.set_result(result)

    def fail(self, error: BaseException) -> None:
        if not self.__future.done():
            self.__future.set_exception(error)
            # Marks the exception as retrieved, so asyncio doesn't log it when
            # nobody waits for it.
            self.__future.exception()

    def resolve_threadsafe(self, result: T) -> None:
        # Does nothing once the loop is closed.
        with contextlib.suppress(RuntimeError):
            self.__loop.call_soon_threadsafe(self.resolve, result)

    def __await__(self) -> Generator[Any, None, T]:
        # Shielded, so a cancelled `await` doesn't cancel the promise itself.
        return asyncio.shield(self.__future).__await__()
