"""Engine that drives a Chromium browser over the DevTools Protocol, and the
scripts it runs during a visit."""

from dnetcrawl.engines.cdp.engine import (
    CDPData,
    CDPEngine,
    CDPEngineOptions,
    NavigationError,
    PageCrashedError,
)
from dnetcrawl.engines.cdp.script import (
    CDPContext,
    CDPScript,
    CDPScriptError,
    script_registry,
)

__all__ = [
    "CDPContext",
    "CDPData",
    "CDPEngine",
    "CDPEngineOptions",
    "CDPScript",
    "CDPScriptError",
    "NavigationError",
    "PageCrashedError",
    "script_registry",
]
