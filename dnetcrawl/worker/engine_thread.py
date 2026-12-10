import asyncio
import threading
from collections.abc import Coroutine
from typing import Any

from dnetcrawl.command import Entry
from dnetcrawl.engines.base import Result
from dnetcrawl.utils.promise import Promise
from dnetcrawl.worker.engine_runner import EngineRunner, EngineStuckError

# Seconds the engine gets for each call left after it was killed.
KILL_GRACE = 30.0


class EngineThread(EngineRunner):
    """Runs the engine in a daemon thread with its own event loop.

    Blocking engine code doesn't block the worker's loop, and a hung engine
    can't keep the process from exiting. A thread can't be interrupted, so a
    cancelled wait kills the engine instead.
    """

    _loop: asyncio.AbstractEventLoop | None = None
    # Still running when the thread is stuck.
    _last_call: asyncio.Future[Any] | None = None

    async def _execute(self, entry: Entry) -> Result:
        return await self._call(self.engine.execute(entry))

    def _kill(self) -> None:
        self.engine.kill()  # Safe from any thread.

    async def _start(self) -> None:
        ready = Promise[asyncio.AbstractEventLoop]()
        threading.Thread(
            target=self._serve, args=(ready,), name="engine", daemon=True
        ).start()
        self._loop = await ready
        await self._call(self.engine.start())

    async def _stop(self) -> None:
        if self._loop is None:
            return  # The thread didn't start.
        try:
            if self._last_call is not None and not self._last_call.done():
                raise EngineStuckError(
                    "Engine kept running after it was killed"
                )
            await self._call(self.engine.stop())
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)

    def _serve(self, ready: Promise[asyncio.AbstractEventLoop]) -> None:
        # Unlike `asyncio.run`, the loop keeps running between calls; closing
        # it cancels the tasks left.
        with asyncio.Runner() as runner:  # noqa: TID251 (the engine's own loop)
            loop = runner.get_loop()
            ready.resolve_threadsafe(loop)
            loop.run_forever()

    async def _call[T](self, coroutine: Coroutine[Any, Any, T]) -> T:
        """Runs `coroutine` in the thread and waits for it.

        A cancelled wait kills the engine; once killed, the call gets
        `KILL_GRACE` seconds.
        """
        assert self._loop is not None, "Not started"
        # The task copies the caller's context, so the log context carries over.
        running = asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        )
        self._last_call = running
        if "killed" in self.lifecycle:
            await self._wait_after_kill(running)
            return running.result()
        try:
            return await asyncio.shield(running)
        except asyncio.CancelledError:
            self.kill()
            await self._wait_after_kill(running)
            raise

    @staticmethod
    async def _wait_after_kill(running: asyncio.Future[Any]) -> None:
        """Waits up to `KILL_GRACE` seconds for `running`, ignoring its
        error."""
        done, _ = await asyncio.wait([running], timeout=KILL_GRACE)
        if not done:
            raise EngineStuckError("Engine kept running after it was killed")
        running.exception()  # Retrieved, so asyncio doesn't log it.
