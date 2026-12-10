"""A Chrome DevTools Protocol client: a connection over a transport, with
flat sessions per target."""

from dnetcrawl.protocols.cdp.connection import Connection
from dnetcrawl.protocols.cdp.session import (
    CDPConnectionClosedError,
    CDPError,
    JSONData,
    Session,
    SessionSetup,
)
from dnetcrawl.protocols.cdp.target import TargetInfo, TargetType
from dnetcrawl.protocols.cdp.transport import (
    PipeTransport,
    Transport,
    WebSocketTransport,
)

__all__ = [
    "CDPConnectionClosedError",
    "CDPError",
    "Connection",
    "JSONData",
    "PipeTransport",
    "Session",
    "SessionSetup",
    "TargetInfo",
    "TargetType",
    "Transport",
    "WebSocketTransport",
]
