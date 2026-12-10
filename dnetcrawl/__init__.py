"""A plugin-based framework for distributed web crawling. A worker visits
commands from a queue with a browser engine.

Plugins live in `dnetcrawl.engines`, `dnetcrawl.browsers`,
`dnetcrawl.generators`, `dnetcrawl.queues` and `dnetcrawl.stores`; each
exports its base class and registry.

Logs on the `dnetcrawl` logger without configuring output; call
`setup_logging`, or attach `ContextFilter` to your own handlers.
"""

import logging

from dnetcrawl.capability import Capability, CapabilityCarrier, CapabilityError
from dnetcrawl.command import Command, Entry, Parent
from dnetcrawl.file import File
from dnetcrawl.log.context import bind_log_context, log_context
from dnetcrawl.log.formatting import ContextFilter, setup_logging
from dnetcrawl.registry import (
    Configured,
    RawConfig,
    Registry,
    RegistryError,
    load_modules,
)
from dnetcrawl.resource import Resource, ResourceKilledError

# Without a handler of its own, Python prints warnings and errors to stderr.
logging.getLogger("dnetcrawl").addHandler(logging.NullHandler())

__all__ = [
    "Capability",
    "CapabilityCarrier",
    "CapabilityError",
    "Command",
    "Configured",
    "ContextFilter",
    "Entry",
    "File",
    "Parent",
    "RawConfig",
    "Registry",
    "RegistryError",
    "Resource",
    "ResourceKilledError",
    "bind_log_context",
    "load_modules",
    "log_context",
    "setup_logging",
]
