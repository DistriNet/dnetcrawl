import dataclasses

from dnetcrawl.registry import RawConfig


@dataclasses.dataclass
class WorkerConfig:
    engine: str
    engine_config: RawConfig
    # Seconds for starting, executing and stopping the engine.
    engine_timeout: float | None = None
    # Visits of a command before it is stored as failed.
    max_attempts: int = 3

    # The `EntryFormat` for plain messages. Ignored in a command's config.
    entry_format: str = "tranco"
    # A command's own config may replace this one. Ignored in a command's
    # config.
    allow_command_config: bool = False

    # `SeedGenerator`s for commands without a generator. Their commands replace
    # it; if they generate none, it is visited itself.
    seed_generators: dict[str, RawConfig] = dataclasses.field(
        default_factory=dict
    )
    # `Generator`s, run on the result of each visit.
    generators: dict[str, RawConfig] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
