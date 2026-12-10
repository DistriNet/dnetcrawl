import dataclasses

from dnetcrawl.command import Command, Entry
from dnetcrawl.generators.base import SeedGenerator, seed_generator_registry
from dnetcrawl.registry import Configured


@dataclasses.dataclass
class UrlGeneratorConfig:
    protocols: list[str] = dataclasses.field(default_factory=list)
    prefixes: list[str] = dataclasses.field(default_factory=list)
    suffixes: list[str] = dataclasses.field(default_factory=list)


@seed_generator_registry.register("UrlGenerator")
class UrlGenerator(SeedGenerator, Configured[UrlGeneratorConfig]):
    def generate(self, command: Command) -> list[Command]:
        assert command.generator is None, (
            "Seed generator ran on a derived command"
        )

        def split_protocol(url: str) -> tuple[str | None, str]:
            split = url.split("://", 1)
            if len(split) == 1:
                return (None, url)
            # A dot means no protocol, as in `example.com://page.html`.
            if "." in split[0]:
                return (None, url)
            return (split[0], split[1])

        seed_protocol, address = split_protocol(command.entry.content)

        new_commands = []
        for protocol in self.config.protocols or [seed_protocol or ""]:
            for prefix in self.config.prefixes or [""]:
                for suffix in self.config.suffixes or [""]:
                    new_url = f"{protocol}://{prefix}{address}{suffix}"
                    new_command = command.derive_child(
                        Entry(new_url), "UrlGenerator"
                    )

                    new_command.priority += 1
                    new_commands.append(new_command)
        return new_commands
