"""Worker tests: message handling, results and errors, and engine execution."""

import asyncio
import json
import logging
import math
import sys
import threading
from collections.abc import Iterator, Sequence
from typing import Any, TypedDict

import pytest

from dnetcrawl import Command, Entry, RegistryError
from dnetcrawl.engines import Engine, Output, PageError, Result, engine_registry
from dnetcrawl.generators import (
    Generator,
    SeedGenerator,
    generator_registry,
    seed_generator_registry,
)
from dnetcrawl.log.context import (
    EVENTS_LOGGER,
    add_event_fields,
    emit_event,
    get_log_context,
)
from dnetcrawl.log.formatting import record_fields
from dnetcrawl.queues import Message, QueueClosedError
from dnetcrawl.queues.local import LocalQueue
from dnetcrawl.stores import Record, Store, to_document
from dnetcrawl.utils.parsing import ParseError, parse
from dnetcrawl.utils.scope import Scope
from dnetcrawl.worker import (
    EngineStartError,
    EngineStuckError,
    GeneratorError,
    UnreadableMessageError,
    Worker,
    WorkerConfig,
    engine_thread,
)
from dnetcrawl.worker.message_format import (
    COMMAND_FORMAT_VERSION,
    COMMAND_HEADER,
    command_to_message,
)


class Visit(TypedDict):
    url: str


class FakeEngine(Engine[Visit]):
    async def _start(self) -> None:
        pass

    def _visited(self, entry: Entry) -> Result:
        return Result(Output(type(self), {"url": entry.content}))


def stored_visit(url: str) -> dict[str, object]:
    """The result of a `FakeEngine` that visited `url`, as stores keep it."""
    return {"engine": {"data": {"url": url}, "error": None, "finished": True}}


@engine_registry.register("test-succeeding")
class SucceedingEngine(FakeEngine):
    async def execute(self, entry: Entry) -> Result:
        return self._visited(entry)


@engine_registry.register("test-failing")
class FailingEngine(FakeEngine):
    async def execute(self, entry: Entry) -> Result:
        raise RuntimeError("engine failed")


@engine_registry.register("test-page-failing")
class PageFailingEngine(FakeEngine):
    async def execute(self, entry: Entry) -> Result:
        raise PageError("net::ERR_NAME_NOT_RESOLVED")


# The threads that started and stopped a `LifecycleEngine`.
lifecycle_threads: list[threading.Thread] = []


@engine_registry.register("test-lifecycle")
class LifecycleEngine(FakeEngine):
    async def execute(self, entry: Entry) -> Result:
        return self._visited(entry)

    async def _start(self) -> None:
        lifecycle_threads.append(threading.current_thread())

    async def _stop(self) -> None:
        lifecycle_threads.append(threading.current_thread())


# Set once an engine blocks until it is killed.
engine_blocked = threading.Event()

# Only expires with `expire_once_blocked`.
ENGINE_TIMEOUT = math.inf


@pytest.fixture
def expire_once_blocked(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Expires `ENGINE_TIMEOUT` once the engine blocks, however slow the machine."""
    timeout_at = asyncio.timeout_at
    # One per engine step; the last one is active when the engine blocks.
    deadlines: list[asyncio.Timeout] = []
    expiring: list[asyncio.Task[None]] = []

    def timeout_at_or_expire(when: float | None) -> asyncio.Timeout:
        if when != ENGINE_TIMEOUT:
            return timeout_at(when)
        deadlines.append(timeout_at(None))
        if not expiring:
            loop = asyncio.get_running_loop()

            async def expire() -> None:
                await asyncio.to_thread(engine_blocked.wait)
                deadlines[-1].reschedule(loop.time())

            expiring.append(loop.create_task(expire()))
        return deadlines[-1]

    monkeypatch.setattr(asyncio, "timeout_at", timeout_at_or_expire)
    yield
    for task in expiring:
        assert task.done()
        task.result()  # Raises when it expired after the run was done.


# Every `KillableEngine` created, for tests to inspect.
killable_engines: list["KillableEngine"] = []


class KillableEngine(FakeEngine):
    def __init__(self) -> None:
        super().__init__()
        self.killed = threading.Event()
        self.stopped = False
        killable_engines.append(self)

    async def _stop(self) -> None:
        self.stopped = True

    def _kill(self) -> None:
        self.killed.set()


@engine_registry.register("test-hangs-until-killed")
class HangsUntilKilledEngine(KillableEngine):
    """Blocks until killed, then fails."""

    async def execute(self, entry: Entry) -> Result:
        engine_blocked.set()
        self.killed.wait()
        raise RuntimeError("visit aborted")


@engine_registry.register("test-failing-start")
class FailingStartEngine(KillableEngine):
    async def _start(self) -> None:
        raise RuntimeError("browser failed to start")

    async def execute(self, entry: Entry) -> Result:
        raise AssertionError("never runs")


@engine_registry.register("test-hangs-starting")
class HangsStartingEngine(KillableEngine):
    """Blocks starting until killed."""

    async def _start(self) -> None:
        engine_blocked.set()
        self.killed.wait()

    async def execute(self, entry: Entry) -> Result:
        raise AssertionError("never runs")


@engine_registry.register("test-slow-cleanup")
class SlowCleanupEngine(KillableEngine):
    """Blocks in `_stop` until killed."""

    async def execute(self, entry: Entry) -> Result:
        return self._visited(entry)

    async def _stop(self) -> None:
        engine_blocked.set()
        self.killed.wait()
        await super()._stop()


@engine_registry.register("test-failing-cleanup")
class FailingCleanupEngine(FakeEngine):
    async def execute(self, entry: Entry) -> Result:
        return self._visited(entry)

    async def _stop(self) -> None:
        raise RuntimeError("cleanup failed")


# Lets the threads of `StuckEngine` finish once a test is done.
release_stuck_engines = threading.Event()


@engine_registry.register("test-stuck")
class StuckEngine(KillableEngine):
    """Keeps blocking after it is killed."""

    async def execute(self, entry: Entry) -> Any:
        engine_blocked.set()
        release_stuck_engines.wait()


@engine_registry.register("test-failing-background-task")
class FailingBackgroundTaskEngine(FakeEngine):
    async def execute(self, entry: Entry) -> Any:
        async def fail() -> None:
            raise RuntimeError("background task failed")

        async with Scope() as scope:
            scope.spawn(fail(), "fail")
            await asyncio.Event().wait()  # Cancelled by the failing task.


@engine_registry.register("test-logging")
class LoggingEngine(FakeEngine):
    """Logs in the engine thread, and in a background task there."""

    async def execute(self, entry: Entry) -> Result:
        engine_log.info("In the engine")
        logged = asyncio.Event()

        async def log_in_task() -> None:
            engine_log.info("In a background task")
            logged.set()

        async with Scope() as scope:
            scope.spawn(log_in_task(), "log")
            await logged.wait()
        return self._visited(entry)


engine_log = logging.getLogger("tests.engine")


@engine_registry.register("test-annotating")
class AnnotatingEngine(FakeEngine):
    async def execute(self, entry: Entry) -> Result:
        add_event_fields("test", navigate_ms=5)
        return self._visited(entry)


@engine_registry.register("test-emitting")
class EmittingEngine(FakeEngine):
    async def execute(self, entry: Entry) -> Result:
        emit_event("test.page_loaded", load_ms=7)
        return self._visited(entry)


@seed_generator_registry.register("test-seed")
class TwoPagesSeedGenerator(SeedGenerator):
    def generate(self, command: Command) -> list[Command]:
        return [
            command.derive_child(
                Entry(f"{command.entry.content}/{page}"), "seed"
            )
            for page in ("a", "b")
        ]


@seed_generator_registry.register("test-no-seeds")
class NoSeedsGenerator(SeedGenerator):
    def generate(self, command: Command) -> list[Command]:
        return []


@seed_generator_registry.register("test-failing")
class FailingSeedGenerator(SeedGenerator):
    def generate(self, command: Command) -> list[Command]:
        raise RuntimeError("seed generator failed")


@generator_registry.register("test-next-page")
class NextPageGenerator(Generator):
    def generate(self, command: Command, result: Result) -> list[Command]:
        visit = result.get(FakeEngine)
        assert visit is not None
        assert visit.data is not None
        url = f"{visit.data['url']}/next"
        return [command.derive_child(Entry(url), "next")]


@seed_generator_registry.register("test-annotating")
class AnnotatingSeedGenerator(TwoPagesSeedGenerator):
    def generate(self, command: Command) -> list[Command]:
        add_event_fields("test-seed", pages=2)
        return super().generate(command)


@generator_registry.register("test-annotating")
class AnnotatingGenerator(NextPageGenerator):
    def generate(self, command: Command, result: Result) -> list[Command]:
        add_event_fields("test-generator", links=1)
        return super().generate(command, result)


@generator_registry.register("test-failing")
class FailingGenerator(Generator):
    def generate(self, command: Command, result: Result) -> list[Command]:
        raise RuntimeError("generator failed")


ATTEMPTS = WorkerConfig.max_attempts


def command_message(data: str | Command, is_command: bool = False) -> Message:
    """A message of `data`; `is_command` marks a string as a command."""
    if isinstance(data, Command):
        return command_to_message(data)
    headers = {COMMAND_HEADER: COMMAND_FORMAT_VERSION} if is_command else {}
    return Message(data.encode(), headers)


class MemoryStore(Store):
    def __init__(self) -> None:
        self.stored: list[Any] = []

    async def store(self, record: Record) -> None:
        self.stored.append(to_document(record.document())[0])


class FailingStore(MemoryStore):
    async def store(self, record: Record) -> None:
        raise ConnectionError("store is down")


class AnnotatingStore(MemoryStore):
    async def store(self, record: Record) -> None:
        add_event_fields("test-store", result_id="1")
        await super().store(record)


def make_worker(
    engine: str,
    message: Message,
    engine_timeout: float | None = None,
    store: MemoryStore | None = None,
    **config: Any,
) -> tuple[Worker, LocalQueue, MemoryStore]:
    """A worker, its queue holding `message`, and its store.

    `config` holds more `WorkerConfig` fields.
    """
    queue = LocalQueue()
    queue.pending.append(message)
    store = store or MemoryStore()
    worker = Worker(
        WorkerConfig(
            engine=engine,
            engine_config=None,
            engine_timeout=engine_timeout,
            **config,
        ),
        queue,
        store,
    )
    return worker, queue, store


async def process(
    engine: str,
    message: Message,
    engine_timeout: float | None = None,
    **config: Any,
) -> tuple[LocalQueue, MemoryStore]:
    """Let a worker process `message`; return its queue and store."""
    worker, queue, store = make_worker(
        engine, message, engine_timeout, **config
    )
    assert await worker.process_next()
    return queue, store


def events(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """The events logged so far, as their fields."""
    return [record_fields(r) for r in caplog.records if r.name == EVENTS_LOGGER]


def acks_and_requeues(queue: LocalQueue) -> tuple[int, int]:
    """How often the message was acked, and how often requeued."""
    return len(queue.acked), len(queue.requeued)


def published_urls(queue: LocalQueue) -> list[str]:
    """The URLs of the commands published to `queue`."""
    return [json.loads(m.data)["entry"]["content"] for m in queue.pending]


@pytest.fixture(autouse=True)
def reset_engines() -> Iterator[None]:
    killable_engines.clear()
    lifecycle_threads.clear()
    engine_blocked.clear()
    release_stuck_engines.clear()
    yield
    release_stuck_engines.set()


async def test_success_stores_result_and_acks_once() -> None:
    message = command_message("https://example.com")
    queue, store = await process("test-succeeding", message)

    assert acks_and_requeues(queue) == (1, 0)
    assert queue.pending == []
    assert [s["result"] for s in store.stored] == [
        stored_visit("https://example.com")
    ]


async def test_generated_commands_are_published_with_the_ack() -> None:
    message = command_message("https://example.com")
    queue, store = await process(
        "test-succeeding", message, generators={"test-next-page": None}
    )

    assert acks_and_requeues(queue) == (1, 0)
    assert published_urls(queue) == ["https://example.com/next"]
    assert len(store.stored) == 1


@pytest.mark.parametrize(
    ("config", "url"),
    [
        ({}, "b"),  # Tranco: the part after the first comma.
        ({"entry_format": "raw"}, "https://example.com/a,b"),
    ],
)
async def test_seeds_are_read_with_the_entry_format_of_the_config(
    config: dict[str, Any], url: str
) -> None:
    message = command_message("https://example.com/a,b")
    _, store = await process("test-succeeding", message, **config)

    assert [s["result"] for s in store.stored] == [stored_visit(url)]


def test_unknown_entry_format_fails_at_the_start() -> None:
    config = WorkerConfig(
        engine="test-succeeding", engine_config=None, entry_format="csv"
    )

    with pytest.raises(RegistryError, match="Unknown entry format 'csv'"):
        Worker(config, LocalQueue())


async def test_retry_is_the_same_command() -> None:
    command = Command(Entry("https://example.com"), failed_attempts=1)
    queue, _ = await process("test-failing", command_message(command))

    [retry] = [json.loads(m.data) for m in queue.pending]
    assert retry["id"] == command.id
    assert retry["failed_attempts"] == 2


async def test_generated_commands_derive_from_the_visited_one() -> None:
    seed = Command(Entry("https://example.com"))
    visited = seed.derive_child(Entry("https://example.com/a"), "seed")
    queue, _ = await process(
        "test-succeeding",
        command_message(visited),
        generators={"test-next-page": None},
    )

    [child] = [json.loads(m.data) for m in queue.pending]
    assert child["id"] not in (seed.id, visited.id)
    assert child["parents"] == [
        {
            "id": seed.id,
            "entry": {"content": "https://example.com"},
            "generator": None,
        },
        {
            "id": visited.id,
            "entry": {"content": "https://example.com/a"},
            "generator": "seed",
        },
    ]


async def test_lines_carry_the_fields_of_their_command(
    context_caplog: pytest.LogCaptureFixture,
) -> None:
    seed = Command(Entry("https://example.com"))
    command = seed.derive_child(Entry("https://example.com/a"), "seed")
    command.failed_attempts = 1

    await process("test-logging", command_message(command))

    fields = {
        "command_id": command.id,
        "seed_id": seed.id,
        "parent_id": seed.id,
        "depth": 1,
        "attempt": 2,
        "generator": "seed",
        "url": "https://example.com/a",
        "engine": "test-logging",
    }
    records = [r for r in context_caplog.records if r.name == "tests.engine"]
    assert [r.getMessage() for r in records] == [
        "In the engine",
        "In a background task",
    ]
    for record in records:
        assert vars(record) | fields == vars(record)
    # Cleared once the message is handled.
    assert get_log_context() == {}


async def test_error_requeues_and_acks_once() -> None:
    message = command_message("https://example.com")
    queue, store = await process("test-failing", message)

    assert acks_and_requeues(queue) == (1, 0)
    assert len(queue.pending) == 1
    assert store.stored == []


async def test_last_attempt_error_stores_error_and_acks_once() -> None:
    message = command_message(
        Command(Entry("https://example.com"), failed_attempts=ATTEMPTS - 1)
    )
    queue, store = await process("test-failing", message)

    assert acks_and_requeues(queue) == (1, 0)
    assert queue.pending == []
    assert len(store.stored) == 1
    assert store.stored[0]["result"] is None
    assert "engine failed" in store.stored[0]["error"]


async def test_attempts_come_from_the_config() -> None:
    message = command_message(
        Command(Entry("https://example.com"), failed_attempts=1)
    )
    queue, store = await process("test-failing", message, max_attempts=2)

    assert queue.pending == []
    assert "engine failed" in store.stored[0]["error"]


def test_max_attempts_must_be_at_least_one() -> None:
    with pytest.raises(ParseError, match="max_attempts must be at least 1"):
        parse(
            {"engine": "cdp", "engine_config": None, "max_attempts": 0},
            WorkerConfig,
        )


async def test_command_is_handled_with_its_own_config() -> None:
    message = command_message(
        Command(
            Entry("https://example.com"),
            config={"engine": "test-succeeding", "engine_config": None},
        )
    )
    queue, store = await process(
        "test-failing", message, allow_command_config=True
    )

    assert queue.pending == []
    assert [s["result"] for s in store.stored] == [
        stored_visit("https://example.com")
    ]


async def test_config_of_command_is_refused_by_default() -> None:
    # Anyone who can publish to the queue could configure the worker.
    message = command_message(
        Command(
            Entry("https://example.com"),
            config={"engine": "test-succeeding", "engine_config": None},
        )
    )
    worker, queue, store = make_worker("test-failing", message)

    with pytest.raises(UnreadableMessageError, match="allow_command_config"):
        await worker.process_next()

    assert acks_and_requeues(queue) == (0, 1)
    assert store.stored == []


async def test_invalid_config_of_command_requeues_message_and_stops_worker() -> (
    None
):
    message = command_message(
        Command(Entry("https://example.com"), config={"engine": 5})
    )
    worker, queue, store = make_worker(
        "test-succeeding", message, allow_command_config=True
    )

    with pytest.raises(UnreadableMessageError, match="Invalid config"):
        await worker.process_next()

    assert acks_and_requeues(queue) == (0, 1)
    assert queue.pending == queue.requeued
    assert store.stored == []


@pytest.mark.parametrize(
    "config",
    [
        {"engine": "untrusted_module:Engine", "engine_config": None},
        {
            "engine": "test-succeeding",
            "engine_config": None,
            "generators": {"untrusted_module:Generator": None},
        },
    ],
)
async def test_config_of_command_only_names_registered_plugins(
    config: dict[str, Any],
) -> None:
    # Even when allowed, a command's config can't make the worker import
    # modules.
    message = command_message(
        Command(Entry("https://example.com"), config=config)
    )
    worker, queue, _ = make_worker(
        "test-succeeding", message, allow_command_config=True
    )

    with pytest.raises(Exception) as raised:  # noqa: PT011 (cause checked below)
        await worker.process_next()

    error = raised.value.__cause__ or raised.value
    assert isinstance(error, RegistryError)
    assert "Unknown" in str(error)
    assert "untrusted_module" not in sys.modules
    assert acks_and_requeues(queue) == (0, 1)


async def test_engine_lifecycle_runs_off_the_event_loop() -> None:
    # Starting and stopping a browser blocks; the worker's loop must not.
    message = command_message("https://example.com")
    queue, store = await process("test-lifecycle", message)

    assert len(lifecycle_threads) == 2
    assert threading.current_thread() not in lifecycle_threads
    assert acks_and_requeues(queue) == (1, 0)
    assert len(store.stored) == 1


@pytest.mark.usefixtures("expire_once_blocked")
async def test_engine_timeout_aborts_visit_and_stores_error() -> None:
    message = command_message(
        Command(Entry("https://example.com"), failed_attempts=ATTEMPTS - 1)
    )
    queue, store = await process(
        "test-hangs-until-killed", message, engine_timeout=ENGINE_TIMEOUT
    )

    [engine] = killable_engines
    assert engine.killed.is_set()
    assert engine.stopped  # The thread cleaned up after the kill.
    assert acks_and_requeues(queue) == (1, 0)
    assert queue.pending == []
    assert "Engine timeout triggered" in store.stored[0]["error"]


@pytest.mark.usefixtures("expire_once_blocked")
async def test_slow_cleanup_keeps_result_of_finished_visit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    message = command_message("https://example.com")
    queue, store = await process(
        "test-slow-cleanup", message, engine_timeout=ENGINE_TIMEOUT
    )

    [engine] = killable_engines
    assert engine.killed.is_set()
    assert engine.stopped
    assert acks_and_requeues(queue) == (1, 0)
    assert queue.pending == []
    assert [s["result"] for s in store.stored] == [
        stored_visit("https://example.com")
    ]
    [finished] = events(caplog)
    assert "error" not in finished
    assert finished["stop_error"]["type"] == "TimeoutError"
    # Killed while stopping, which it still finished.
    assert list(finished["resources"]["lifecycle"]) == [
        "starting",
        "started",
        "stopping",
        "killed",
        "stopped",
    ]


async def test_failing_cleanup_keeps_result_of_finished_visit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    message = command_message("https://example.com")
    queue, store = await process("test-failing-cleanup", message)

    assert acks_and_requeues(queue) == (1, 0)
    assert queue.pending == []
    assert [s["result"] for s in store.stored] == [
        stored_visit("https://example.com")
    ]
    [record] = [r for r in caplog.records if r.name == EVENTS_LOGGER]
    assert record.levelname == "WARNING"
    assert record.exc_info is not None
    assert "RuntimeError: cleanup failed" in caplog.text
    [finished] = events(caplog)
    assert "error" not in finished
    assert finished["stop_error"] == {
        "type": "RuntimeError",
        "message": "cleanup failed",
    }


@pytest.mark.usefixtures("expire_once_blocked")
async def test_stuck_engine_requeues_command_and_stops_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No point waiting for an engine that never finishes.
    monkeypatch.setattr(engine_thread, "KILL_GRACE", 0)
    message = command_message("https://example.com")
    worker, queue, _ = make_worker("test-stuck", message, ENGINE_TIMEOUT)

    with pytest.raises(EngineStuckError):
        await worker.process_next()

    [engine] = killable_engines
    assert engine.killed.is_set()
    assert acks_and_requeues(queue) == (1, 0)
    assert len(queue.pending) == 1


async def test_stopping_worker_aborts_visit() -> None:
    message = command_message("https://example.com")
    worker, queue, _ = make_worker("test-hangs-until-killed", message)

    async with asyncio.TaskGroup() as tg:
        visit = tg.create_task(worker.process_next())
        await asyncio.to_thread(engine_blocked.wait)
        visit.cancel()
        with pytest.raises(asyncio.CancelledError):
            await visit

    [engine] = killable_engines
    assert engine.killed.is_set()
    assert engine.stopped
    # Neither acked nor requeued: still in flight, so it is delivered
    # again once the queue closes.
    assert acks_and_requeues(queue) == (0, 0)
    await queue.close()
    assert [m.data for m in queue.pending] == [b"https://example.com"]


async def test_background_task_error_is_stored_without_group() -> None:
    message = command_message(
        Command(Entry("https://example.com"), failed_attempts=ATTEMPTS - 1)
    )
    queue, store = await process("test-failing-background-task", message)

    assert acks_and_requeues(queue) == (1, 0)
    assert store.stored[0]["error"] == (
        "RuntimeError('background task failed')"
    )


async def test_failing_start_requeues_message_and_stops_worker() -> None:
    message = command_message(
        Command(Entry("https://example.com"), failed_attempts=ATTEMPTS - 1)
    )
    worker, queue, store = make_worker("test-failing-start", message)

    with pytest.raises(EngineStartError) as error:
        await worker.process_next()

    assert "browser failed to start" in str(error.value.__cause__)
    [engine] = killable_engines
    assert engine.stopped
    # Not the command's fault, so not its last attempt either.
    assert acks_and_requeues(queue) == (0, 1)
    assert queue.pending == queue.requeued  # Back, and nothing published.
    assert store.stored == []


@pytest.mark.usefixtures("expire_once_blocked")
async def test_engine_timeout_while_starting_stops_worker() -> None:
    message = command_message(
        Command(Entry("https://example.com"), failed_attempts=ATTEMPTS - 1)
    )
    worker, queue, store = make_worker(
        "test-hangs-starting", message, ENGINE_TIMEOUT
    )

    with pytest.raises(EngineStartError) as raised:
        await worker.process_next()
    assert isinstance(raised.value.__cause__, TimeoutError)

    [engine] = killable_engines
    assert engine.stopped
    assert acks_and_requeues(queue) == (0, 1)
    assert queue.pending == queue.requeued  # Back, and nothing published.
    assert store.stored == []


async def test_seed_is_replaced_by_its_generated_commands() -> None:
    message = command_message("https://example.com")
    queue, store = await process(
        "test-failing", message, seed_generators={"test-seed": None}
    )

    assert acks_and_requeues(queue) == (1, 0)
    assert published_urls(queue) == [
        "https://example.com/a",
        "https://example.com/b",
    ]
    assert store.stored == []  # Not visited.


async def test_seed_without_generated_commands_is_visited() -> None:
    message = command_message("https://example.com")
    queue, store = await process(
        "test-succeeding", message, seed_generators={"test-no-seeds": None}
    )

    assert acks_and_requeues(queue) == (1, 0)
    assert queue.pending == []
    assert [s["result"] for s in store.stored] == [
        stored_visit("https://example.com")
    ]


@pytest.mark.parametrize(
    ("config", "error", "cause"),
    [
        (
            {"seed_generators": {"test-failing": None}},
            "The seed generator 'test-failing' failed",
            "seed generator failed",
        ),
        (
            {"generators": {"test-next-page": None, "test-failing": None}},
            "The generator 'test-failing' failed",
            "generator failed",
        ),
        (
            {"generators": {"unknown": None}},
            "The generator 'unknown' failed",
            "Unknown generator 'unknown'",
        ),
    ],
)
async def test_failing_generator_requeues_message_and_stops_worker(
    config: dict[str, Any],
    error: str,
    cause: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    message = command_message("https://example.com")
    worker, queue, store = make_worker("test-succeeding", message, **config)

    with pytest.raises(GeneratorError, match=error) as raised:
        await worker.process_next()

    assert cause in str(raised.value.__cause__)
    [record] = [r for r in caplog.records if r.levelname == "ERROR"]
    assert record.getMessage() == "worker.failed"
    assert record_fields(record)["error"] == {
        "type": "GeneratorError",
        "message": error,
    }
    assert cause in caplog.text
    # Once fixed, the command is visited again as if nothing happened.
    assert acks_and_requeues(queue) == (0, 1)
    assert queue.pending == queue.requeued  # Back, and nothing published.
    assert store.stored == []


async def test_failing_store_requeues_message_and_stops_worker() -> None:
    message = command_message("https://example.com")
    worker, queue, store = make_worker(
        "test-succeeding",
        message,
        store=FailingStore(),
        generators={"test-next-page": None},
    )

    with pytest.raises(ConnectionError, match="store is down"):
        await worker.process_next()

    # Not counted as an attempt, and nothing generated is published.
    assert acks_and_requeues(queue) == (0, 1)
    assert queue.pending == queue.requeued  # Back, and nothing published.
    assert store.stored == []


class LostQueue(LocalQueue):
    """A queue that loses its connection after delivering a message."""

    def __init__(self, lost_on_ack: bool) -> None:
        super().__init__()
        self.lost_on_ack = lost_on_ack
        self.pending.append(command_message("https://example.com"))

    async def __anext__(self) -> Message:
        if self.lost_on_ack or self.pending:
            return await super().__anext__()
        raise QueueClosedError("connection lost")

    async def ack(
        self, message: Message, publish: Sequence[Message] = ()
    ) -> None:
        if self.lost_on_ack:
            raise QueueClosedError("connection lost")
        await super().ack(message, publish)


@pytest.mark.parametrize("lost_on_ack", [True, False])
async def test_lost_queue_stops_worker_without_requeue(
    lost_on_ack: bool,
) -> None:
    queue = LostQueue(lost_on_ack)
    worker = Worker(
        WorkerConfig(engine="test-succeeding", engine_config=None),
        queue,
        MemoryStore(),
    )

    with pytest.raises(QueueClosedError):
        await worker.run()

    # Nothing requeued: RabbitMQ returns what was in flight by itself.
    assert queue.requeued == []
    assert acks_and_requeues(queue) == ((0, 0) if lost_on_ack else (1, 0))


async def test_non_text_message_requeues_message_and_stops_worker() -> None:
    message = Message(b"\xff")
    worker, queue, _ = make_worker("test-succeeding", message)

    with pytest.raises(UnreadableMessageError) as raised:
        await worker.process_next()

    assert isinstance(raised.value.__cause__, UnicodeDecodeError)
    assert acks_and_requeues(queue) == (0, 1)
    assert queue.pending == queue.requeued


async def test_unreadable_command_requeues_message_and_stops_worker(
    caplog: pytest.LogCaptureFixture,
) -> None:
    message = command_message('{"entry": 5}', is_command=True)
    worker, queue, _ = make_worker("test-succeeding", message)

    with pytest.raises(UnreadableMessageError):
        await worker.process_next()

    assert acks_and_requeues(queue) == (0, 1)
    assert queue.pending == queue.requeued
    [record] = [r for r in caplog.records if r.levelname == "ERROR"]
    assert record.getMessage() == "worker.failed"
    assert record_fields(record)["error"] == {
        "type": "UnreadableMessageError",
        "message": 'Unreadable message: {"entry": 5}',
    }
    assert "ParseError" in caplog.text


async def test_generated_commands_are_counted_per_generator(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    seed = command_message("https://example.com")
    await process("test-succeeding", seed, seed_generators={"test-seed": None})
    visited = command_message("https://example.com")
    await process(
        "test-succeeding", visited, generators={"test-next-page": None}
    )

    seeded, finished = events(caplog)
    assert seeded == {"event": "command.seeded", "generated": {"test-seed": 2}}
    assert finished["generated"] == {"test-next-page": 1}


async def test_visit_is_reported_by_one_event(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    await process("test-annotating", command_message("https://example.com"))

    [finished] = events(caplog)
    assert finished.pop("duration_ms") >= 0
    # With what the engine added in its thread.
    assert finished == {
        "event": "engine.finished",
        "generated": {},
        "test": {"navigate_ms": 5},
    }


async def test_failed_visit_is_reported_then_retried(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    await process("test-failing", command_message("https://example.com"))

    [finished_record, _] = [
        r for r in caplog.records if r.name == EVENTS_LOGGER
    ]
    finished, retried = events(caplog)
    assert finished_record.levelno == logging.WARNING
    assert finished_record.exc_info is not None
    assert (
        finished
        | {
            "event": "engine.finished",
            "error": {"type": "RuntimeError", "message": "engine failed"},
        }
        == finished
    )
    assert retried == {
        "event": "command.retried",
        "next_attempt": 2,
        "max_attempts": ATTEMPTS,
    }


async def test_page_error_is_reported_without_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    await process("test-page-failing", command_message("https://example.com"))

    [finished_record, _] = [
        r for r in caplog.records if r.name == EVENTS_LOGGER
    ]
    assert finished_record.levelno == logging.WARNING
    assert finished_record.exc_info is None
    assert record_fields(finished_record)["error"] == {
        "type": "PageError",
        "message": "net::ERR_NAME_NOT_RESOLVED",
    }


async def test_last_failed_attempt_is_reported_as_failed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    command = Command(
        Entry("https://example.com"), failed_attempts=ATTEMPTS - 1
    )
    await process("test-failing", command_message(command))

    [_, failed] = events(caplog)
    assert failed == {
        "event": "command.failed",
        "attempts": ATTEMPTS,
        "error": {"type": "RuntimeError", "message": "engine failed"},
    }


@pytest.mark.usefixtures("expire_once_blocked")
async def test_engine_timeout_is_reported_as_timeout(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    await process(
        "test-hangs-until-killed",
        command_message("https://example.com"),
        engine_timeout=ENGINE_TIMEOUT,
    )

    [finished, _] = events(caplog)
    assert finished["error"]["type"] == "EngineTimeoutError"


async def test_plugins_add_to_the_event_of_the_engine_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    worker, _, _ = make_worker(
        "test-annotating",
        command_message("https://example.com"),
        store=AnnotatingStore(),
        generators={"test-annotating": None},
    )
    await worker.process_next()

    [finished] = events(caplog)
    assert (
        finished
        | {
            "test": {"navigate_ms": 5},
            "test-generator": {"links": 1},
            "test-store": {"result_id": "1"},
        }
        == finished
    )


async def test_seed_generators_add_to_the_seeded_event(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    seed = command_message("https://example.com")
    await process(
        "test-succeeding", seed, seed_generators={"test-annotating": None}
    )

    [seeded] = events(caplog)
    assert seeded == {
        "event": "command.seeded",
        "generated": {"test-annotating": 2},
        "test-seed": {"pages": 2},
    }


async def test_worker_failure_keeps_what_plugins_added(
    caplog: pytest.LogCaptureFixture,
) -> None:
    message = command_message("https://example.com")
    worker, _, _ = make_worker("test-annotating", message, store=FailingStore())

    with pytest.raises(ConnectionError):
        await worker.process_next()

    [failed] = events(caplog)
    assert failed["event"] == "worker.failed"
    assert failed["test"] == {"navigate_ms": 5}


async def test_plugins_emit_events_with_the_fields_of_their_command(
    context_caplog: pytest.LogCaptureFixture,
) -> None:
    command = Command(Entry("https://example.com"))
    await process("test-emitting", command_message(command))

    [loaded, _] = events(context_caplog)
    assert (
        loaded
        | {
            "event": "test.page_loaded",
            "load_ms": 7,
            "command_id": command.id,
            "engine": "test-emitting",
        }
        == loaded
    )
