"""Browsers that engines control through their capabilities."""

from dnetcrawl.browsers.base import (
    Browser,
    BrowserExitedError,
    browser_registry,
    default_browser_executable,
)

__all__ = [
    "Browser",
    "BrowserExitedError",
    "browser_registry",
    "default_browser_executable",
]
