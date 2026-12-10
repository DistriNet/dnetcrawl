"""A real Chrome for tests, from the `chrome_binary` fixture."""

import asyncio
import contextlib
from collections.abc import AsyncGenerator
from typing import Any

from dnetcrawl.browsers.capability import ChromiumDebugPipe
from dnetcrawl.browsers.chrome import ChromeBrowser, ChromeOptions
from dnetcrawl.protocols.cdp import Connection, PipeTransport, Session


@contextlib.asynccontextmanager
async def real_chrome(
    binary: str, **options: Any
) -> AsyncGenerator[Connection]:
    """A connection to a real, headless Chrome."""
    browser = ChromeBrowser(
        ChromeOptions(
            binary_location=binary,
            debug_transport="pipe",
            headless=True,
            **options,
        )
    )
    async with browser:
        pipe = browser.capability(ChromiumDebugPipe)
        async with Connection(PipeTransport(pipe.read_fd, pipe.write_fd)) as c:
            yield c


async def navigate_and_wait(page: Session, url: str) -> None:
    loaded = asyncio.Event()

    async def on_load(_: dict[str, Any]) -> None:
        loaded.set()

    page.Page.loadEventFired = on_load
    await page.Page.enable()
    await page.Page.navigate(url=url)
    async with asyncio.timeout(15):
        await loaded.wait()
