"""How engines can control a browser."""

import dataclasses

from dnetcrawl.capability import Capability


@dataclasses.dataclass(frozen=True)
class ChromiumDebugPort(Capability):
    """The Chrome DevTools Protocol over a debugging port."""

    host: str
    port: int
    # The browser's DevTools websocket.
    ws_url: str


@dataclasses.dataclass(frozen=True)
class ChromiumDebugPipe(Capability):
    """The Chrome DevTools Protocol over a pair of pipes.

    The fds belong to the browser, which closes them when it stops. Unlike a
    websocket, a pipe can't tell where a previous reader stopped: connections
    over it must follow each other, each ending with no command in flight.
    """

    # Where the browser's messages come from.
    read_fd: int
    # Where commands to the browser go.
    write_fd: int
