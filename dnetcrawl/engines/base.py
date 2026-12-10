import dataclasses
import typing
from abc import abstractmethod
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from types import MappingProxyType
from typing import Any, Protocol, TypedDict, cast

from dnetcrawl.command import Entry
from dnetcrawl.file import File, FileReference
from dnetcrawl.registry import Registry
from dnetcrawl.resource import Resource
from dnetcrawl.utils.generics import type_arguments
from dnetcrawl.utils.parsing import ParseError, converter, parse


class Producer[D]:
    """Adds an output with data `D` to a result, which finds it by this
    class."""


class ResultError(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class Output[D]:
    """What one producer collected in an engine run."""

    producer: type[Producer[D]]
    # None when it failed.
    data: D | None = None
    error: str | None = None
    # False when a timeout cut it off: `data` may be partial.
    finished: bool = True


# Keys in `Result.document()`.
_ENGINE = "engine"
_SCRIPT = "script:"


class Result:
    """What an engine run collected: the engine's own output, and one per
    script by name."""

    def __init__(
        self, engine: Output[Any], scripts: Mapping[str, Output[Any]] = {}
    ) -> None:
        self.engine = engine
        self.scripts: Mapping[str, Output[Any]] = MappingProxyType(
            dict(scripts)
        )

    def get[D](self, producer: type[Producer[D]]) -> Output[D] | None:
        """The output of `producer` (or a subclass); None when none ran."""
        found = {
            key: output
            for key, output in self.__outputs().items()
            if issubclass(output.producer, producer)
        }
        if len(found) > 1:
            raise ResultError(
                f"{len(found)} outputs of {producer.__name__}, expected 1: "
                f"{', '.join(found)}"
            )
        # An output's producer gives the type of its data.
        return cast("Output[D] | None", next(iter(found.values()), None))

    def document(self) -> dict[str, object]:
        """As stores keep it: `engine`, and `script:<name>` per script, each
        as `{data, error, finished}`."""
        return {
            key: {
                "data": output.data,
                "error": output.error,
                "finished": output.finished,
            }
            for key, output in self.__outputs().items()
        }

    @classmethod
    def parse(
        cls,
        document: Mapping[str, Any],
        engine: type[Producer[Any]],
        script_producer: Callable[[str], type[Producer[Any]]],
        read_file: Callable[[FileReference], File] | None = None,
    ) -> "Result":
        """Parses a `document()` as a store kept it.

        `engine` produced the engine output, `script_producer` gives a script's
        producer by name, and `read_file` gives a file by its reference. Raises
        `ResultError` when the document doesn't match them.
        """
        token = _read_file.set(read_file or _no_file)
        try:
            outputs = dict(document)
            if _ENGINE not in outputs:
                raise ResultError(f"No output '{_ENGINE}'")
            engine_output = _parse_output(engine, outputs.pop(_ENGINE))
            scripts = {}
            for key, output in outputs.items():
                if not key.startswith(_SCRIPT):
                    raise ResultError(f"Unknown output '{key}'")
                name = key.removeprefix(_SCRIPT)
                scripts[name] = _parse_output(script_producer(name), output)
            return cls(engine_output, scripts)
        except ParseError as e:
            raise ResultError(f"Invalid result document: {e}") from e
        finally:
            _read_file.reset(token)

    def __outputs(self) -> dict[str, Output[Any]]:
        """Every output, by its key in `document()`."""
        scripts = {_SCRIPT + n: output for n, output in self.scripts.items()}
        return {_ENGINE: self.engine, **scripts}


class _OutputDocument[D](TypedDict):
    data: D | None
    error: str | None
    finished: bool


def _parse_output(
    producer: type[Producer[Any]], document: object
) -> Output[Any]:
    [data] = type_arguments(producer, Producer) or (Any,)
    # `Any` when the producer leaves `D` open.
    if isinstance(data, typing.TypeVar):
        data = Any
    # `_OutputDocument[data]`; type checkers can't take a runtime type.
    shape: type[_OutputDocument[Any]] = cast("Any", _OutputDocument)[data]
    parsed = parse(document, shape)
    return Output(producer, parsed["data"], parsed["error"], parsed["finished"])


def _no_file(reference: FileReference) -> File:
    raise ResultError(f"No `read_file` to read the file {reference['name']}")


# Gives a file of the document `Result.parse` is parsing.
_read_file: ContextVar[Callable[[FileReference], File]] = ContextVar(
    "_read_file", default=_no_file
)
converter.register_structure_hook(
    File, lambda value, _: _read_file.get()(parse(value, FileReference))
)


class PageError(Exception):
    """The page failed, not the engine."""


class Engine[E](Resource, Producer[E]):
    """Visits one entry, usually by driving a browser.

    Its result holds its own output, with data `E`, beside those of its
    scripts. Used as `async with engine: await engine.execute(entry)`.
    """

    @abstractmethod
    async def execute(self, entry: Entry) -> Result:
        pass

    @classmethod
    def parse_result(
        cls,
        document: Mapping[str, Any],
        read_file: Callable[[FileReference], File] | None = None,
    ) -> Result:
        """Parses a result of this engine as a store kept it, see
        `Result.parse`."""
        return Result.parse(document, cls, cls._script_producer, read_file)

    @classmethod
    def _script_producer(cls, name: str) -> type[Producer[Any]]:
        """The producer class of the script `name`."""
        raise ResultError(f"'{cls.__name__}' runs no script '{name}'")


class EngineDecorator(Protocol):
    def __call__[C: type[Engine[Any]]](self, cls: C, /) -> C: ...


engine_registry = Registry[Engine[Any], EngineDecorator](Engine, "engine")
