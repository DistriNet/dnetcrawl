"""`ChromeBrowser` lifecycle and flags, with a fake Chrome binary, and with a
real one where Chrome's own behaviour matters."""

import asyncio
import http.server
import json
import os
import pathlib
import sys
import tempfile
import threading
from collections.abc import Iterator
from typing import Any, Literal

import pytest
from real_chrome import navigate_and_wait, real_chrome

from dnetcrawl import CapabilityError
from dnetcrawl.browsers.capability import ChromiumDebugPipe, ChromiumDebugPort
from dnetcrawl.browsers.chrome import ChromeBrowser, ChromeOptions
from dnetcrawl.browsers.process import ProcessError
from dnetcrawl.protocols.cdp import Connection, PipeTransport, TargetType

# Writes a file to its profile, listens on its debugging port and says so
# like Chrome does.
FAKE_CHROME = f"""#!{sys.executable}
import pathlib, signal, socket, sys
args = dict(arg.split("=", 1) for arg in sys.argv[1:] if "=" in arg)
pathlib.Path(args["--user-data-dir"], "profile").write_text("x")
server = socket.create_server(("127.0.0.1", int(args["--remote-debugging-port"])))
port = server.getsockname()[1]
print("Some other output", file=sys.stderr)
print(f"DevTools listening on ws://127.0.0.1:{{port}}/devtools/browser/abc", file=sys.stderr, flush=True)
signal.pause()
"""


# Answers every command on its debugging pipe, like Chrome does.
FAKE_PIPE_CHROME = f"""#!{sys.executable}
import json, os
buffer = b""
while chunk := os.read(3, 65536):
    buffer += chunk
    *messages, buffer = buffer.split(b"\\0")
    for raw in messages:
        answer = {{"id": json.loads(raw)["id"], "result": {{"targetInfos": []}}}}
        os.write(4, json.dumps(answer).encode() + b"\\0")
"""


# Saves its flags to its profile, then answers like FAKE_PIPE_CHROME.
FLAGS_CHROME = f"""#!{sys.executable}
import json, pathlib, sys
args = dict(arg.split("=", 1) for arg in sys.argv[1:] if "=" in arg)
flags = pathlib.Path(args["--user-data-dir"], "flags.json")
flags.write_text(json.dumps(sys.argv[1:]))
""" + FAKE_PIPE_CHROME.split("\n", 1)[1]


# Runs, but never answers on its debugging pipe.
SILENT_CHROME = f"""#!{sys.executable}
import signal
signal.pause()
"""


@pytest.fixture
def profiles(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> pathlib.Path:
    """Where temporary profiles are created."""
    profiles = tmp_path / "tmp"
    profiles.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(profiles))
    return profiles


def fake_chrome(
    tmp_path: pathlib.Path, data_directory: str | None = None
) -> ChromeBrowser:
    binary = tmp_path / "chrome"
    binary.write_text(FAKE_CHROME)
    binary.chmod(0o755)
    return ChromeBrowser(
        ChromeOptions(
            binary_location=str(binary), data_directory=data_directory
        )
    )


def open_fds() -> list[str]:
    """This process's open fds. Unrelated ones may close meanwhile."""
    return os.listdir("/dev/fd")


async def test_debug_port_is_picked_by_chrome(
    tmp_path: pathlib.Path, profiles: pathlib.Path
) -> None:
    browser = fake_chrome(tmp_path)
    with pytest.raises(CapabilityError, match="has no ChromiumDebugPort"):
        browser.capability(ChromiumDebugPort)

    async with browser, fake_chrome(tmp_path) as other:
        port = browser.capability(ChromiumDebugPort)
        assert port.ws_url == f"ws://127.0.0.1:{port.port}/devtools/browser/abc"
        assert port.port != other.capability(ChromiumDebugPort).port
        _, writer = await asyncio.open_connection(port.host, port.port)
        writer.close()


async def test_debug_pipe_reaches_chrome(
    tmp_path: pathlib.Path, profiles: pathlib.Path
) -> None:
    binary = tmp_path / "chrome"
    binary.write_text(FAKE_PIPE_CHROME)
    binary.chmod(0o755)
    browser = ChromeBrowser(
        ChromeOptions(binary_location=str(binary), debug_transport="pipe")
    )
    fds = open_fds()

    async with browser:
        pipe = browser.capability(ChromiumDebugPipe)
        async with Connection(PipeTransport(pipe.read_fd, pipe.write_fd)) as c:
            assert await c.targets() == []

    # Our ends are closed with the browser.
    assert set(open_fds()) <= set(fds)


async def test_pipe_browser_is_ready_once_it_answers(
    tmp_path: pathlib.Path, profiles: pathlib.Path
) -> None:
    binary = tmp_path / "chrome"
    binary.write_text(SILENT_CHROME)
    binary.chmod(0o755)
    browser = ChromeBrowser(
        ChromeOptions(
            binary_location=str(binary),
            debug_transport="pipe",
            browser_ready_timeout=0,  # It never answers anyway.
        )
    )
    fds = open_fds()

    with pytest.raises(TimeoutError, match="Browser not ready"):
        async with browser:
            pytest.fail("body never runs")

    assert set(open_fds()) <= set(fds)


def test_port_needs_the_ws_transport() -> None:
    with pytest.raises(
        ValueError, match="only used by the 'ws' debug_transport"
    ):
        ChromeOptions(
            binary_location="chrome", debug_transport="pipe", debug_port=9222
        )


async def test_temporary_profile_is_removed_after_stop(
    tmp_path: pathlib.Path, profiles: pathlib.Path
) -> None:
    async with fake_chrome(tmp_path) as browser:
        assert browser.failure is None
        [profile] = profiles.iterdir()
        assert (profile / "profile").exists()

    assert str(browser.failure) == "Chrome was killed by SIGTERM"
    assert list(profiles.iterdir()) == []


async def test_configured_data_directory_is_kept(
    tmp_path: pathlib.Path, profiles: pathlib.Path
) -> None:
    data_dir = tmp_path / "profile"
    data_dir.mkdir()

    async with fake_chrome(tmp_path, data_directory=str(data_dir)):
        pass

    assert (data_dir / "profile").exists()
    assert list(profiles.iterdir()) == []  # No temporary profile either.


@pytest.mark.parametrize("transport", ["ws", "pipe"])
async def test_browser_exiting_while_starting_fails_fast(
    profiles: pathlib.Path, transport: Literal["ws", "pipe"]
) -> None:
    browser = ChromeBrowser(
        ChromeOptions(binary_location="false", debug_transport=transport)
    )
    fds = open_fds()

    # Not the `TimeoutError` of waiting `browser_ready_timeout` for it.
    with pytest.raises(ProcessError, match="exited before it was ready"):
        async with browser:
            pytest.fail("body never runs")

    assert set(open_fds()) <= set(fds)
    assert list(profiles.iterdir()) == []


async def chrome_flags(directory: pathlib.Path, **options: Any) -> list[str]:
    """The flags Chrome is started with, given `options`."""
    directory.mkdir(exist_ok=True)
    binary = directory / "chrome"
    binary.write_text(FLAGS_CHROME)
    binary.chmod(0o755)
    browser = ChromeBrowser(
        ChromeOptions(
            binary_location=str(binary),
            debug_transport="pipe",
            data_directory=str(directory),
            **options,
        )
    )
    async with browser:
        pass
    flags: list[str] = json.loads((directory / "flags.json").read_text())
    return flags


def features(flags: list[str], flag: str) -> list[str]:
    """The features of `flag` in `flags`."""
    [value] = [f.split("=", 1)[1] for f in flags if f.startswith(f"{flag}=")]
    return value.split(",")


async def test_configured_features_join_ours(tmp_path: pathlib.Path) -> None:
    flags = await chrome_flags(
        tmp_path / "chrome",
        disable_features=["Foo", "SkipListAccountsWithoutGaiaCookies"],
        enable_features=["Bar", "Translate"],
    )

    disabled = features(flags, "--disable-features")
    enabled = features(flags, "--enable-features")
    assert "Foo" in disabled
    assert "OptimizationHints" in disabled  # Ours.
    assert "Bar" in enabled
    # Configured ones win over ours.
    assert "Translate" not in disabled
    assert "Translate" in enabled
    assert "SkipListAccountsWithoutGaiaCookies" not in enabled
    assert "SkipListAccountsWithoutGaiaCookies" in disabled


@pytest.mark.parametrize("flag", ["--disable-features", "--enable-features"])
def test_feature_flags_need_their_option(flag: str) -> None:
    with pytest.raises(ValueError, match="option instead of"):
        ChromeOptions(binary_location="chrome", command_line_args=[f"{flag}=A"])


async def test_command_line_args_are_passed(tmp_path: pathlib.Path) -> None:
    flags = await chrome_flags(
        tmp_path / "chrome", command_line_args=["--lang=nl", "--foo"]
    )

    assert flags[-3:] == ["--lang=nl", "--foo", "about:blank"]


@pytest.mark.parametrize(
    ("options", "flag"),
    [
        ({"headless": True}, "--headless=new"),
        ({"no_sandbox": True}, "--no-sandbox"),
        ({"allow_popups": True}, "--disable-popup-blocking"),
        ({"background_networking": True}, "--disable-background-networking"),
        ({"background_networking": True}, "Translate"),
        ({"field_trials": True}, "--disable-field-trial-config"),
        ({"https_upgrades": False}, "HttpsUpgrades"),
        ({"software_webgl": False}, "--enable-unsafe-swiftshader"),
        ({"dev_shm": True}, "--disable-dev-shm-usage"),
    ],
)
async def test_options_toggle_their_flag(
    tmp_path: pathlib.Path, options: dict[str, Any], flag: str
) -> None:
    """`flag` is a flag, or a feature in `--disable-features`."""

    def has_flag(flags: list[str]) -> bool:
        return flag in flags or flag in features(flags, "--disable-features")

    default = await chrome_flags(tmp_path / "default")
    changed = await chrome_flags(tmp_path / "changed", **options)

    assert has_flag(default) != has_flag(changed)


async def test_chrome_starts_on_a_blank_page(tmp_path: pathlib.Path) -> None:
    flags = await chrome_flags(tmp_path / "chrome")

    assert flags[-1] == "about:blank"


@pytest.mark.parametrize(
    ("background_networking", "spellchecking"), [(False, False), (True, None)]
)
async def test_new_profile_spellchecks_only_with_background_networking(
    tmp_path: pathlib.Path,
    background_networking: bool,
    spellchecking: bool | None,
) -> None:
    await chrome_flags(
        tmp_path / "chrome", background_networking=background_networking
    )

    preferences = tmp_path / "chrome" / "Default" / "Preferences"
    if spellchecking is None:
        assert not preferences.exists()
    else:
        settings = json.loads(preferences.read_text())
        assert settings["browser"]["enable_spellchecking"] is spellchecking


async def test_existing_profile_settings_are_kept(
    tmp_path: pathlib.Path,
) -> None:
    preferences = tmp_path / "chrome" / "Default" / "Preferences"
    preferences.parent.mkdir(parents=True)
    preferences.write_text("{}")

    await chrome_flags(tmp_path / "chrome")

    assert preferences.read_text() == "{}"


async def test_real_chrome_opens_no_new_tab_page(chrome_binary: str) -> None:
    async with real_chrome(chrome_binary) as connection:
        targets = await connection.targets()

    assert [t.url for t in targets if t.type == TargetType.PAGE] == [
        "about:blank"
    ]


@pytest.mark.parametrize(("allow_popups", "popups"), [(False, 0), (True, 1)])
async def test_popups_open_only_when_allowed(
    chrome_binary: str, allow_popups: bool, popups: int
) -> None:
    opener = "data:text/html,<script>window.open('about:blank')</script>"
    async with (
        real_chrome(chrome_binary, allow_popups=allow_popups) as connection,
        connection.new_page() as page,
    ):
        await navigate_and_wait(page, opener)
        targets = await connection.targets()

    assert (
        len([t for t in targets if t.opener_id == page.target.target_id])
        == popups
    )


async def test_pages_dont_see_automation(chrome_binary: str) -> None:
    async with (
        real_chrome(chrome_binary) as connection,
        connection.new_page() as page,
    ):
        evaluated = await page.Runtime.evaluate(
            expression="[navigator.webdriver, 'webdriver' in navigator]",
            returnByValue=True,
        )

    # As in a regular Chrome.
    assert evaluated["result"]["value"] == [False, True]


async def test_chrome_runs_its_component_extensions(chrome_binary: str) -> None:
    extension = asyncio.Event()

    def check(url: str) -> None:
        if url.startswith("chrome-extension://"):
            extension.set()

    async def on_target(params: dict[str, Any]) -> None:
        check(params["targetInfo"]["url"])

    async with real_chrome(chrome_binary) as connection:
        # The connection discovers targets: new ones, and the ones before.
        connection.browser.Target.targetCreated = on_target
        for target in await connection.targets():
            check(target.url)
        # They start shortly after Chrome.
        async with asyncio.timeout(5):
            await extension.wait()


@pytest.fixture
def cross_site_page() -> Iterator[str]:
    """A page on localhost with an iframe from 127.0.0.1, another site."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            frame = f"http://127.0.0.1:{server.server_port}/frame"
            body = (
                f'<iframe src="{frame}"></iframe>' if self.path == "/" else ""
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 (the base class's name)
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://localhost:{server.server_port}/"
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(
    ("disable_features", "cross_site_frames"),
    [([], 1), (["SitePerProcess"], 0)],
)
async def test_configured_features_apply_with_ours(
    chrome_binary: str,
    cross_site_page: str,
    disable_features: list[str],
    cross_site_frames: int,
) -> None:
    async with (
        real_chrome(
            chrome_binary, disable_features=disable_features
        ) as connection,
        connection.new_page() as page,
    ):
        await navigate_and_wait(page, cross_site_page)
        targets = await connection.targets()

    # Site isolation gives the cross-site iframe a target of its own.
    frames = [t for t in targets if t.type == TargetType.IFRAME]
    assert len(frames) == cross_site_frames
