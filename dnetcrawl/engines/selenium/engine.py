import asyncio
import dataclasses
from typing import TypedDict

from dnetcrawl.utils.extras import MissingExtraError

try:
    from selenium import webdriver
except ImportError as e:
    raise MissingExtraError(__name__, "selenium") from e

from dnetcrawl.browsers.base import Browser, browser_registry
from dnetcrawl.browsers.capability import ChromiumDebugPort
from dnetcrawl.command import Entry
from dnetcrawl.engines.base import Engine, Output, Result, engine_registry
from dnetcrawl.registry import Configured, RawConfig


@dataclasses.dataclass
class SeleniumEngineOptions:
    browser: str
    browser_options: RawConfig
    page_load_wait: int = 15


class SeleniumData(TypedDict):
    # The page's HTML.
    source: str


@engine_registry.register("selenium")
class SeleniumEngine(Engine[SeleniumData], Configured[SeleniumEngineOptions]):
    browser: Browser  # Created on start.
    _driver: webdriver.Remote | None = None

    async def _start(self) -> None:
        self.browser = browser_registry.create(
            self.config.browser, self.config.browser_options
        )
        await self.start_child(self.browser)

        port = self.browser.capability(ChromiumDebugPort)
        options = webdriver.ChromeOptions()
        options.add_experimental_option(
            "debuggerAddress", f"{port.host}:{port.port}"
        )
        self._driver = webdriver.Chrome(options=options)

    async def _stop(self) -> None:
        if self._driver:
            self._driver.quit()

    async def execute(self, entry: Entry) -> Result:
        assert self._driver

        self._driver.get(entry.content)

        await asyncio.sleep(self.config.page_load_wait)

        data: SeleniumData = {"source": self._driver.page_source}
        return Result(Output(type(self), data))
