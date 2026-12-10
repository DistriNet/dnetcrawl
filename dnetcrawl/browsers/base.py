import os
from abc import abstractmethod
from typing import Protocol

from dnetcrawl.capability import CapabilityCarrier
from dnetcrawl.registry import Registry
from dnetcrawl.resource import Resource


def default_browser_executable() -> str:
    default = os.getenv("BROWSER_EXECUTABLE")
    if not default:
        raise ValueError(
            "Default browser is requested but not set. Set `BROWSER_EXECUTABLE` environment variable"
        )
    return default


class Browser(Resource, CapabilityCarrier):
    """A browser that engines control through its capabilities."""

    @property
    @abstractmethod
    def failure(self) -> Exception | None:
        """Why the browser stopped working, or `None` while it works."""


class BrowserExitedError(Exception):
    """The browser's process exited."""


class BrowserDecorator(Protocol):
    def __call__[C: type[Browser]](self, cls: C, /) -> C: ...


browser_registry = Registry[Browser, BrowserDecorator](Browser, "browser")
