"""`Resource`: the start/stop/kill lifecycle of a resource and its children."""

import asyncio
import dataclasses
import threading
from abc import abstractmethod

import pytest

from dnetcrawl import Registry, Resource, ResourceKilledError


class Leaf(Resource):
    """Records its lifecycle in `log`; fails or blocks on request."""

    def __init__(
        self,
        name: str,
        log: list[str],
        fail_start: bool = False,
        fail_stop: bool = False,
        start_gate: asyncio.Event | None = None,
    ) -> None:
        super().__init__()
        self.name = name
        self.log = log
        self.fail_start = fail_start
        self.fail_stop = fail_stop
        self.start_gate = start_gate
        self.created = False

    async def _start(self) -> None:
        if self.start_gate:
            await self.start_gate.wait()
        if self.fail_start:
            raise RuntimeError(f"{self.name} failed to start")
        self.created = True
        self.log.append(f"start {self.name}")

    async def _stop(self) -> None:
        self.log.append(f"stop {self.name}")
        if self.fail_stop:
            raise RuntimeError(f"{self.name} failed to stop")

    def _kill(self) -> None:
        self.log.append(f"kill {self.name} (created={self.created})")


class Parent(Resource):
    """Manages its children in order, optionally after waiting for a gate."""

    def __init__(
        self,
        log: list[str],
        children: list[Leaf],
        start_gate: asyncio.Event | None = None,
    ) -> None:
        super().__init__()
        self.log = log
        self.children = children
        self.start_gate = start_gate

    async def _start(self) -> None:
        if self.start_gate:
            await self.start_gate.wait()
        for child in self.children:
            await self.start_child(child)

    async def _stop(self) -> None:
        self.log.append("stop parent")


def make_parent(*names: str) -> tuple[Parent, list[str]]:
    log: list[str] = []
    return Parent(log, [Leaf(name, log) for name in names]), log


async def test_stops_itself_first_then_children_last_started_first() -> None:
    parent, log = make_parent("a", "b")

    async with parent:
        assert log == ["start a", "start b"]

    assert log == ["start a", "start b", "stop parent", "stop b", "stop a"]


async def test_failed_start_stops_what_was_started() -> None:
    log: list[str] = []
    parent = Parent(log, [Leaf("a", log), Leaf("b", log, fail_start=True)])

    with pytest.raises(RuntimeError, match="b failed to start"):
        async with parent:
            pytest.fail("body never runs")

    # `b` is stopped too: its `_stop` must cope with a partial start.
    assert log == ["start a", "stop b", "stop parent", "stop a"]


async def test_failing_stop_does_not_skip_the_rest() -> None:
    log: list[str] = []
    parent = Parent(log, [Leaf("a", log), Leaf("b", log, fail_stop=True)])

    with pytest.raises(RuntimeError, match="b failed to stop"):
        async with parent:
            pass

    assert log == ["start a", "start b", "stop parent", "stop b", "stop a"]


async def test_stop_runs_once() -> None:
    parent, log = make_parent("a")

    async with parent:
        await parent.stop()

    assert log == ["start a", "stop parent", "stop a"]


async def test_starts_only_once() -> None:
    parent, _ = make_parent("a")

    async with parent:
        with pytest.raises(RuntimeError, match="already started"):
            await parent.start()


async def test_kill_reaches_children_from_another_thread() -> None:
    parent, log = make_parent("a", "b")

    async with parent:
        thread = threading.Thread(target=parent.kill)
        thread.start()
        thread.join()

        assert log[2:] == ["kill b (created=True)", "kill a (created=True)"]

    # The kill skipped no cleanup.
    assert log[4:] == ["stop parent", "stop b", "stop a"]


async def test_kill_while_child_starts_kills_what_it_creates() -> None:
    # A real kill can come before the child's process exists; the child must
    # still be killed once it does.
    log: list[str] = []
    gate = asyncio.Event()
    parent = Parent(log, [Leaf("a", log, start_gate=gate), Leaf("b", log)])

    async def start_parent() -> None:
        async with parent:
            pytest.fail("body never runs")

    async def kill_during_start() -> None:
        await asyncio.sleep(0)  # Let `a` start and wait at its gate.
        parent.kill()
        gate.set()

    with pytest.raises(ResourceKilledError):
        await asyncio.gather(start_parent(), kill_during_start())

    assert log == [
        "kill a (created=False)",  # The kill itself, before `a` existed.
        "start a",
        "kill a (created=True)",  # Killed again once it was created.
        "stop a",
        "stop parent",
    ]  # `b` was never started.


async def test_kill_before_child_is_managed_skips_it() -> None:
    log: list[str] = []
    gate = asyncio.Event()
    parent = Parent(log, [Leaf("a", log)], start_gate=gate)

    async def start_parent() -> None:
        async with parent:
            pytest.fail("body never runs")

    async def kill_during_start() -> None:
        await asyncio.sleep(0)  # Let the parent wait at its gate.
        parent.kill()
        gate.set()

    with pytest.raises(ResourceKilledError):
        await asyncio.gather(start_parent(), kill_during_start())

    assert log == ["stop parent"]


async def test_lifecycle_records_each_event_once_in_order() -> None:
    parent, _ = make_parent("a")
    assert list(parent.lifecycle) == []

    async with parent:
        assert list(parent.lifecycle) == ["starting", "started"]
        parent.kill()
        parent.kill()  # Only the first kill counts.

    assert list(parent.lifecycle) == [
        "starting",
        "started",
        "killed",
        "stopping",
        "stopped",
    ]
    times = list(parent.lifecycle.values())
    assert times == sorted(times)


async def test_lifecycle_shows_failed_start() -> None:
    log: list[str] = []
    child = Leaf("a", log, fail_start=True)

    with pytest.raises(RuntimeError, match="a failed to start"):
        async with Parent(log, [child]):
            pytest.fail("body never runs")

    assert list(child.lifecycle) == [
        "starting",
        "start_failed",
        "stopping",
        "stopped",
    ]


async def test_lifecycle_shows_failed_stop_up_to_the_parent() -> None:
    log: list[str] = []
    child = Leaf("a", log, fail_stop=True)
    parent = Parent(log, [child])

    with pytest.raises(RuntimeError, match="a failed to stop"):
        async with parent:
            pass

    # The deepest failed resource is where the error came from.
    for resource in (parent, child):
        assert list(resource.lifecycle) == [
            "starting",
            "started",
            "stopping",
            "stop_failed",
        ]


async def test_lifecycle_tree_holds_the_children() -> None:
    parent, _ = make_parent("a", "b")

    async with parent:
        pass

    tree = parent.lifecycle_tree()
    children = tree.get("children", [])
    assert tree["resource"] == "Parent"
    assert [child["resource"] for child in children] == ["Leaf", "Leaf"]
    # In ms since the parent started.
    assert tree["lifecycle"]["starting"] == 0
    assert all(
        ms >= 0 for child in children for ms in child["lifecycle"].values()
    )


class Engine(Resource):
    @abstractmethod
    async def execute(self) -> str: ...


@dataclasses.dataclass
class EngineConfig:
    url: str


async def test_registered_resource_is_created_from_config() -> None:
    engine_registry = Registry(Engine, "engine")

    @engine_registry.register("fake", EngineConfig)
    class FakeEngine(Engine):
        def __init__(self, config: EngineConfig) -> None:
            super().__init__()
            self.config = config

        async def _start(self) -> None:
            pass

        async def execute(self) -> str:
            return self.config.url

    async with engine_registry.create("fake", {"url": "x"}) as engine:
        assert await engine.execute() == "x"
