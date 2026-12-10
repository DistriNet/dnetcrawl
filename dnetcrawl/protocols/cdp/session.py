import functools
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from typing import TYPE_CHECKING, Any

from dnetcrawl.protocols.cdp.target import TargetInfo
from dnetcrawl.utils.promise import Promise

if TYPE_CHECKING:
    from dnetcrawl.protocols.cdp.connection import Connection

type JSONData = dict[str, Any]
type EventCallback = Callable[[JSONData], Coroutine[Any, Any, None]]


class CDPError(Exception):
    """The browser answered a command with an error."""


class CDPConnectionClosedError(Exception):
    """The connection closed before a command got its response."""


class Session:
    """A session on a target of a `Connection`.

    Commands and events are reachable as attributes, e.g.
    `await session.Page.navigate(url=url)` and
    `session.Page.loadEventFired = callback`.
    """

    def __init__(
        self,
        connection: "Connection",
        session_id: str,
        target: TargetInfo,
        parent: "Session | None" = None,
    ) -> None:
        # Empty for the browser itself.
        self.id = session_id
        # Kept up to date as the target changes.
        self.target = target
        # The session it was attached through; `None` for the browser.
        self.parent = parent
        # Kept up to date by the connection.
        self.children: list[Session] = []
        # Set once the browser detached it.
        self.detached = False
        self.__connection = connection
        self.__callbacks: dict[str, list[tuple[str, EventCallback]]] = {}

    def send(self, method: str, **params: Any) -> Promise[JSONData]:
        """See `Connection.send`."""
        return self.__connection.send(method, params, self.id)

    def on(self, event: str, callback: EventCallback) -> None:
        name = f"{event}:{getattr(callback, '__qualname__', callback)}"
        self.__callbacks.setdefault(event, []).append((name, callback))

    def callbacks(self, event: str) -> list[tuple[str, EventCallback]]:
        return self.__callbacks.get(event, [])

    def __getattr__(self, domain: str) -> "Domain":
        # Domains are capitalized; other names are missing attributes.
        if not domain[:1].isupper():
            raise AttributeError(domain)
        return Domain(self, domain)


class Domain:
    """A DevTools domain of a `Session`."""

    _session: Session
    _name: str

    def __init__(self, session: Session, name: str) -> None:
        # `__setattr__` registers event callbacks instead.
        object.__setattr__(self, "_session", session)
        object.__setattr__(self, "_name", name)

    def __getattr__(self, command: str) -> Callable[..., Promise[JSONData]]:
        # Commands start lowercase; other names are missing attributes.
        if not command[:1].islower():
            raise AttributeError(command)
        return functools.partial(self._session.send, f"{self._name}.{command}")

    def __setattr__(self, event: str, callback: EventCallback) -> None:
        self._session.on(f"{self._name}.{event}", callback)


type SessionSetup = Callable[[Session], Iterable[Awaitable[object]] | None]
"""Sets up a session: registers its event callbacks, and yields the commands
it sends, e.g. `yield session.Network.enable()`.

The commands are sent before the session's target runs, and awaited after: a
paused service worker only answers once it runs. So a setup never awaits.
"""
