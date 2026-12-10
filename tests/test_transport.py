"""`PipeTransport`, against a second one playing the browser."""

import asyncio
import contextlib
import os
from collections.abc import AsyncGenerator

import pytest

from dnetcrawl.protocols.cdp import PipeTransport


class Pipes:
    """Two pipes between us and a fake browser, as Chrome's fds 3 and 4."""

    def __init__(self) -> None:
        self.browser_reads, self.to_browser = os.pipe()
        self.from_browser, self.browser_writes = os.pipe()
        self.ours = PipeTransport(self.from_browser, self.to_browser)
        self.browser = PipeTransport(self.browser_reads, self.browser_writes)

    def close(self, *fds: int) -> None:
        for fd in fds:
            with contextlib.suppress(OSError):  # Closed already.
                os.close(fd)


@contextlib.asynccontextmanager
async def pipes() -> AsyncGenerator[Pipes]:
    pipes = Pipes()
    await pipes.ours.open()
    await pipes.browser.open()
    try:
        yield pipes
    finally:
        await pipes.ours.close()
        await pipes.browser.close()
        pipes.close(
            pipes.browser_reads,
            pipes.to_browser,
            pipes.from_browser,
            pipes.browser_writes,
        )


async def close_browser(pipes: Pipes) -> None:
    """Like Chrome exiting: no fd of its pipes is left open."""
    await pipes.browser.close()
    pipes.close(pipes.browser_reads, pipes.browser_writes)


async def read_all(transport: PipeTransport) -> list[bytes]:
    return [message async for message in transport.receive()]


async def send_until_it_fails(transport: PipeTransport) -> None:
    while True:  # Until the transport notices.
        await transport.send("x")
        await asyncio.sleep(0)


async def test_messages_arrive_whole_and_in_order() -> None:
    async with pipes() as p:
        large = "x" * 10_000_000  # Larger than a pipe's buffer.
        for message in ("one", large, "three"):
            await p.ours.send(message)

        received = p.browser.receive()
        assert await anext(received) == b"one"
        assert await anext(received) == large.encode()
        assert await anext(received) == b"three"


async def test_receiving_ends_when_the_browser_closes() -> None:
    async with pipes() as p:
        await p.browser.send("last")
        await close_browser(p)

        assert await read_all(p.ours) == [b"last"]


async def test_message_cut_off_raises() -> None:
    async with pipes() as p:
        os.write(p.browser_writes, b'{"id": 1')
        await close_browser(p)

        with pytest.raises(ConnectionError, match="mid-message"):
            await read_all(p.ours)


async def test_sending_after_the_browser_closed_raises() -> None:
    async with pipes() as p:
        await close_browser(p)

        with pytest.raises(ConnectionError, match="closed"):
            await send_until_it_fails(p.ours)


async def test_closing_leaves_the_fds_open() -> None:
    async with pipes() as p:
        await p.ours.close()

        os.fstat(p.from_browser)
        os.fstat(p.to_browser)
