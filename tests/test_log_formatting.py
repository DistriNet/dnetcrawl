import io
import logging
import subprocess
import sys
import warnings
from collections.abc import Iterator
from pathlib import Path

import pytest

from dnetcrawl.log.context import EVENTS_LOGGER, emit_event, log_context
from dnetcrawl.log.formatting import setup_logging

log = logging.getLogger("tests.log")


@pytest.fixture(autouse=True)
def restore_logging() -> Iterator[None]:
    """Undoes `setup_logging`."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    for handler in root.handlers:
        if handler not in handlers:
            root.removeHandler(handler)
            handler.close()
    root.setLevel(level)
    for name in (EVENTS_LOGGER, "tests.noisy"):
        logging.getLogger(name).setLevel(logging.NOTSET)
    logging.captureWarnings(False)


def test_importing_configures_no_logging() -> None:
    # In a fresh interpreter: pytest itself adds handlers.
    code = """
import logging
import dnetcrawl, dnetcrawl.browsers, dnetcrawl.engines, dnetcrawl.generators
from dnetcrawl import load_modules
for package in (dnetcrawl.browsers, dnetcrawl.engines, dnetcrawl.generators):
    load_modules(package, recursive=True)
root = logging.getLogger()
assert root.handlers == [], root.handlers
assert root.level == logging.WARNING, root.level
[handler] = logging.getLogger("dnetcrawl").handlers
assert isinstance(handler, logging.NullHandler), handler
"""
    subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).parent.parent,
        check=True,
    )


def test_setup_logging_replaces_its_handler_and_keeps_events() -> None:
    setup_logging(stream=io.StringIO())
    stream = io.StringIO()
    setup_logging(
        level="WARNING", levels={"tests.noisy": "ERROR"}, stream=stream
    )

    ours = [h for h in logging.getLogger().handlers if h.name == "dnetcrawl"]
    assert len(ours) == 1
    log.info("Below the level")
    logging.getLogger("tests.noisy").warning("Below its own level")
    emit_event("engine.finished")
    with warnings.catch_warnings():
        warnings.simplefilter("always")
        warnings.warn("Deprecated", DeprecationWarning, stacklevel=1)

    output = stream.getvalue()
    assert "Below" not in output
    assert "engine.finished" in output
    assert "Deprecated" in output


def test_console_shows_the_context_only_on_events() -> None:
    stream = io.StringIO()
    setup_logging(level="DEBUG", stream=stream)

    with log_context(command_id="0123456789abcdef", url="https://a.com"):
        log.info("Navigating", extra={"duration_ms": 5})
        emit_event("engine.finished", duration_ms=10)

    line, event = stream.getvalue().splitlines()
    assert "[01234567] Navigating duration_ms=5" in line
    assert "https://a.com" not in line
    assert event.endswith(
        "[01234567] engine.finished duration_ms=10 url=https://a.com"
    )
