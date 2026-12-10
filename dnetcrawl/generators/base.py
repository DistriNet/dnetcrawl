from abc import ABC, abstractmethod
from typing import Protocol

from dnetcrawl.command import Command
from dnetcrawl.engines.base import Result
from dnetcrawl.registry import Registry


class SeedGenerator(ABC):
    """Replaces a seed command with derived commands, before visiting."""

    @abstractmethod
    def generate(self, command: Command) -> list[Command]:
        pass


class SeedGeneratorDecorator(Protocol):
    def __call__[C: type[SeedGenerator]](self, cls: C, /) -> C: ...


seed_generator_registry = Registry[SeedGenerator, SeedGeneratorDecorator](
    SeedGenerator, "seed generator"
)


class Generator(ABC):
    """New commands from a visit's result."""

    @abstractmethod
    def generate(self, command: Command, result: Result) -> list[Command]:
        pass


class GeneratorDecorator(Protocol):
    def __call__[C: type[Generator]](self, cls: C, /) -> C: ...


generator_registry = Registry[Generator, GeneratorDecorator](
    Generator, "generator"
)
