import asyncio
import logging
import threading
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor

import pytest

from dnetcrawl.log.context import (
    EVENTS_LOGGER,
    add_event_fields,
    bind_log_context,
    collect_event_fields,
    emit_event,
    get_log_context,
    log_context,
)


def test_log_contexts_nest_and_end() -> None:
    with log_context(url="https://a.com", attempt=1):
        with log_context(attempt=2, engine="cdp"):
            assert get_log_context() == {
                "url": "https://a.com",
                "attempt": 2,
                "engine": "cdp",
            }
        assert get_log_context() == {"url": "https://a.com", "attempt": 1}
    assert get_log_context() == {}


def test_added_fields_last_until_the_enclosing_context_ends() -> None:
    def callee() -> None:
        bind_log_context(depth=1)

    with log_context(url="https://a.com"):
        callee()
        assert get_log_context() == {"url": "https://a.com", "depth": 1}
    assert get_log_context() == {}


async def test_tasks_and_threads_get_a_copy_of_the_context() -> None:
    async def task() -> None:
        assert get_log_context() == {"url": "https://a.com"}
        bind_log_context(depth=1)  # Stays in the task.

    with log_context(url="https://a.com"):
        async with asyncio.TaskGroup() as group:
            _ = group.create_task(task())
        assert await asyncio.to_thread(get_log_context) == {
            "url": "https://a.com"
        }
        assert get_log_context() == {"url": "https://a.com"}


async def test_concurrent_tasks_keep_their_own_context() -> None:
    async def visit(url: str) -> list[Mapping[str, object]]:
        seen = []
        with log_context(url=url):
            for attempt in range(3):
                bind_log_context(attempt=attempt)
                await asyncio.sleep(0)  # Lets the other task run.
                seen.append(get_log_context())
        return seen

    async with asyncio.TaskGroup() as group:
        a = group.create_task(visit("https://a.com"))
        b = group.create_task(visit("https://b.com"))

    for task, url in ((a, "https://a.com"), (b, "https://b.com")):
        assert task.result() == [
            {"url": url, "attempt": attempt} for attempt in range(3)
        ]


def test_parallel_threads_keep_their_own_context() -> None:
    both_inside = threading.Barrier(2)

    def visit(url: str) -> Mapping[str, object]:
        with log_context(url=url):
            both_inside.wait(timeout=5)
            return get_log_context()

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(visit, ["https://a.com", "https://b.com"]))

    assert results == [{"url": "https://a.com"}, {"url": "https://b.com"}]


def test_context_fields_are_added_to_records(
    context_caplog: pytest.LogCaptureFixture,
) -> None:
    with log_context(url="https://a.com", attempt=1):
        logging.getLogger("tests.log").info("Visited", extra={"attempt": 2})

    [record] = context_caplog.records
    # The explicit field wins.
    assert vars(record) | {"url": "https://a.com", "attempt": 2} == vars(record)


def test_binding_needs_an_enclosing_context() -> None:
    with pytest.raises(RuntimeError, match="enclosing log_context"):
        bind_log_context(depth=1)

    assert get_log_context() == {}


def test_reserved_attributes_are_rejected() -> None:
    with pytest.raises(ValueError, match="'name'"), log_context(name="a"):
        pass
    with pytest.raises(ValueError, match="'msg'"):
        emit_event("engine.finished", msg="a")
    with pytest.raises(ValueError, match="'module'"):
        add_event_fields("module", a=1)
    # Only events have it.
    with pytest.raises(ValueError, match="'event'"), log_context(event="a"):
        pass
    with pytest.raises(ValueError, match="'event'"):
        add_event_fields("event", a=1)


def test_emit_logs_the_event_with_its_fields(
    context_caplog: pytest.LogCaptureFixture,
) -> None:
    with log_context(url="https://a.com"):
        emit_event("engine.finished", duration_ms=5)

    [record] = context_caplog.records
    assert record.name == EVENTS_LOGGER
    assert record.levelno == logging.INFO
    assert record.getMessage() == "engine.finished"
    fields = {
        "event": "engine.finished",
        "duration_ms": 5,
        "url": "https://a.com",
    }
    assert vars(record) | fields == vars(record)
    # Located at the caller.
    assert record.funcName == "test_emit_logs_the_event_with_its_fields"


async def test_event_fields_are_collected_by_source() -> None:
    add_event_fields("cdp", ignored=True)  # Outside a collection.

    with collect_event_fields() as fields:
        add_event_fields("cdp", navigate_ms=3)
        # Also from threads and tasks started inside.
        await asyncio.to_thread(add_event_fields, "cdp", scripts_ok=2)
        add_event_fields("mongodb", result_id="a")
    add_event_fields("cdp", ignored=True)

    assert fields == {
        "cdp": {"navigate_ms": 3, "scripts_ok": 2},
        "mongodb": {"result_id": "a"},
    }
