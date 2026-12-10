import asyncio
import os
import sys
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from typing import IO, Literal

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, ConnectionClosedError


class Transport(ABC):
    """Carries DevTools messages between a `Connection` and a browser."""

    @abstractmethod
    async def open(self) -> None:
        pass

    @abstractmethod
    async def close(self) -> None:
        pass

    @abstractmethod
    async def send(self, message: str) -> None:
        """Raises `ConnectionError` when the browser can't be reached."""

    @abstractmethod
    def receive(self) -> AsyncIterator[str | bytes]:
        """The browser's messages.

        Ends when the browser closes the transport, raises `ConnectionError`
        when it breaks.
        """


class WebSocketTransport(Transport):
    """The browser's DevTools websocket."""

    __ws: ClientConnection | None = None

    def __init__(self, url: str) -> None:
        self.__url = url

    async def open(self) -> None:
        # No size limit: screenshots make messages large.
        self.__ws = await connect(self.__url, max_size=None)

    async def close(self) -> None:
        if self.__ws is not None:
            await self.__ws.close()

    async def send(self, message: str) -> None:
        assert self.__ws, "Not open"
        try:
            await self.__ws.send(message)
        except ConnectionClosed as e:
            raise ConnectionError("The websocket is closed") from e

    async def receive(self) -> AsyncIterator[str | bytes]:
        assert self.__ws, "Not open"
        try:
            async for message in self.__ws:
                yield message
        except ConnectionClosedError as e:
            raise ConnectionError("The websocket broke") from e


class PipeTransport(Transport):
    """Pipes to the browser.

    Each message ends with a NUL byte. Works on copies of the fds, so closing
    it leaves the browser's open.
    """

    __reader: asyncio.StreamReader | None = None
    __read_pipe: asyncio.ReadTransport | None = None
    __write_pipe: asyncio.WriteTransport | None = None

    def __init__(self, read_fd: int, write_fd: int) -> None:
        self.__read_fd = read_fd
        self.__write_fd = write_fd

    async def open(self) -> None:
        loop = asyncio.get_running_loop()
        # No size limit: screenshots make messages large.
        reader = asyncio.StreamReader(limit=sys.maxsize)
        try:
            self.__read_pipe, _ = await loop.connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader),
                _copy(self.__read_fd, "rb"),
            )
            self.__reader = reader
            self.__write_pipe, _ = await loop.connect_write_pipe(
                asyncio.Protocol, _copy(self.__write_fd, "wb")
            )
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        if self.__read_pipe is not None:
            self.__read_pipe.close()
        # Unlike `close`, `abort` fails once the browser closed it.
        if self.__write_pipe is not None and not self.__write_pipe.is_closing():
            # Drops unsent commands, which a hung browser would never read.
            self.__write_pipe.abort()

    async def send(self, message: str) -> None:
        assert self.__write_pipe, "Not open"
        # Closes itself once the browser's end is closed.
        if self.__write_pipe.is_closing():
            raise ConnectionError("The pipe is closed")
        self.__write_pipe.write(message.encode() + b"\0")

    async def receive(self) -> AsyncIterator[bytes]:
        assert self.__reader, "Not open"
        while True:
            try:
                message = await self.__reader.readuntil(b"\0")
            except asyncio.IncompleteReadError as e:
                if e.partial:
                    raise ConnectionError("The pipe closed mid-message") from e
                return
            except OSError as e:
                raise ConnectionError("Reading the pipe failed") from e
            yield message[:-1]


def _copy(fd: int, mode: Literal["rb", "wb"]) -> IO[bytes]:
    return os.fdopen(os.dup(fd), mode, buffering=0)
