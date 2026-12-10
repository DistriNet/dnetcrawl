"""Shared fixtures.

Any warning from the `asyncio` logger fails the test: with debug mode on (see
`pyproject.toml`), it reports a blocked event loop and unretrieved task
exceptions.

`chrome_binary` is a real Chrome from `BROWSER_EXECUTABLE`; tests that use it
are skipped without one.
"""

import logging
import os
import threading
from collections.abc import Iterator

import pytest
from target_site import Site

from dnetcrawl.log.formatting import ContextFilter


@pytest.fixture(autouse=True)
def fail_on_asyncio_warnings(
    caplog: pytest.LogCaptureFixture,
) -> Iterator[None]:
    yield
    records = caplog.get_records("setup") + caplog.get_records("call")
    problems = [
        record.getMessage()
        for record in records
        if record.name == "asyncio" and record.levelno >= logging.WARNING
    ]
    assert not problems, f"asyncio reported problems: {problems}"


@pytest.fixture
def context_caplog(
    caplog: pytest.LogCaptureFixture,
) -> Iterator[pytest.LogCaptureFixture]:
    context_filter = ContextFilter()
    caplog.handler.addFilter(context_filter)
    caplog.set_level(logging.DEBUG)
    yield caplog
    caplog.handler.removeFilter(context_filter)


@pytest.fixture
def chrome_binary() -> str:
    binary = os.getenv("BROWSER_EXECUTABLE")
    if not binary:
        pytest.skip("Needs a real Chrome: set BROWSER_EXECUTABLE")
    return binary


@pytest.fixture
def site() -> Iterator[Site]:
    site = Site()
    thread = threading.Thread(target=site.server.serve_forever, daemon=True)
    thread.start()
    yield site
    site.server.shutdown()
    site.server.server_close()
