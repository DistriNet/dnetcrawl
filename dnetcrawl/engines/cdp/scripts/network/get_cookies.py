import dataclasses
import logging
from typing import TypedDict

from dnetcrawl.engines.cdp.script import (
    CDPContext,
    CDPScript,
    CDPScriptError,
    script_registry,
)
from dnetcrawl.protocols.cdp.session import (
    CDPConnectionClosedError,
    CDPError,
    JSONData,
)
from dnetcrawl.registry import Configured
from dnetcrawl.utils.parsing import ParseError, parse_camel_case

log = logging.getLogger(__name__)


class Cookie(TypedDict):
    """CDP's `Network.Cookie`, in snake case."""

    name: str
    value: str
    domain: str
    path: str
    # Seconds since the epoch; -1 for a session cookie.
    expires: float
    size: int
    http_only: bool
    secure: bool
    session: bool
    # "Strict", "Lax" or "None"; None when the cookie doesn't set it.
    same_site: str | None
    priority: str | None
    source_scheme: str | None
    source_port: int | None
    # A partitioned (CHIPS) cookie's `Network.CookiePartitionKey`; its
    # top-level site as a string in older Chrome.
    partition_key: object | None


@dataclasses.dataclass
class GetCookiesConfig:
    # Only the cookies these URLs would get; every cookie of the browser
    # without.
    cookie_urls: list[str] | None = None


@script_registry.register("GetCookies")
class GetCookies(CDPScript[list[Cookie]], Configured[GetCookiesConfig]):
    """The browser's cookies at the end, or at the page's load event when
    they can't be read anymore."""

    async def start(self, context: CDPContext) -> None:
        self.__tab = context.tab
        self.__cookies: list[JSONData] | None = None
        self.__tab.Page.loadEventFired = self.__loaded

    async def stop(self) -> list[Cookie]:
        try:
            self.__cookies = await self.__get_cookies()
        except (CDPError, CDPConnectionClosedError) as e:
            if self.__cookies is None:
                raise CDPScriptError(f"Couldn't get the cookies: {e}") from e
        try:
            return [parse_camel_case(c, Cookie) for c in self.__cookies]
        except ParseError as e:
            raise CDPScriptError(f"Unexpected cookie data: {e}") from e

    def is_finished(self) -> bool:
        return self.__cookies is not None

    async def __loaded(self, _: JSONData) -> None:
        try:
            self.__cookies = await self.__get_cookies()
        except (CDPError, CDPConnectionClosedError) as e:
            log.debug("No cookies at the load event", extra={"error": str(e)})

    async def __get_cookies(self) -> list[JSONData]:
        if self.config.cookie_urls is not None:
            result = await self.__tab.Network.getCookies(
                urls=self.config.cookie_urls
            )
        else:
            # The default browser context's, which the tab is in.
            result = await self.__tab.Storage.getCookies()
        cookies: list[JSONData] = result["cookies"]
        return cookies
