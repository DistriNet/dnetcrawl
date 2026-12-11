"""Optional dependencies, by extra."""

import importlib
import logging
import subprocess
import sys
from types import ModuleType

import pytest

import dnetcrawl.engines
import dnetcrawl.queues
import dnetcrawl.stores
from dnetcrawl import load_modules
from dnetcrawl.log.formatting import record_fields
from dnetcrawl.utils.extras import MissingExtraError

# Each module that needs an extra: the extra, and a dependency of it.
OPTIONAL_MODULES = {
    "dnetcrawl.queues.rabbitmq": ("rabbitmq", "pika"),
    "dnetcrawl.stores.mongodb": ("mongodb", "pymongo"),
    "dnetcrawl.engines.selenium.engine": ("selenium", "selenium"),
}


def uninstall(monkeypatch: pytest.MonkeyPatch, dependency: str) -> None:
    """Makes importing `dependency` fail, and the modules that use it import
    again."""
    monkeypatch.setitem(sys.modules, dependency, None)
    for name in [n for n in sys.modules if n.startswith("dnetcrawl.")]:
        if name in OPTIONAL_MODULES or name == "dnetcrawl.engines.selenium":
            monkeypatch.delitem(sys.modules, name)


@pytest.mark.parametrize(("module", "needs"), OPTIONAL_MODULES.items())
def test_module_names_its_missing_extra(
    monkeypatch: pytest.MonkeyPatch, module: str, needs: tuple[str, str]
) -> None:
    extra, dependency = needs
    uninstall(monkeypatch, dependency)

    with pytest.raises(MissingExtraError) as raised:
        importlib.import_module(module)

    assert raised.value.extra == extra
    assert f"dnetcrawl[{extra}]" in str(raised.value)


@pytest.mark.parametrize(
    ("package", "dependency", "skipped"),
    [
        (dnetcrawl.queues, "pika", "dnetcrawl.queues.rabbitmq"),
        (dnetcrawl.stores, "pymongo", "dnetcrawl.stores.mongodb"),
        (dnetcrawl.engines, "selenium", "dnetcrawl.engines.selenium"),
    ],
)
def test_loading_skips_modules_without_their_extra(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    package: ModuleType,
    dependency: str,
    skipped: str,
) -> None:
    caplog.set_level(logging.INFO, "dnetcrawl.registry")
    uninstall(monkeypatch, dependency)

    load_modules(package, recursive=True)

    assert [record_fields(r)["module_name"] for r in caplog.records] == [
        skipped
    ]


def test_core_modules_need_no_extra() -> None:
    code = (
        "import sys, dnetcrawl, dnetcrawl.engines.cdp, "
        "dnetcrawl.queues.local, dnetcrawl.stores.localfs, dnetcrawl.worker; "
        f"print([m for m in {sorted(d for _, d in OPTIONAL_MODULES.values())}"
        " if m in sys.modules])"
    )
    imported = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )

    assert imported.stdout.strip() == "[]"
