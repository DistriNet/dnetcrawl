import contextlib
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping
from types import TracebackType
from typing import Literal, NotRequired, Self, TypedDict, final

log = logging.getLogger(__name__)

# What happened to a resource: `starting`, then `started` or `start_failed`;
# `stopping`, then `stopped` or `stop_failed`. `killed` can come between any.
type Step = Literal[
    "starting",
    "started",
    "start_failed",
    "killed",
    "stopping",
    "stopped",
    "stop_failed",
]


class LifecycleTree(TypedDict):
    resource: str
    # Ms since the root of the tree started.
    lifecycle: dict[Step, int]
    children: NotRequired[list["LifecycleTree"]]


class ResourceKilledError(Exception):
    """The resource was killed while it was starting."""


class Resource(ABC):
    """Something that must reliably be cleaned up.

    Started once with `async with`. Once started, it is always stopped, also
    when the start failed halfway. Child resources started with `start_child` are
    stopped and killed together with it, in reverse order of starting.

    `kill` is the only method that may be called from another thread. It never
    blocks and doesn't clean up; `stop` still does that afterwards.
    """

    # Immutable: an instance replaces these class defaults on assignment.
    __children: tuple["Resource", ...] = ()
    # Only the thread that starts and stops it adds to these.
    __steps: tuple[tuple[Step, float], ...] = ()
    # Kept apart: `kill` may run in another thread.
    __killed_at: float | None = None

    @abstractmethod
    async def _start(self) -> None:
        pass

    # Must cope with a start that failed halfway, and with a kill.
    async def _stop(self) -> None:  # noqa: B027 (optional hook)
        pass

    # Must not block, and be safe to call from any thread and more than once.
    def _kill(self) -> None:  # noqa: B027 (optional hook)
        pass

    @final
    async def start(self) -> None:
        if self.__state is not None:
            raise RuntimeError(f"{self.__name} was already started.")
        starting = self.__record("starting")
        try:
            self.__raise_if_killed()
            await self._start()
            # A kill during `_start` misses what `_start` created after it.
            self.__raise_if_killed()
        except BaseException:
            failed = self.__record("start_failed")
            # Its error is the caller's to report.
            self.__log("Resource failed to start", failed - starting)
            await self.stop()
            raise
        started = self.__record("started")
        self.__log("Resource started", started - starting)

    @final
    async def stop(self) -> None:
        if self.__state not in ("starting", "started", "start_failed"):
            return
        stopping = self.__record("stopping")
        try:
            # Its own `_stop` runs first; the children stop when the stack
            # closes, last started first. A failing stop doesn't skip the rest.
            async with contextlib.AsyncExitStack() as stack:
                for child in self.__children:
                    stack.push_async_callback(child.stop)
                await self._stop()
        except BaseException:
            failed = self.__record("stop_failed")
            self.__log("Resource failed to stop", failed - stopping)
            raise
        stopped = self.__record("stopped")
        self.__log("Resource stopped", stopped - stopping)

    @final
    def kill(self) -> None:
        if self.__killed_at is None:
            self.__killed_at = time.monotonic()
            log.debug("Resource killed", extra={"resource": self.__name})
        with contextlib.ExitStack() as stack:
            for child in self.__children:
                stack.callback(child.kill)
            self._kill()

    @final
    async def start_child[R: Resource](self, child: R) -> R:
        """Starts `child` as part of this resource."""
        if self.__state not in ("starting", "started"):
            raise RuntimeError(f"{self.__name} is not starting or started.")
        self.__raise_if_killed()
        # Added before starting, so a kill reaches it while it starts.
        self.__children = (*self.__children, child)
        await child.start()
        self.__raise_if_killed()
        return child

    @property
    def lifecycle(self) -> Mapping[Step, float]:
        """When each step happened (`time.monotonic()`), in order.

        Where `killed` is tells what it was doing then.
        """
        steps = list(self.__steps)
        if self.__killed_at is not None:
            steps.append(("killed", self.__killed_at))
        return dict(sorted(steps, key=lambda step: step[1]))

    def lifecycle_tree(self) -> LifecycleTree:
        """Its `lifecycle` and its children's, in ms since it started."""
        return self.__tree(next(iter(self.lifecycle.values()), 0.0))

    def __tree(self, since: float) -> LifecycleTree:
        tree: LifecycleTree = {
            "resource": self.__name,
            "lifecycle": {
                step: _ms(at - since) for step, at in self.lifecycle.items()
            },
        }
        if self.__children:
            tree["children"] = [
                child.__tree(since)  # noqa: SLF001 (same class)
                for child in self.__children
            ]
        return tree

    def __raise_if_killed(self) -> None:
        if self.__killed_at is not None:
            self.kill()  # Again, to reach what was created since.
            raise ResourceKilledError(f"{self.__name} was killed.")

    def __record(self, step: Step) -> float:
        """Records `step` now; returns when."""
        at = time.monotonic()
        self.__steps = (*self.__steps, (step, at))
        return at

    def __log(self, message: str, seconds: float) -> None:
        log.debug(
            message,
            extra={"resource": self.__name, "duration_ms": _ms(seconds)},
        )

    @property
    def __state(self) -> Step | None:
        """Its last step apart from `killed`; `None` before it starts."""
        return self.__steps[-1][0] if self.__steps else None

    @property
    def __name(self) -> str:
        return type(self).__name__

    @final
    async def __aenter__(self) -> Self:
        await self.start()
        return self

    @final
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.stop()


def _ms(seconds: float) -> int:
    return round(seconds * 1000)
