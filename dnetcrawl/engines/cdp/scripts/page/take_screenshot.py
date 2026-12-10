import base64
import dataclasses
import logging
from typing import Literal, TypedDict

from dnetcrawl.engines.cdp.script import (
    CDPContext,
    CDPScript,
    CDPScriptError,
    script_registry,
)
from dnetcrawl.file import File
from dnetcrawl.protocols.cdp.session import (
    CDPConnectionClosedError,
    CDPError,
    JSONData,
)
from dnetcrawl.registry import Configured

log = logging.getLogger(__name__)

type Kind = Literal["viewport", "full_page"]


class Screenshots(TypedDict):
    # What the window shows; None when not wanted or it failed.
    viewport: File | None
    # The whole page, also what is scrolled out of view.
    full_page: File | None


@dataclasses.dataclass
class TakeScreenshotConfig:
    viewport: bool = True
    full_page: bool = False
    format: Literal["png", "jpeg", "webp"] = "png"
    # 0 to 100, for "jpeg" and "webp"; Chrome's default without.
    quality: int | None = None

    def __post_init__(self) -> None:
        if not (self.viewport or self.full_page):
            raise ValueError("Set viewport, full_page or both")
        if self.quality is not None:
            if self.format == "png":
                raise ValueError("A png has no quality")
            if not 0 <= self.quality <= 100:
                raise ValueError("quality must be between 0 and 100")


@script_registry.register("TakeScreenshot")
class TakeScreenshot(CDPScript[Screenshots], Configured[TakeScreenshotConfig]):
    """Screenshots of the tab at its load event; at the end without one."""

    async def start(self, context: CDPContext) -> None:
        self.__tab = context.tab
        self.__files: dict[Kind, File] = {}
        self.__error: str | None = None
        self.__kinds: list[Kind] = []
        if self.config.viewport:
            self.__kinds.append("viewport")
        if self.config.full_page:
            self.__kinds.append("full_page")
        self.__tab.Page.loadEventFired = self.__loaded

    async def stop(self) -> Screenshots:
        await self.__take()
        # With one of two, the failed one is None.
        if not self.__files:
            raise CDPScriptError(self.__error or "No screenshot")
        return {
            "viewport": self.__files.get("viewport"),
            "full_page": self.__files.get("full_page"),
        }

    def is_finished(self) -> bool:
        return all(kind in self.__files for kind in self.__kinds)

    async def __loaded(self, _: JSONData) -> None:
        await self.__take()

    async def __take(self) -> None:
        """Takes the wanted screenshots it doesn't have yet."""
        for kind in self.__kinds:
            if kind in self.__files:
                continue
            try:
                data = await self.__capture(kind == "full_page")
            except (CDPError, CDPConnectionClosedError) as e:
                self.__error = f"Couldn't take the {kind} screenshot: {e}"
                log.debug("No screenshot", extra={"error": self.__error})
                continue
            name = f"screenshot-{kind.replace('_', '-')}.{self.config.format}"
            self.__files[kind] = File(name, content=data)

    async def __capture(self, full_page: bool) -> bytes:
        params: JSONData = {"format": self.config.format}
        if self.config.quality is not None:
            params["quality"] = self.config.quality
        if full_page:
            metrics = await self.__tab.Page.getLayoutMetrics()
            # Older Chrome lacks it, and has `contentSize` in CSS pixels.
            size = metrics.get("cssContentSize") or metrics["contentSize"]
            params["clip"] = {
                "x": 0,
                "y": 0,
                "width": size["width"],
                "height": size["height"],
                "scale": 1,
            }
            params["captureBeyondViewport"] = True
        result = await self.__tab.Page.captureScreenshot(**params)
        return base64.b64decode(result["data"])
