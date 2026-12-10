import copy
import dataclasses
import uuid

from dnetcrawl.registry import RawConfig


@dataclasses.dataclass
class Entry:
    # What the engine visits, usually a URL.
    content: str
    # TODO: session data.


@dataclasses.dataclass
class Parent:
    """A command that a command derives from."""

    id: str
    entry: Entry
    generator: str | None


def _new_id() -> str:
    return uuid.uuid4().hex


@dataclasses.dataclass
class Command:
    entry: Entry
    # TODO: a sequence of entries, for sequential exploring.

    # The generator that made it; `None` for a seed.
    generator: str | None = None

    # Raw `WorkerConfig` that replaces the worker's. Untrusted: it comes from
    # the queue.
    config: RawConfig = None

    # Higher is visited first. Queues may clamp or ignore it.
    priority: int = 0
    failed_attempts: int = 0

    # Unique; the same for every attempt.
    id: str = dataclasses.field(default_factory=_new_id)
    # The commands it was generated from: the seed first, the parent last.
    parents: list[Parent] = dataclasses.field(default_factory=list)

    @property
    def depth(self) -> int:
        """Number of generator steps from the seed."""
        return len(self.parents)

    @property
    def seed_id(self) -> str:
        """The id of the seed it derives from, or its own for a seed."""
        return self.parents[0].id if self.parents else self.id

    @property
    def parent_id(self) -> str | None:
        return self.parents[-1].id if self.parents else None

    def derive_child(
        self, child_entry: Entry, generator: str, inherit_priority: bool = True
    ) -> "Command":
        return Command(
            child_entry,
            generator,
            # Copied, so a generator can change the child's config.
            copy.deepcopy(self.config),
            priority=self.priority if inherit_priority else 0,
            parents=[
                *self.parents,
                Parent(self.id, self.entry, self.generator),
            ],
        )
