import dataclasses
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any, Protocol

from dnetcrawl.engines.base import Producer
from dnetcrawl.protocols.cdp.session import Session, SessionSetup
from dnetcrawl.registry import Registry


@dataclasses.dataclass
class CDPContext:
    # The session of the tab the engine opens the page in.
    tab: Session
    url: str
    # Set by the engine.
    _add_setup: Callable[[SessionSetup], None] | None = dataclasses.field(
        default=None, repr=False
    )

    def for_each_session(self, setup: SessionSetup) -> None:
        """Runs `setup` on the tab's session and every session under it
        (cross-site iframes, workers, the service worker, and theirs), and on
        its pages' popups and shared workers (and theirs), each before its
        target runs. Only from `start`.

        The engine already enables Network and Runtime on each session, and
        Page on frames. `session.target` says what a session is, and
        `session.parent` where it is: the browser's session for popups and
        shared workers, with `session.target.opener_id` the page that opened
        a popup. A failing command sent by `setup` fails only its script;
        `setup` raising is like `start` raising.
        """
        if self._add_setup is None:
            raise RuntimeError("Only the engine runs setups")
        self._add_setup(setup)


class CDPScriptError(Exception):
    """The script failed to collect its data. Fails only the script, not the
    engine run."""


class CDPScript[D](Producer[D], ABC):
    """Collects data during one visit. Started before navigating, stopped
    once it is finished or the script timeout passed."""

    @abstractmethod
    async def start(self, context: CDPContext) -> None:
        pass

    @abstractmethod
    async def stop(self) -> D:
        """Its data; raises `CDPScriptError` when it failed."""

    @abstractmethod
    def is_finished(self) -> bool:
        pass


class CDPScriptDecorator(Protocol):
    def __call__[C: type[CDPScript[Any]]](self, cls: C, /) -> C: ...


script_registry = Registry[CDPScript[Any], CDPScriptDecorator](
    CDPScript, "script"
)
