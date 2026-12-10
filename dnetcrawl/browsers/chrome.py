import asyncio
import contextlib
import dataclasses
import json
import os
import re
import urllib.parse
from collections.abc import Iterable, Mapping
from typing import Literal

from dnetcrawl.browsers.base import (
    Browser,
    BrowserExitedError,
    browser_registry,
    default_browser_executable,
)
from dnetcrawl.browsers.capability import (
    ChromiumDebugPipe,
    ChromiumDebugPort,
)
from dnetcrawl.browsers.directory import TemporaryDirectory
from dnetcrawl.browsers.process import Process, ProcessError, describe_exit
from dnetcrawl.capability import Capability
from dnetcrawl.protocols.cdp import (
    CDPConnectionClosedError,
    CDPError,
    Connection,
    PipeTransport,
)
from dnetcrawl.registry import Configured


@dataclasses.dataclass
class ChromeOptions:
    binary_location: str = dataclasses.field(
        default_factory=default_browser_executable
    )
    debug_transport: Literal["ws", "pipe"] = "ws"
    # Only for the "ws" transport; 0 lets Chrome pick a free port.
    debug_port: int = 0
    # Kept when the browser stops; `None` uses a temporary one.
    data_directory: str | None = None
    # Appended to Chrome's command line, after ours.
    command_line_args: list[str] = dataclasses.field(default_factory=list)
    # Chrome features to turn off or on, besides ours. These win over ours.
    disable_features: list[str] = dataclasses.field(default_factory=list)
    enable_features: list[str] = dataclasses.field(default_factory=list)
    # Required without a display.
    headless: bool = False
    # Turns off Chrome's OS-level sandbox; needed to run as root.
    no_sandbox: bool = False
    # Lets pages open popups without a click.
    allow_popups: bool = False
    # Chrome's own requests, see the `BACKGROUND_NETWORKING_*` settings.
    background_networking: bool = False
    # Experiments from Chromium's testing config, which Chrome for Testing and
    # Chromium builds turn on. Off, they run with Chrome's default features.
    field_trials: bool = False
    # Loads `http://` pages over HTTPS when the site supports it.
    https_upgrades: bool = True
    # WebGL through SwiftShader when there is no GPU. Off by default in Chrome:
    # SwiftShader is less hardened against malicious pages.
    software_webgl: bool = True
    # Shared memory in /dev/shm instead of /tmp. A too small /dev/shm crashes
    # pages.
    dev_shm: bool = False
    window_size: tuple[int, int] = (1366, 768)
    # Seconds until Chrome takes DevTools commands.
    browser_ready_timeout: int = 15
    debug_logging: bool = False

    def __post_init__(self) -> None:
        if self.debug_transport != "ws" and self.debug_port != 0:
            raise ValueError(
                "debug_port is only used by the 'ws' debug_transport"
            )
        for arg in self.command_line_args:
            flag = arg.partition("=")[0]
            if flag in FEATURE_FLAGS:
                # Chrome only applies the last of each, so ours would be lost.
                option = flag.removeprefix("--").replace("-", "_")
                raise ValueError(f"Use the {option} option instead of {flag}")


# Printed once the debugging websocket accepts connections.
DEVTOOLS_LISTENING = re.compile(r"^DevTools listening on (ws://\S+)")

# Turn off most of Chrome's own requests.
BACKGROUND_NETWORKING_FLAGS = (
    # Safe Browsing list and extension updates, among others.
    "--disable-background-networking",
    # No updates of the components in chrome://components.
    "--disable-component-update",
)

# Features with requests of their own, which the flags above leave on.
# Chrome ignores names it doesn't know.
BACKGROUND_NETWORKING_FEATURES = (
    # The optimization guide: hints and models downloaded from Google.
    # TODO: cache its models in the image instead?
    "OptimizationHints",
    "OptimizationTargetPrediction",
    # Its model downloads, until Chrome 139.
    "OptimizationGuideModelDownloading",
    # Asks Google about each form on a page.
    "AutofillServerCommunication",
    # Offers to translate pages, through Google.
    "Translate",
    # Looks for Cast devices on the local network.
    "MediaRouter",
    # Asks Google for the time.
    "NetworkTimeServiceQuerying",
    # Asks Google whether the search AI Mode is available.
    "AimEnabled",
    # Connects to the default search engine ahead of use.
    "PreconnectToSearch",
)

BACKGROUND_NETWORKING_ENABLED_FEATURES = (
    # No Google account lookup without a Google sign-in.
    "SkipListAccountsWithoutGaiaCookies",
)

# Settings of a new profile, for which there is no flag.
BACKGROUND_NETWORKING_PREFERENCES = {
    # No spellcheck dictionary downloaded from Google for each new profile
    # (macOS uses its own).
    "browser": {"enable_spellchecking": False},
}

# Chrome only applies the last of each.
FEATURE_FLAGS = ("--disable-features", "--enable-features")


@browser_registry.register("chrome")
class ChromeBrowser(Browser, Configured[ChromeOptions]):
    __process: Process | None = None
    __devtools: ChromiumDebugPort | ChromiumDebugPipe | None = None

    def _capabilities(self) -> Iterable[Capability]:
        return () if self.__devtools is None else (self.__devtools,)

    @property
    def failure(self) -> BrowserExitedError | None:
        code = self.__process.returncode if self.__process else None
        if code is None:
            return None
        return BrowserExitedError(f"Chrome {describe_exit(code)}")

    async def _start(self) -> None:
        data_dir = self.config.data_directory
        if data_dir is None:
            directory = TemporaryDirectory(prefix="dnetcrawl3-chrome-")
            await self.start_child(directory)
            data_dir = directory.path
        if not self.config.background_networking:
            await asyncio.to_thread(
                _set_new_profile_preferences,
                data_dir,
                BACKGROUND_NETWORKING_PREFERENCES,
            )
        try:
            async with asyncio.timeout(self.config.browser_ready_timeout):
                if self.config.debug_transport == "pipe":
                    self.__devtools = await self.__start_with_pipe(data_dir)
                else:
                    self.__devtools = await self.__start_with_ws(data_dir)
        except TimeoutError:
            raise TimeoutError(
                f"Browser not ready after {self.config.browser_ready_timeout} s"
            ) from None

    async def __run_chrome(
        self,
        data_dir: str,
        debug_flag: str,
        ready_line: re.Pattern[str] | None = None,
        fds: Mapping[int, int] | None = None,
    ) -> Process:
        self.__process = Process(
            self.__command(data_dir, debug_flag),
            "chrome",
            ready_line=ready_line,
            fds=fds,
        )
        await self.start_child(self.__process)
        return self.__process

    async def __start_with_ws(self, data_dir: str) -> ChromiumDebugPort:
        process = await self.__run_chrome(
            data_dir,
            f"--remote-debugging-port={self.config.debug_port}",
            ready_line=DEVTOOLS_LISTENING,
        )
        ws_url = process.ready_match[1]
        url = urllib.parse.urlsplit(ws_url)
        assert url.hostname, ws_url
        assert url.port, ws_url
        return ChromiumDebugPort(url.hostname, url.port, ws_url)

    async def __start_with_pipe(self, data_dir: str) -> ChromiumDebugPipe:
        commands_read, commands_write = os.pipe()
        messages_read, messages_write = os.pipe()
        pipe = ChromiumDebugPipe(read_fd=messages_read, write_fd=commands_write)
        try:
            try:
                await self.__run_chrome(
                    data_dir,
                    "--remote-debugging-pipe",
                    # Chrome reads commands from fd 3 and writes messages to fd 4.
                    fds={3: commands_read, 4: messages_write},
                )
            finally:
                # Chrome's ends; open here, they would keep the pipes open after
                # Chrome exits.
                os.close(commands_read)
                os.close(messages_write)

            # Chrome prints nothing once ready: it answers instead.
            try:
                # Its own connection: nothing is left on the pipe for the next.
                transport = PipeTransport(pipe.read_fd, pipe.write_fd)
                async with Connection(transport) as connection:
                    # An error answer also means it's ready.
                    with contextlib.suppress(CDPError):
                        await connection.browser.Browser.getVersion()
            except* CDPConnectionClosedError as e:
                raise ProcessError(
                    f"'{self.config.binary_location}' exited before it was ready"
                ) from e
        except BaseException:
            # Our ends: `_stop` only closes them once they are the capability.
            os.close(pipe.read_fd)
            os.close(pipe.write_fd)
            raise
        return pipe

    async def _stop(self) -> None:
        if isinstance(self.__devtools, ChromiumDebugPipe):
            os.close(self.__devtools.read_fd)
            os.close(self.__devtools.write_fd)
        # Their numbers may be reused once closed.
        self.__devtools = None

    def __command(self, data_dir: str, debug_flag: str) -> list[str]:
        width, height = self.config.window_size
        command = [
            self.config.binary_location,
            f"--user-data-dir={data_dir}",
            debug_flag,
            # The page's viewport is smaller by Chrome's UI.
            f"--window-size={width},{height}",
            # One CSS pixel per screen pixel, on any display.
            "--force-device-scale-factor=1",
            # The same colours on every machine.
            "--force-color-profile=srgb",
            # No welcome pages and dialogs of a new profile.
            "--no-first-run",
            "--no-default-browser-check",
            # Some versions ask for a search engine in the EU, despite
            # `--no-first-run`.
            "--disable-search-engine-choice-screen",
            # A fake macOS keychain, which never prompts.
            "--use-mock-keychain",
            # No Linux keyring (GNOME Keyring, KWallet), which may prompt.
            "--password-store=basic",
            # Pages can't tell it's muted.
            "--mute-audio",
            # `navigator.webdriver` stays false, as in a regular Chrome; DevTools
            # would make it true, which tells pages a program controls Chrome.
            "--disable-blink-features=AutomationControlled",
            # Hidden pages keep full-speed timers ...
            "--disable-background-timer-throttling",
            # ... count as visible when covered by another window ...
            "--disable-backgrounding-occluded-windows",
            # ... and keep their process's priority.
            "--disable-renderer-backgrounding",
        ]
        disabled_features = [
            # Shows a warning on HTTP pages once Chrome decides the user
            # mostly visits HTTPS ones.
            "HttpsFirstBalancedModeAutoEnable",
        ]
        enabled_features: list[str] = []

        if self.config.allow_popups:
            # Popups open without a click.
            command += ["--disable-popup-blocking"]

        if not self.config.background_networking:
            command += BACKGROUND_NETWORKING_FLAGS
            disabled_features += BACKGROUND_NETWORKING_FEATURES
            enabled_features += BACKGROUND_NETWORKING_ENABLED_FEATURES

        if not self.config.field_trials:
            # No experiments from Chromium's testing config.
            command += ["--disable-field-trial-config"]

        if not self.config.https_upgrades:
            # `http://` pages stay on HTTP.
            disabled_features += ["HttpsUpgrades"]

        if self.config.software_webgl:
            # WebGL through SwiftShader when there is no GPU.
            command += ["--enable-unsafe-swiftshader"]

        if not self.config.dev_shm:
            # Shared memory in /tmp instead of /dev/shm.
            command += ["--disable-dev-shm-usage"]

        if self.config.debug_logging:
            # Chrome's logs, to stderr, which `Process` logs.
            command += ["--enable-logging=stderr", "--v=1"]

        if self.config.no_sandbox:
            # No OS-level sandbox around Chrome's processes.
            command += ["--no-sandbox"]

        if self.config.headless:
            # The same mode on every version: before Chrome 132, a plain
            # `--headless` meant the old headless mode.
            command += ["--headless=new"]

        # The configured features win over ours.
        enable, disable = (
            self.config.enable_features,
            self.config.disable_features,
        )
        disabled_features = [f for f in disabled_features if f not in enable]
        enabled_features = [f for f in enabled_features if f not in disable]
        disabled_features += disable
        enabled_features += enable
        if disabled_features:
            command += [f"--disable-features={','.join(disabled_features)}"]
        if enabled_features:
            command += [f"--enable-features={','.join(enabled_features)}"]

        command += self.config.command_line_args

        # The first page. Otherwise Chrome opens its New Tab page, which
        # loads from Google.
        command += ["about:blank"]

        return command


def _set_new_profile_preferences(data_dir: str, preferences: object) -> None:
    path = os.path.join(data_dir, "Default", "Preferences")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # An existing profile keeps its own. Chrome adds the rest to a new one's.
    with contextlib.suppress(FileExistsError), open(path, "x") as file:
        json.dump(preferences, file)
