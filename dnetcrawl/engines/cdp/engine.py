import asyncio
import collections
import dataclasses
import functools
import logging
import time
import warnings
from collections.abc import Awaitable, Callable, Iterator
from typing import Any, TypedDict

from dnetcrawl.browsers.base import Browser, browser_registry
from dnetcrawl.browsers.capability import ChromiumDebugPipe, ChromiumDebugPort
from dnetcrawl.command import Entry
from dnetcrawl.engines.base import (
    Engine,
    Output,
    PageError,
    Producer,
    Result,
    engine_registry,
)
from dnetcrawl.engines.cdp.script import (
    CDPContext,
    CDPScript,
    CDPScriptError,
    script_registry,
)
from dnetcrawl.log.context import add_event_fields
from dnetcrawl.protocols.cdp import (
    CDPConnectionClosedError,
    CDPError,
    Connection,
    JSONData,
    PipeTransport,
    Session,
    SessionSetup,
    TargetType,
    Transport,
    WebSocketTransport,
)
from dnetcrawl.registry import Configured, RawConfig

log = logging.getLogger(__name__)

# How long (in 50 ms steps) a broken connection waits for the browser's failure.
FAILURE_WAIT_STEPS = 20


@dataclasses.dataclass
class CDPEngineOptions:
    browser: str
    browser_options: RawConfig
    scripts: dict[str, RawConfig]
    # Wait for page load event before script timeout starts counting.
    force_wait_page_load: bool = False
    # Seconds to wait for the load event and all scripts to finish.
    script_timeout: int = 15
    # Raise `NavigationError` when `Page.navigate` returns an error.
    raise_navigation_error: bool = True
    # An unexpected error in a script (not a `CDPScriptError`) fails only that
    # script instead of the engine run.
    isolate_script_errors: bool = False


class Timings(TypedDict):
    """Seconds since navigating started."""

    # Until the page answered.
    navigate: float
    # Until its load event; 0 without one.
    load: float
    # Until the scripts finished, or their timeout.
    finished: float
    # Until the scripts stopped.
    exit: float


class CDPData(TypedDict):
    timings: Timings


class NavigationError(PageError):
    """The page didn't load."""


class PageCrashedError(PageError):
    """The page crashed (`Inspector.targetCrashed`)."""


def _script_setup(
    setup: SessionSetup,
    session: Session,
    fail: Callable[[Exception], object],
) -> Iterator[Awaitable[object]]:
    """A script's `setup` on `session`; it calls `fail` with what failed."""
    try:
        responses = list(setup(session) or ())
    except Exception as e:
        fail(e)
        return
    for response in responses:
        yield _checked(response, session, fail)


async def _checked(
    response: Awaitable[object],
    session: Session,
    fail: Callable[[CDPScriptError], object],
) -> None:
    try:
        await response
    except CDPError as e:
        if not session.detached:
            fail(
                CDPScriptError(
                    f"Setting up a {session.target.type} session failed: {e}"
                )
            )


@engine_registry.register("cdp")
class CDPEngine(Engine[CDPData], Configured[CDPEngineOptions]):
    # Created on start.
    browser: Browser
    __devtools: ChromiumDebugPipe | ChromiumDebugPort

    async def _start(self) -> None:
        self.browser = browser_registry.create(
            self.config.browser, self.config.browser_options
        )
        await self.start_child(self.browser)
        steps = self.browser.lifecycle
        add_event_fields(
            "cdp",
            browser_start_ms=round(
                (steps["started"] - steps["starting"]) * 1000
            ),
        )
        # Prefer the pipe: unlike a port, no other process can use it.
        self.__devtools = self.browser.capability(
            ChromiumDebugPipe, ChromiumDebugPort
        )

    def __transport(self) -> Transport:
        match self.__devtools:
            case ChromiumDebugPipe(read_fd=read_fd, write_fd=write_fd):
                return PipeTransport(read_fd, write_fd)
            case ChromiumDebugPort(ws_url=ws_url):
                return WebSocketTransport(ws_url)

    async def execute(self, entry: Entry) -> Result:
        try:
            return await self.__visit(entry.content)
        except* CDPConnectionClosedError as closed:
            # Raise the browser's failure as the reason the connection closed.
            if failure := await self.__browser_failure():
                raise failure from closed
            raise

    async def __browser_failure(self) -> Exception | None:
        """The browser's failure, if any. A crash breaks the connection
        shortly before `browser.failure` shows it."""
        for _ in range(FAILURE_WAIT_STEPS):
            if failure := self.browser.failure:
                return failure
            await asyncio.sleep(0.05)
        return None

    @classmethod
    def _script_producer(cls, name: str) -> type[Producer[Any]]:
        return script_registry.cls(name)

    def __failed_output(
        self, name: str, script: CDPScript[Any], error: Exception
    ) -> Output[Any]:
        """The output of `script`, which raised `error`; raises it again when it
        fails the engine run."""
        if isinstance(error, CDPScriptError):
            return Output(type(script), error=str(error), finished=False)
        if not self.config.isolate_script_errors:
            raise error
        log.warning("Script failed", exc_info=error, extra={"script": name})
        return Output(type(script), error=repr(error), finished=False)

    async def __visit(self, url: str) -> Result:
        timings: dict[str, float] = {}

        async with (
            Connection(self.__transport()) as connection,
            connection.new_page() as page,
        ):

            async def target_crash(_: JSONData) -> None:
                raise PageCrashedError("The page crashed")

            page.Inspector.targetCrashed = target_crash

            page_load_event = asyncio.Event()

            async def page_load_callback(_: dict[str, Any]) -> None:
                page_load_event.set()
                timings["load"] = time.time()
                log.debug("Page loaded")

            page.Page.loadEventFired = page_load_callback

            # `CDPContext.for_each_session` setups with their script's name,
            # and each script's first setup failure.
            setups: list[tuple[str, SessionSetup]] = []
            setup_failures: dict[str, Exception] = {}
            started = False

            def add_setup(name: str, setup: SessionSetup) -> None:
                if started:
                    raise RuntimeError("for_each_session only works in start")
                setups.append((name, setup))

            scripts: dict[str, CDPScript[Any]] = {}
            outputs: dict[str, Output[Any]] = {}
            for script_name, raw_options in self.config.scripts.items():
                script = script_registry.create(script_name, raw_options)
                context = CDPContext(
                    page, url, functools.partial(add_setup, script_name)
                )
                try:
                    await script.start(context)
                except Exception as e:
                    # Not started, so not stopped either.
                    outputs[script_name] = self.__failed_output(
                        script_name, script, e
                    )
                    continue
                scripts[script_name] = script

            if len(scripts) == 0:
                warnings.warn(
                    "CDPEngine has no scripts, so it collects nothing",
                    stacklevel=1,
                )

            started = True

            # Sessions besides the tab's, by target type.
            attached = collections.Counter[str]()
            crashed = collections.Counter[str]()

            async def child_crashed(session: Session, _: JSONData) -> None:
                # The page goes on without it.
                crashed[session.target.type] += 1
                log.warning(
                    "Target crashed",
                    extra={
                        "session_id": session.id,
                        "target_type": session.target.type,
                        "target_url": session.target.url,
                    },
                )

            def set_up_session(session: Session) -> Iterator[Awaitable[object]]:
                if session is page:
                    # It stays visible and focused when a popup opens.
                    yield session.Emulation.setFocusEmulationEnabled(
                        enabled=True
                    )
                else:
                    attached[session.target.type] += 1
                    session.Inspector.targetCrashed = functools.partial(
                        child_crashed, session
                    )
                if session.target.type in (TargetType.PAGE, TargetType.IFRAME):
                    # Cross-site iframes also need it for injected scripts.
                    yield session.Page.enable()
                yield session.Network.enable()
                yield session.Runtime.enable()
                for name, script_setup in setups:
                    fail = functools.partial(setup_failures.setdefault, name)
                    yield from _script_setup(script_setup, session, fail)

            await page.Page.stopLoading()
            # Each session is set up before its target runs.
            await connection.for_each_session(page, set_up_session)

            log.debug("Navigating")
            start_time = time.time()
            response = await page.Page.navigate(url=url)
            # Set when the request failed; no load event follows.
            navigate_error = response.get("errorText")
            if (
                self.config.raise_navigation_error
                and navigate_error is not None
            ):
                raise NavigationError(navigate_error)
            timings["navigate"] = time.time() - start_time
            log.debug(
                "Navigated",
                extra={
                    "duration_ms": round(timings["navigate"] * 1000),
                    "navigate_error": navigate_error,
                },
            )

            if self.config.force_wait_page_load:
                log.debug("Waiting for page load")
                await page_load_event.wait()

            # Until the load event and all scripts finished, or the timeout.
            timed_out = True
            for _ in range(self.config.script_timeout):
                await asyncio.sleep(1)

                if page_load_event.is_set() and all(
                    x.is_finished() for x in scripts.values()
                ):
                    timed_out = False
                    break

            timings["finished"] = time.time() - start_time

            await page.Page.stopLoading()

            # Before stopping, which often completes a script's work.
            unfinished = [n for n, s in scripts.items() if not s.is_finished()]
            for name, script in scripts.items():
                try:
                    collected = await script.stop()
                except Exception as e:
                    outputs[name] = self.__failed_output(name, script, e)
                    continue
                if failure := setup_failures.get(name):
                    outputs[name] = self.__failed_output(name, script, failure)
                    continue
                outputs[name] = Output(
                    type(script), collected, finished=script.is_finished()
                )
            failed = [n for n, p in outputs.items() if p.error is not None]

            timings["exit"] = time.time() - start_time
            # The load callback stores an absolute time.
            timings["load"] = (
                timings["load"] - start_time if "load" in timings else 0
            )

        add_event_fields(
            "cdp",
            navigate_ms=round(timings["navigate"] * 1000),
            # Only set without `raise_navigation_error`, which raises it instead.
            navigate_error=navigate_error,
            load_ms=(
                round(timings["load"] * 1000)
                if page_load_event.is_set()
                else None
            ),
            finished_ms=round(timings["finished"] * 1000),
            script_timeout=timed_out,
            scripts_ok=len(outputs) - len(set(failed) | set(unfinished)),
            scripts_failed=failed,
            scripts_unfinished=unfinished,
            targets_attached=dict(attached),
            targets_crashed=dict(crashed),
        )

        data: CDPData = {
            "timings": {
                "navigate": timings["navigate"],
                "load": timings["load"],
                "finished": timings["finished"],
                "exit": timings["exit"],
            }
        }
        return Result(Output(type(self), data), outputs)
