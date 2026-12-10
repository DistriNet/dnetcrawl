"""`Connection.for_each_session` against a real Chrome, on `target_site`."""

import asyncio
import urllib.parse
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

from real_chrome import real_chrome
from target_site import REPORTERS, Site

from dnetcrawl.protocols.cdp import Session, TargetType

INJECT = "self.injected = 'yes';"


async def test_every_target_is_set_up_before_it_runs(
    chrome_binary: str, site: Site
) -> None:
    sessions: list[Session] = []
    # The target type of each session that saw a report's request.
    seen: dict[str, set[TargetType]] = {}

    def setup(session: Session) -> Iterator[Awaitable[object]]:
        sessions.append(session)

        async def on_request(params: dict[str, Any]) -> None:
            path = urllib.parse.urlsplit(params["request"]["url"]).path
            if path.startswith("/r/"):
                seen.setdefault(path[3:], set()).add(session.target.type)

        session.Network.requestWillBeSent = on_request
        yield session.Network.enable()
        if session.target.type in (TargetType.PAGE, TargetType.IFRAME):
            # Frames only run injected scripts with the Page domain on.
            yield session.Page.enable()
            yield session.Page.addScriptToEvaluateOnNewDocument(source=INJECT)
        else:
            yield session.Runtime.evaluate(expression=INJECT)

    async with (
        real_chrome(chrome_binary, allow_popups=True) as connection,
        connection.new_page() as page,
    ):
        await connection.for_each_session(page, setup)
        await page.Page.navigate(url=site.url)
        async with asyncio.timeout(15):
            while set(site.reports) != REPORTERS or set(seen) != REPORTERS:  # noqa: ASYNC110 (polls the site's server thread)
                await asyncio.sleep(0.1)

        by_id = {s.target.target_id: s for s in sessions}
        # Each session, as (its type, its path), under its parent's ...
        parents = {
            target_location(s): target_location(s.parent)
            for s in sessions
            if s.parent and s.parent is not connection.browser
        }
        # ... or opened by a page.
        openers = {
            target_location(s): target_location(by_id[s.target.opener_id])
            for s in sessions
            if s.target.opener_id
        }
        assert len(by_id) == len(sessions)

    port = site.server.server_port
    page_location = ("page", f"localhost:{port}/")
    frame = ("iframe", f"127.0.0.1:{port}/frame")
    popup = ("page", f"localhost:{port}/popup")
    assert parents == {
        frame: page_location,
        ("iframe", f"localhost:{port}/nested-frame"): frame,
        ("worker", f"127.0.0.1:{port}/frame-worker.js"): frame,
        ("worker", f"localhost:{port}/worker.js"): page_location,
        (
            "service_worker",
            f"localhost:{port}/service-worker.js",
        ): page_location,
        ("worker", f"localhost:{port}/popup-worker.js"): popup,
    }
    assert openers == {
        popup: page_location,
        # Also without access to its opener.
        ("page", f"localhost:{port}/nested-popup"): popup,
    }
    # Every target ran the injected script before its own.
    assert site.reports == dict.fromkeys(REPORTERS, "yes")
    # Each request was seen once, by its own target's session.
    assert seen == {
        "page": {TargetType.PAGE},
        "frame": {TargetType.IFRAME},
        "nested-frame": {TargetType.IFRAME},
        "worker": {TargetType.WORKER},
        "frame-worker": {TargetType.WORKER},
        "service-worker": {TargetType.SERVICE_WORKER},
        "popup": {TargetType.PAGE},
        "popup-worker": {TargetType.WORKER},
        "nested-popup": {TargetType.PAGE},
        "shared-worker": {TargetType.SHARED_WORKER},
    }


async def test_each_tab_is_set_up_apart(chrome_binary: str, site: Site) -> None:
    sessions: dict[str, list[Session]] = {"tab": [], "helper": []}

    def setup_of(tab: str) -> Callable[[Session], Iterator[Awaitable[object]]]:
        def setup(session: Session) -> Iterator[Awaitable[object]]:
            sessions[tab].append(session)
            yield from ()

        return setup

    async with (
        real_chrome(chrome_binary, allow_popups=True) as connection,
        connection.new_page() as tab,
    ):
        await connection.for_each_session(tab, setup_of("tab"))
        async with connection.new_page() as helper:
            await connection.for_each_session(helper, setup_of("helper"))
            await tab.Page.navigate(url=site.url)
            async with asyncio.timeout(15):
                while set(site.reports) != REPORTERS:  # noqa: ASYNC110 (polls the site's server thread)
                    await asyncio.sleep(0.1)
            # In the service worker's scope.
            await helper.Page.navigate(url=f"{site.url}nested-popup")
            async with asyncio.timeout(15):
                while len(sessions["helper"]) < 3:  # noqa: ASYNC110 (waits for Chrome)
                    await asyncio.sleep(0.1)

            assert not helper.detached
            [shared] = [
                s
                for s in sessions["tab"]
                if s.target.type == TargetType.SHARED_WORKER
            ]

    port = site.server.server_port
    assert len(sessions["tab"]) == len(REPORTERS)
    # Only the helper's own page, the shared worker in the same session as
    # for the tab, and the service worker in a session of its own.
    assert [(target_location(s), s is shared) for s in sessions["helper"]] == [
        (("page", f"localhost:{port}/nested-popup"), False),
        (("shared_worker", f"localhost:{port}/shared-worker.js"), True),
        (("service_worker", f"localhost:{port}/service-worker.js"), False),
    ]
    assert sessions["helper"][2].parent is helper


def target_location(session: Session) -> tuple[str, str]:
    url = urllib.parse.urlsplit(session.target.url)
    return session.target.type, f"{url.netloc}{url.path}"
