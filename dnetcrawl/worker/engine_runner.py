import asyncio
import dataclasses
from abc import abstractmethod
from typing import Any, final

from dnetcrawl.command import Entry
from dnetcrawl.engines.base import Engine, Result
from dnetcrawl.resource import Resource


class EngineStartError(Exception):
    """The engine failed to start."""


class EngineTimeoutError(TimeoutError):
    """The engine didn't finish before the engine timeout."""


class EngineStuckError(Exception):
    """The engine kept running after it was killed."""


@dataclasses.dataclass(frozen=True)
class EngineRun:
    result: Result
    # Why stopping the engine failed or timed out; the result is complete
    # either way.
    stop_error: Exception | None = None


class EngineRunner(Resource):
    """Runs `engine` isolated from the worker.

    Implementations provide `_start`, `_execute` and `_stop`. When a wait on
    one of them is cancelled, they kill the engine, and raise
    `EngineStuckError` if it doesn't end after that.
    """

    def __init__(self, engine: Engine[Any]) -> None:
        self.engine = engine

    @abstractmethod
    async def _execute(self, entry: Entry) -> Result: ...

    @final
    async def run(self, entry: Entry, timeout: float | None) -> EngineRun:  # noqa: ASYNC109 (expiring kills the engine)
        """Starts the engine, executes `entry` and stops it, all within
        `timeout`.

        A result that arrives in time is kept, even if stopping fails or times
        out.
        """
        now = asyncio.get_running_loop().time()
        until = None if timeout is None else now + timeout

        try:
            async with asyncio.timeout_at(until):
                await self.start()  # Stops itself when it fails.
        except EngineStuckError:
            raise
        except Exception as e:
            raise EngineStartError("Engine failed to start") from e

        deadline = asyncio.timeout_at(until)
        try:
            async with deadline:
                result = await self._execute(entry)
        except BaseException as e:
            await self.stop()
            if isinstance(e, TimeoutError) and deadline.expired():
                raise EngineTimeoutError("Engine timeout triggered") from e
            raise

        try:
            async with asyncio.timeout_at(until):
                await self.stop()
        except EngineStuckError:
            raise
        except Exception as e:
            return EngineRun(result, stop_error=e)
        return EngineRun(result)
