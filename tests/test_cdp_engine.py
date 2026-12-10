"""`CDPEngine`, with a fake Chrome binary on a debugging pipe, or a real one."""

import json
import pathlib
import re
import sys
import urllib.parse
from collections.abc import Awaitable, Iterator
from typing import Any, assert_type

import pytest
from target_site import PAGES, REPORTERS, Site

import dnetcrawl.browsers.chrome
import dnetcrawl.engines.cdp.scripts.disable_js  # noqa: F401 (registers "DisableJS")
from dnetcrawl import Entry
from dnetcrawl.browsers import BrowserExitedError
from dnetcrawl.engines import Output, engine_registry
from dnetcrawl.engines.cdp import (
    CDPContext,
    CDPData,
    CDPEngine,
    CDPEngineOptions,
    CDPScript,
    CDPScriptError,
    PageCrashedError,
    script_registry,
)
from dnetcrawl.engines.cdp.scripts.get_targets import GetTargets
from dnetcrawl.engines.cdp.scripts.network.get_cookies import GetCookies
from dnetcrawl.engines.cdp.scripts.network.get_requests import GetRequests
from dnetcrawl.engines.cdp.scripts.page.store_html import StoreHTML
from dnetcrawl.engines.cdp.scripts.page.take_screenshot import TakeScreenshot
from dnetcrawl.log.context import collect_event_fields
from dnetcrawl.protocols.cdp import CDPError, Session
from dnetcrawl.stores import to_document

# Answers the readiness check (target discovery, then `Browser.getVersion`),
# then exits on the next command.
CRASHING_CHROME = f"""#!{sys.executable}
import json, os
buffer = b""
for _ in range(2):
    while b"\\0" not in buffer:
        buffer += os.read(3, 65536)
    raw, buffer = buffer.split(b"\\0", 1)
    answer = {{"id": json.loads(raw)["id"], "result": {{}}}}
    os.write(4, json.dumps(answer).encode() + b"\\0")
os.read(3, 65536)
os._exit(3)
"""

# Keeps running, but fails every command.
REFUSING_CHROME = f"""#!{sys.executable}
import json, os
buffer = b""
while chunk := os.read(3, 65536):
    buffer += chunk
    *messages, buffer = buffer.split(b"\\0")
    for raw in messages:
        answer = {{"id": json.loads(raw)["id"], "error": {{"message": "no"}}}}
        os.write(4, json.dumps(answer).encode() + b"\\0")
"""

# Answers every command, and announces the page it creates as Chrome does.
ACCEPTING_CHROME = f"""#!{sys.executable}
import json, os
def send(message):
    os.write(4, json.dumps(message).encode() + b"\\0")
buffer = b""
while chunk := os.read(3, 65536):
    buffer += chunk
    *messages, buffer = buffer.split(b"\\0")
    for raw in messages:
        command = json.loads(raw)
        result = {{}}
        if command["method"] == "Target.createTarget":
            info = {{"targetId": "page", "type": "page", "title": "",
                     "url": "", "attached": True}}
            send({{"method": "Target.attachedToTarget",
                  "params": {{"sessionId": "tab", "targetInfo": info,
                             "waitingForDebugger": True}}}})
            result = {{"targetId": "page"}}
        elif command["method"] == "Target.getTargets":
            result = {{"targetInfos": []}}
        message = {{"id": command["id"], "result": result}}
        if "sessionId" in command:
            message["sessionId"] = command["sessionId"]
        send(message)
"""


class FakeScript(CDPScript[list[str]]):
    async def start(self, context: CDPContext) -> None:
        pass

    async def stop(self) -> list[str]:
        return ["collected"]

    def is_finished(self) -> bool:
        return True


@script_registry.register("test-collecting")
class CollectingScript(FakeScript):
    pass


@script_registry.register("test-script-error")
class ScriptErrorScript(FakeScript):
    async def stop(self) -> list[str]:
        raise CDPScriptError("unexpected page")


@script_registry.register("test-failing-stop")
class FailingStopScript(FakeScript):
    async def stop(self) -> list[str]:
        raise RuntimeError("script bug")


@script_registry.register("test-failing-start")
class FailingStartScript(FakeScript):
    async def start(self, context: CDPContext) -> None:
        raise RuntimeError("script bug")


def fake_chrome_engine(
    tmp_path: pathlib.Path, chrome: str, **options: Any
) -> CDPEngine:
    binary = tmp_path / "chrome"
    binary.write_text(chrome)
    binary.chmod(0o755)
    browser_options = {
        "binary_location": str(binary),
        "debug_transport": "pipe",
    }
    config: dict[str, Any] = {"scripts": {}, **options}
    return CDPEngine(
        CDPEngineOptions(
            browser="chrome", browser_options=browser_options, **config
        )
    )


def run_scripts(*names: str) -> dict[str, Any]:
    """Options to run the scripts `names`, without waiting for a load."""
    return {"scripts": dict.fromkeys(names), "script_timeout": 0}


async def test_browser_exiting_fails_the_visit_with_its_exit(
    tmp_path: pathlib.Path,
) -> None:
    async with fake_chrome_engine(tmp_path, CRASHING_CHROME) as started:
        with pytest.raises(
            BrowserExitedError, match="Chrome exited with code 3"
        ):
            await started.execute(Entry("https://example.com"))


async def test_browser_start_time_is_added_to_the_event_fields(
    tmp_path: pathlib.Path,
) -> None:
    with collect_event_fields() as fields:
        async with fake_chrome_engine(tmp_path, REFUSING_CHROME):
            pass

    assert isinstance(fields["cdp"]["browser_start_ms"], int)


async def test_other_errors_are_kept_while_the_browser_runs(
    tmp_path: pathlib.Path,
) -> None:
    async with fake_chrome_engine(tmp_path, REFUSING_CHROME) as started:
        # Grouped by the connection's tasks, as the worker expects.
        with pytest.RaisesGroup(pytest.RaisesExc(CDPError, match="no")):
            await started.execute(Entry("https://example.com"))


def test_engine_is_registered_as_cdp() -> None:
    config: dict[str, object] = {
        "browser": "chrome",
        "browser_options": None,
        "scripts": {},
    }

    assert isinstance(engine_registry.create("cdp", config), CDPEngine)


async def test_a_script_error_only_fails_the_script(
    tmp_path: pathlib.Path,
) -> None:
    options = run_scripts("test-collecting", "test-script-error")
    async with fake_chrome_engine(
        tmp_path, ACCEPTING_CHROME, **options
    ) as started:
        result = await started.execute(Entry("https://example.com"))

    assert result.get(CollectingScript) == Output(
        CollectingScript, ["collected"]
    )
    assert result.get(ScriptErrorScript) == Output(
        ScriptErrorScript, error="unexpected page", finished=False
    )
    cdp = result.get(CDPEngine)
    assert cdp is not None
    assert cdp.data is not None
    assert set(cdp.data["timings"]) == {"navigate", "load", "finished", "exit"}
    assert set(result.scripts) == {"test-collecting", "test-script-error"}


@pytest.mark.parametrize("script", ["test-failing-start", "test-failing-stop"])
async def test_other_script_errors_fail_the_run(
    tmp_path: pathlib.Path, script: str
) -> None:
    options = run_scripts("test-collecting", script)
    async with fake_chrome_engine(
        tmp_path, ACCEPTING_CHROME, **options
    ) as started:
        with pytest.RaisesGroup(
            pytest.RaisesExc(RuntimeError, match="script bug"),
            allow_unwrapped=True,
            flatten_subgroups=True,
        ):
            await started.execute(Entry("https://example.com"))


@pytest.mark.parametrize(
    ("script", "cls"),
    [
        ("test-failing-start", FailingStartScript),
        ("test-failing-stop", FailingStopScript),
    ],
)
async def test_isolated_script_errors_only_fail_the_script(
    tmp_path: pathlib.Path, script: str, cls: type[FakeScript]
) -> None:
    options = run_scripts("test-collecting", script)
    async with fake_chrome_engine(
        tmp_path, ACCEPTING_CHROME, isolate_script_errors=True, **options
    ) as started:
        result = await started.execute(Entry("https://example.com"))

    assert result.get(CollectingScript) == Output(
        CollectingScript, ["collected"]
    )
    assert result.get(cls) == Output(
        cls, error="RuntimeError('script bug')", finished=False
    )


async def test_stored_result_parses_back(tmp_path: pathlib.Path) -> None:
    options = run_scripts("test-collecting", "test-script-error")
    async with fake_chrome_engine(
        tmp_path, ACCEPTING_CHROME, **options
    ) as started:
        result = await started.execute(Entry("https://example.com"))
    stored = json.loads(json.dumps(to_document(result)[0]))

    parsed = CDPEngine.parse_result(stored)

    assert_type(parsed.get(CDPEngine), Output[CDPData] | None)
    assert parsed.engine == result.engine
    assert parsed.scripts == result.scripts


def report_name(params: dict[str, Any]) -> str | None:
    """The report a request sends, if it is one of `target_site`'s."""
    url: str = params["request"]["url"]
    path = urllib.parse.urlsplit(url).path
    return path[3:] if path.startswith("/r/") else None


@script_registry.register("test-every-session")
class EverySessionScript(CDPScript[dict[str, str]]):
    """Which session sent each report: `tab`, or the type of its target."""

    async def start(self, context: CDPContext) -> None:
        self.tab = context.tab
        self.reports: dict[str, str] = {}
        context.for_each_session(self.setup)

    def setup(self, session: Session) -> None:
        async def on_request(params: dict[str, Any]) -> None:
            if name := report_name(params):
                where = "tab" if session is self.tab else session.target.type
                self.reports[name] = where

        session.Network.requestWillBeSent = on_request

    async def stop(self) -> dict[str, str]:
        return self.reports

    def is_finished(self) -> bool:
        return set(self.reports) == REPORTERS


@script_registry.register("test-tab-only")
class TabOnlyScript(CDPScript[list[str]]):
    """The reports the tab's own session sees."""

    async def start(self, context: CDPContext) -> None:
        self.reports: list[str] = []

        async def on_request(params: dict[str, Any]) -> None:
            if name := report_name(params):
                self.reports.append(name)

        context.tab.Network.requestWillBeSent = on_request

    async def stop(self) -> list[str]:
        return self.reports

    def is_finished(self) -> bool:
        return True


@script_registry.register("test-visibility")
class VisibilityScript(FakeScript):
    """Whether the tab is visible and focused, once it stops."""

    async def start(self, context: CDPContext) -> None:
        self.tab = context.tab

    async def stop(self) -> list[str]:
        response = await self.tab.Runtime.evaluate(
            expression="[document.visibilityState, String(document.hasFocus())]",
            returnByValue=True,
        )
        result: list[str] = response["result"]["value"]
        return result


@script_registry.register("test-bad-setup")
class BadSetupScript(FakeScript):
    async def start(self, context: CDPContext) -> None:
        context.for_each_session(self.setup)

    def setup(self, session: Session) -> Iterator[Awaitable[object]]:
        # Workers have no DOM.
        yield session.DOM.enable()


@script_registry.register("test-crash")
class CrashScript(CDPScript[list[str]]):
    """Crashes the session that sends the `crash` report, with its process.

    Returns the sessions that saw a crash, as `tab` or their target type.
    """

    crash: str

    async def start(self, context: CDPContext) -> None:
        self.tab = context.tab
        self.crashed: list[str] = []
        context.for_each_session(self.setup)

    def setup(self, session: Session) -> None:
        where = "tab" if session is self.tab else session.target.type

        async def on_request(params: dict[str, Any]) -> None:
            if report_name(params) == self.crash:
                # It never answers.
                _ = session.Page.crash()

        async def on_crash(_: dict[str, Any]) -> None:
            self.crashed.append(where)

        session.Network.requestWillBeSent = on_request
        session.Inspector.targetCrashed = on_crash

    async def stop(self) -> list[str]:
        return self.crashed

    def is_finished(self) -> bool:
        return bool(self.crashed)


@script_registry.register("test-crash-tab")
class CrashTabScript(CrashScript):
    crash = "page"


@script_registry.register("test-crash-iframe")
class CrashIframeScript(CrashScript):
    # The cross-site one, in a process of its own.
    crash = "frame"


def real_engine(
    chrome_binary: str,
    *scripts: str,
    script_options: dict[str, Any] | None = None,
) -> CDPEngine:
    browser_options = {
        "binary_location": chrome_binary,
        "debug_transport": "pipe",
        "headless": True,
        # For the site's popups.
        "allow_popups": True,
    }
    return CDPEngine(
        CDPEngineOptions(
            browser="chrome",
            browser_options=browser_options,
            scripts={s: (script_options or {}).get(s) for s in scripts},
            script_timeout=10,
        )
    )


async def test_scripts_see_every_session_or_only_the_tab(
    chrome_binary: str, site: Site
) -> None:
    started = real_engine(chrome_binary, "test-every-session", "test-tab-only")
    with collect_event_fields() as fields:
        async with started:
            result = await started.execute(Entry(site.url))

    every_session = result.get(EverySessionScript)
    tab_only = result.get(TabOnlyScript)
    assert every_session is not None
    assert tab_only is not None
    assert every_session.data == {
        "page": "tab",
        "frame": "iframe",
        "nested-frame": "iframe",
        "worker": "worker",
        "frame-worker": "worker",
        "service-worker": "service_worker",
        "popup": "page",
        "popup-worker": "worker",
        "nested-popup": "page",
        "shared-worker": "shared_worker",
    }
    assert tab_only.data == ["page"]
    assert fields["cdp"]["targets_attached"] == {
        "iframe": 2,
        "worker": 3,
        "service_worker": 1,
        "page": 2,
        "shared_worker": 1,
    }
    assert fields["cdp"]["targets_crashed"] == {}


async def test_targets_form_a_tree(chrome_binary: str, site: Site) -> None:
    # `test-every-session` finishes once every target reported.
    started = real_engine(chrome_binary, "GetTargets", "test-every-session")
    async with started:
        result = await started.execute(Entry(site.url))

    output = result.get(GetTargets)
    assert output is not None
    assert output.data is not None
    where = {
        t["id"]: (t["type"], urllib.parse.urlsplit(t["url"]).path)
        for t in output.data
    }
    tree = {
        where[t["id"]]: (
            t["parent"] and where[t["parent"]],
            t["opener"] and where[t["opener"]],
        )
        for t in output.data
    }
    page = ("page", "/")
    frame = ("iframe", "/frame")
    popup = ("page", "/popup")
    # Each target: (its parent, its opener).
    assert tree == {
        page: (None, None),
        frame: (page, None),
        ("iframe", "/nested-frame"): (frame, None),
        ("worker", "/frame-worker.js"): (frame, None),
        ("worker", "/worker.js"): (page, None),
        ("service_worker", "/service-worker.js"): (page, None),
        popup: (None, page),
        ("worker", "/popup-worker.js"): (popup, None),
        ("page", "/nested-popup"): (None, popup),
        ("shared_worker", "/shared-worker.js"): (None, None),
    }
    assert not any(t["crashed"] for t in output.data)


async def test_requests_and_html_are_kept_per_target(
    chrome_binary: str, site: Site
) -> None:
    started = real_engine(
        chrome_binary,
        "GetRequests",
        "StoreHTML",
        "GetTargets",
        "test-every-session",
        script_options={
            "GetRequests": {"all_targets": True},
            "StoreHTML": {"all_documents": True},
        },
    )
    async with started:
        result = await started.execute(Entry(site.url))

    targets = result.get(GetTargets)
    requests = result.get(GetRequests)
    html = result.get(StoreHTML)
    assert targets is not None
    assert targets.data is not None
    assert requests is not None
    assert requests.data is not None
    assert html is not None
    assert html.data is not None
    where = {
        t["id"]: (t["type"], urllib.parse.urlsplit(t["url"]).path)
        for t in targets.data
    }
    reports: dict[str, set[tuple[str, str]]] = {}
    for request in requests.data:
        path = urllib.parse.urlsplit(request["hops"][0]["url"]).path
        if path.startswith("/r/"):
            reports.setdefault(path[3:], set()).add(where[request["target"]])
    assert reports == {
        "page": {("page", "/")},
        "worker": {("worker", "/worker.js")},
        "service-worker": {("service_worker", "/service-worker.js")},
        "frame": {("iframe", "/frame")},
        "frame-worker": {("worker", "/frame-worker.js")},
        "nested-frame": {("iframe", "/nested-frame")},
        "popup": {("page", "/popup")},
        "popup-worker": {("worker", "/popup-worker.js")},
        "nested-popup": {("page", "/nested-popup")},
        "shared-worker": {("shared_worker", "/shared-worker.js")},
    }
    # Each frame's document, wherever it runs, once, in a tree of frames.
    assert len({s["frame"] for s in html.data}) == len(html.data)
    url = {s["frame"]: s["url"] for s in html.data}
    frames = {
        urllib.parse.urlsplit(s["url"]).path: (
            where[s["target"]][0],
            s["parent_frame"]
            and urllib.parse.urlsplit(url[s["parent_frame"]]).path,
        )
        for s in html.data
    }
    assert frames == {
        "/": ("page", None),
        "srcdoc": ("page", "/"),
        "/frame": ("iframe", "/"),
        "/nested-frame": ("iframe", "/frame"),
        "/popup": ("page", None),
        "/nested-popup": ("page", None),
    }
    pages = {
        urllib.parse.urlsplit(s["url"]).path: s["html"].read_bytes()
        for s in html.data
    }
    assert b"<p>same-site</p>" in pages["srcdoc"]
    assert b"/r/nested-frame" in pages["/nested-frame"]


async def test_bodies_of_every_target_are_stored(
    chrome_binary: str, site: Site
) -> None:
    started = real_engine(
        chrome_binary,
        "GetRequests",
        "test-every-session",
        script_options={
            "GetRequests": {
                "all_targets": True,
                "body_mime_types": ["text/html", "text/javascript"],
            },
        },
    )
    async with started:
        result = await started.execute(Entry(site.url))

    requests = result.get(GetRequests)
    assert requests is not None
    assert requests.error is None
    assert requests.data is not None
    bodies: dict[str, list[bytes | None]] = {}
    for request in requests.data:
        final = request["hops"][-1]
        path = urllib.parse.urlsplit(final["url"]).path
        if final["response"] is not None:
            body = final["response"]["body"]
            content = None if body is None else body.read_bytes()
            bodies.setdefault(path, []).append(content)
    port = urllib.parse.urlsplit(site.url).port
    expected = {
        path: [content.replace("{port}", str(port)).encode()]
        for path, (_, content) in PAGES.items()
    }
    assert {p: bodies.get(p) for p in expected} == expected
    # Bodies of other MIME types aren't stored.
    assert all(
        bodies[p] == [None] * len(bodies[p]) for p in bodies if p not in PAGES
    )


async def test_cookies_and_screenshots_are_taken(
    chrome_binary: str, site: Site
) -> None:
    started = real_engine(
        chrome_binary,
        "GetCookies",
        "TakeScreenshot",
        script_options={"TakeScreenshot": {"full_page": True}},
    )
    async with started:
        result = await started.execute(Entry(site.url))

    cookies = result.get(GetCookies)
    assert cookies is not None
    assert cookies.data is not None
    assert [(c["name"], c["value"]) for c in cookies.data] == [("page", "1")]
    screenshots = result.get(TakeScreenshot)
    assert screenshots is not None
    assert screenshots.data is not None
    sizes = {}
    for kind in ("viewport", "full_page"):
        file = screenshots.data[kind]
        assert file is not None
        png = file.read_bytes()
        assert png.startswith(b"\x89PNG")
        sizes[kind] = int.from_bytes(png[16:20]), int.from_bytes(png[20:24])
    assert sizes["full_page"][1] >= sizes["viewport"][1]


async def test_tab_stays_visible_behind_its_popups(
    chrome_binary: str, site: Site
) -> None:
    # `test-every-session` finishes once the popups reported.
    started = real_engine(
        chrome_binary, "test-visibility", "test-every-session"
    )
    async with started:
        result = await started.execute(Entry(site.url))

    visibility = result.get(VisibilityScript)
    assert visibility is not None
    assert visibility.data == ["visible", "true"]


async def test_failing_setup_only_fails_its_script(
    chrome_binary: str, site: Site
) -> None:
    started = real_engine(chrome_binary, "test-every-session", "test-bad-setup")
    async with started:
        result = await started.execute(Entry(site.url))

    every_session = result.get(EverySessionScript)
    assert every_session is not None
    assert every_session.data is not None
    assert set(every_session.data) == REPORTERS
    failed = result.get(BadSetupScript)
    assert failed is not None
    assert failed.error is not None
    assert re.match(r"Setting up a \w*worker session failed", failed.error)


async def test_javascript_is_disabled_in_every_frame(
    chrome_binary: str, site: Site
) -> None:
    started = real_engine(chrome_binary, "DisableJS")
    with collect_event_fields() as fields:
        async with started:
            await started.execute(Entry(site.url))

    assert site.reports == {}
    # The frames load, without their workers.
    assert fields["cdp"]["targets_attached"] == {"iframe": 2}


async def test_javascript_can_be_disabled_in_only_the_tab(
    chrome_binary: str, site: Site
) -> None:
    options = {"DisableJS": {"only_tab": True}}
    started = real_engine(chrome_binary, "DisableJS", script_options=options)
    async with started:
        await started.execute(Entry(site.url))

    assert "page" not in site.reports
    # The cross-site iframe, in a process of its own.
    assert "frame" in site.reports


async def test_a_crashed_iframe_does_not_fail_the_run(
    chrome_binary: str, site: Site
) -> None:
    started = real_engine(chrome_binary, "test-crash-iframe")
    with collect_event_fields() as fields:
        async with started:
            result = await started.execute(Entry(site.url))

    crashed = result.get(CrashIframeScript)
    assert crashed is not None
    assert crashed.data == ["iframe"]
    assert fields["cdp"]["targets_crashed"] == {"iframe": 1}


async def test_a_crashed_tab_fails_the_run(
    chrome_binary: str, site: Site
) -> None:
    started = real_engine(chrome_binary, "test-crash-tab")
    async with started:
        with pytest.RaisesGroup(PageCrashedError):
            await started.execute(Entry(site.url))
