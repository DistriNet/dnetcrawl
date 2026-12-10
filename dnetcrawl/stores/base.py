import dataclasses
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping

from dnetcrawl.command import Command
from dnetcrawl.engines.base import Result
from dnetcrawl.file import File


@dataclasses.dataclass(frozen=True)
class Record:
    """What the worker stores of an engine run."""

    command: Command
    # None when the command failed.
    result: Result | None
    # Why the command failed, after its last attempt.
    error: str | None = None

    def document(self) -> dict[str, object]:
        """As stores keep it, with `error` only when it failed."""
        document: dict[str, object] = {
            "command": self.command,
            "result": self.result,
        }
        if self.error is not None:
            document["error"] = self.error
        return document


def to_document(
    value: object, reference: Callable[[File], object] = File.reference
) -> tuple[object, dict[str, File]]:
    """`value` as JSON data, with each `File` as its `reference`; and those
    files by hash, for the store to keep apart."""
    files: dict[str, File] = {}

    def convert(value: object) -> object:
        match value:
            case None | bool() | int() | float() | str():
                return value
            case File():
                files[value.hash()] = value
                return reference(value)
            case Result():
                return convert(value.document())
            case Mapping():
                return {str(k): convert(v) for k, v in value.items()}
            case list() | tuple():
                return [convert(v) for v in value]
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            return {
                field.name: convert(getattr(value, field.name))
                for field in dataclasses.fields(value)
            }
        raise TypeError(f"Can't store a {type(value).__name__}: {value!r}")

    return convert(value), files


class Store(ABC):
    """Keeps records of engine runs, and the files they hold."""

    @abstractmethod
    async def store(self, record: Record) -> None:
        pass
