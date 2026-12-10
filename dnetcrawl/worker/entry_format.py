from abc import ABC, abstractmethod
from typing import Protocol

from dnetcrawl.command import Entry
from dnetcrawl.registry import Registry


class EntryFormat(ABC):
    """Reads the text of a plain message (one without `COMMAND_HEADER`)."""

    @abstractmethod
    def read(self, text: str) -> Entry:
        """The entry in `text`; raises `ValueError` if it has none."""


class EntryFormatDecorator(Protocol):
    def __call__[C: type[EntryFormat]](self, cls: C, /) -> C: ...


entry_format_registry = Registry[EntryFormat, EntryFormatDecorator](
    EntryFormat, "entry format"
)


@entry_format_registry.register("tranco")
class TrancoFormat(EntryFormat):
    """A `rank,domain` line: the part after the first comma, or the whole
    text without one."""

    def read(self, text: str) -> Entry:
        return Entry(text.split(",", 1)[-1].strip())


@entry_format_registry.register("raw")
class RawFormat(EntryFormat):
    """The whole text, for entries that contain commas."""

    def read(self, text: str) -> Entry:
        return Entry(text.strip())
