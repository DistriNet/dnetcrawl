"""The wire format of commands in queue messages.

A command is JSON, marked with `COMMAND_HEADER`. A message without that
header is a plain entry, read by an `EntryFormat`.
"""

import dataclasses
import json
import logging

from dnetcrawl.command import Command
from dnetcrawl.queues.base import Message
from dnetcrawl.utils.parsing import parse
from dnetcrawl.worker.entry_format import EntryFormat

log = logging.getLogger(__name__)

# Marks a message whose data is a serialized `Command`; its value is the
# format version. Any change to the data's shape needs a new version.
COMMAND_HEADER = "x-dnetcrawl-command"
COMMAND_FORMAT_VERSION = "2"


class UnreadableMessageError(Exception):
    """A message that isn't a command this worker can read."""


class UnsupportedVersionError(UnreadableMessageError):
    """A command in a format version this worker doesn't read."""


def command_from_message(
    message: Message, entry_format: EntryFormat
) -> Command:
    """The command in `message`; raises `UnreadableMessageError` if this
    worker can't read it."""
    # For logs; the data may not be text.
    shown = message.data.decode(errors="replace")
    log.debug(
        "Reading message",
        extra={
            "data": shown,
            "headers": message.headers,
            "priority": message.priority,
        },
    )
    version = message.headers.get(COMMAND_HEADER)
    if version is not None and version != COMMAND_FORMAT_VERSION:
        raise UnsupportedVersionError(
            f"Unsupported command format version {version!r} (expected "
            f"{COMMAND_FORMAT_VERSION!r}): {shown}"
        )
    try:
        text = message.data.decode()
        if version is None:
            entry = entry_format.read(text)
            return Command(entry, priority=message.priority)
        return parse(json.loads(text), Command)
    # Not text, no entry, not JSON or not a `Command`: all `ValueError`s.
    except ValueError as e:
        raise UnreadableMessageError(f"Unreadable message: {shown}") from e


def command_to_message(command: Command) -> Message:
    return Message(
        data=json.dumps(dataclasses.asdict(command)).encode(),
        headers={COMMAND_HEADER: COMMAND_FORMAT_VERSION},
        priority=command.priority,
    )
