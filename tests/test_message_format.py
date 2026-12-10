"""The wire format: commands to and from queue messages."""

import json
from collections.abc import Mapping
from typing import Any

import pytest

from dnetcrawl import Command, Entry, Parent
from dnetcrawl.queues import Message
from dnetcrawl.worker import (
    EntryFormat,
    UnreadableMessageError,
    entry_format_registry,
)
from dnetcrawl.worker.entry_format import RawFormat, TrancoFormat
from dnetcrawl.worker.message_format import (
    COMMAND_HEADER,
    UnsupportedVersionError,
    command_from_message,
    command_to_message,
)


def decode(
    data: str,
    headers: Mapping[str, Any] | None = None,
    priority: int = 0,
    entry_format: EntryFormat | None = None,
) -> Command:
    message = Message(data.encode(), headers or {}, priority)
    return command_from_message(message, entry_format or TrancoFormat())


def round_trip(
    command: Command, entry_format: EntryFormat | None = None
) -> Command:
    message = command_to_message(command)
    return command_from_message(message, entry_format or TrancoFormat())


def seed_and_child() -> Command:
    seed = Command(Entry("a.com"), priority=2, failed_attempts=1, id="seed")
    child = seed.derive_child(Entry("https://a.com"), "UrlGenerator")
    child.id = "child"
    child.failed_attempts = 2
    return child


def test_encoding_is_version_2() -> None:
    # A change here changes the wire format and needs a new version.
    message = command_to_message(seed_and_child())

    assert message.data.decode() == (
        '{"entry": {"content": "https://a.com"}, "generator": "UrlGenerator", '
        '"config": null, "priority": 2, "failed_attempts": 2, "id": "child", '
        '"parents": [{"id": "seed", "entry": {"content": "a.com"}, '
        '"generator": null}]}'
    )
    assert message.headers == {COMMAND_HEADER: "2"}
    assert message.priority == 2


@pytest.mark.parametrize("entry_format", [TrancoFormat(), RawFormat()])
def test_command_round_trips(entry_format: EntryFormat) -> None:
    # The entry format only reads plain messages.
    command = seed_and_child()
    command.config = {"engine": "cdp", "engine_config": {"browser": "x"}}

    assert round_trip(command, entry_format) == command


def test_message_priority_is_the_commands() -> None:
    # The queue clamps it to the priorities it supports.
    command = Command(Entry("a.com"), priority=9)

    assert command_to_message(command).priority == 9


def test_all_parents_are_sent() -> None:
    seed = command = Command(Entry("0"))
    for i in range(1, 50):
        command = command.derive_child(Entry(str(i)), f"g{i}")

    decoded = round_trip(command)

    assert decoded == command
    assert decoded.depth == 49
    assert decoded.seed_id == seed.id
    assert decoded.parents[0] == Parent(seed.id, Entry("0"), None)
    assert decoded.parents[-1].entry == Entry("48")
    assert decoded.parents[-1].generator == "g48"


@pytest.mark.parametrize(
    ("data", "content"),
    [
        ("google.com", "google.com"),
        ("9,google.com", "google.com"),
        # Without surrounding whitespace.
        ("9, google.com\n", "google.com"),
        (" google.com ", "google.com"),
        ("https://a.com/x,y", "y"),
        # Only the header makes a message a command.
        ('{"entry": {"content": "a"}, "generator": "g"}', '"generator": "g"}'),
    ],
)
def test_tranco_format_reads_rank_lines(data: str, content: str) -> None:
    command = decode(data, priority=3, entry_format=TrancoFormat())

    # A seed gets a new id.
    assert command == Command(Entry(content), priority=3, id=command.id)


@pytest.mark.parametrize(
    ("data", "content"),
    [
        ("google.com", "google.com"),
        ("9,google.com", "9,google.com"),
        ("https://a.com/x,y", "https://a.com/x,y"),
        ('{"entry": "a"}', '{"entry": "a"}'),
        # Without surrounding whitespace.
        (" https://a.com/x,y\n", "https://a.com/x,y"),
    ],
)
def test_raw_format_reads_the_whole_text(data: str, content: str) -> None:
    command = decode(data, priority=3, entry_format=RawFormat())

    assert command == Command(Entry(content), priority=3, id=command.id)


def test_entry_formats_are_registered() -> None:
    assert isinstance(entry_format_registry.create("tranco"), TrancoFormat)
    assert isinstance(entry_format_registry.create("raw"), RawFormat)


class RejectingFormat(EntryFormat):
    def read(self, text: str) -> Entry:
        raise ValueError(f"not an entry: {text}")


def test_text_without_entry_is_unreadable() -> None:
    with pytest.raises(UnreadableMessageError, match="Unreadable message"):
        decode("a.com", entry_format=RejectingFormat())


# "True" marked commands before the header held a version.
@pytest.mark.parametrize("version", ["True", "1", "3", "", 2])
def test_unsupported_version_is_unreadable(version: Any) -> None:
    data = command_to_message(Command(Entry("a.com"))).data.decode()

    with pytest.raises(UnsupportedVersionError, match="version"):
        decode(data, {COMMAND_HEADER: version})


@pytest.mark.parametrize(
    "data",
    [
        "a.com",  # Not JSON.
        '{"entry": 5}',
        '{"entry": {"content": "a.com"}, "extra": 1}',
        json.dumps({"entry": {"content": "a.com"}, "failed_attempts": "1"}),
    ],
)
def test_invalid_command_is_unreadable(data: str) -> None:
    with pytest.raises(UnreadableMessageError, match="Unreadable message"):
        decode(data, {COMMAND_HEADER: "2"})
