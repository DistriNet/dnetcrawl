"""DevTools Protocol client tests against a local server posing as a browser."""

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from websockets.asyncio.server import ServerConnection, serve

from dnetcrawl.protocols.cdp import (
    CDPConnectionClosedError,
    CDPError,
    Connection,
    Session,
    TargetInfo,
    TargetType,
    WebSocketTransport,
)
from dnetcrawl.protocols.cdp import connection as connection_module

type Reply = Callable[[ServerConnection, dict[str, Any]], Awaitable[None]]


class FakeBrowser:
    """Creates pages, and answers other commands with `reply`.

    Like Chrome, it announces a page it creates as attached to the browser
    session (session id "") before it answers; unlike Chrome, not paused.
    """

    def __init__(self, reply: Reply | None = None) -> None:
        self.reply = reply or echo
        self.closed_targets: list[str] = []
        self.detached_sessions: list[str] = []
        # The session and method of every other command.
        self.commands: list[tuple[str, str]] = []
        self.ws: ServerConnection | None = None
        # Methods it never answers.
        self.ignored: set[str] = set()
        # The targets it lists, by id: the pages it created, unless closed.
        self.targets: dict[str, dict[str, Any]] = {}

    async def handle(self, ws: ServerConnection) -> None:
        self.ws = ws
        async for raw in ws:
            msg = json.loads(raw)
            params = msg["params"]
            if msg["method"] in self.ignored:
                continue
            if msg["method"] == "Target.setDiscoverTargets" or (
                msg["method"] == "Target.setAutoAttach"
                and not msg.get("sessionId")
            ):
                await respond(ws, msg, {})
            elif msg["method"] == "Target.createTarget":
                target_id = f"target-{msg['id']}"
                self.targets[target_id] = target_info(target_id, "page")
                session_id = f"session-{target_id}"
                await self.attach_child(
                    "", session_id, "page", target_id, waiting=False
                )
                await respond(ws, msg, {"targetId": target_id})
            elif msg["method"] == "Target.getTargets":
                targets = list(self.targets.values())
                await respond(ws, msg, {"targetInfos": targets})
            elif msg["method"] == "Target.detachFromTarget":
                self.detached_sessions.append(params["sessionId"])
                await self.detach_child("", params["sessionId"])
                await respond(ws, msg, {})
            elif msg["method"] == "Target.closeTarget":
                self.closed_targets.append(params["targetId"])
                self.targets.pop(params["targetId"], None)
                await self.detach_child("", f"session-{params['targetId']}")
                await respond(ws, msg, {})
            else:
                self.commands.append((msg.get("sessionId", ""), msg["method"]))
                await self.reply(ws, msg)

    async def event(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        assert self.ws
        message: dict[str, Any] = {"method": method, "params": params or {}}
        if session_id:
            message["sessionId"] = session_id
        await self.ws.send(json.dumps(message))

    async def attach_child(
        self,
        parent_id: str,
        child_id: str,
        target_type: str = "iframe",
        target_id: str | None = None,
        opener_id: str | None = None,
        waiting: bool = True,
    ) -> None:
        """Announces a new child target."""
        target_id = target_id or f"{child_id}-target"
        target = target_info(target_id, target_type, opener_id=opener_id)
        params = {
            "sessionId": child_id,
            "targetInfo": target,
            "waitingForDebugger": waiting,
        }
        await self.event(parent_id, "Target.attachedToTarget", params)

    async def detach_child(self, parent_id: str, child_id: str) -> None:
        params = {"sessionId": child_id, "targetId": f"{child_id}-target"}
        await self.event(parent_id, "Target.detachedFromTarget", params)


def target_info(
    target_id: str,
    target_type: str,
    url: str = "",
    opener_id: str | None = None,
) -> dict[str, Any]:
    info = {
        "targetId": target_id,
        "type": target_type,
        "title": url,
        "url": url,
        "attached": True,
    }
    if opener_id:
        info["openerId"] = opener_id
    return info


async def respond(
    ws: ServerConnection, msg: dict[str, Any], result: dict[str, Any]
) -> None:
    await ws.send(json.dumps({"id": msg["id"], "result": result}))


async def echo(ws: ServerConnection, msg: dict[str, Any]) -> None:
    await respond(ws, msg, msg)


@asynccontextmanager
async def connect(browser: FakeBrowser) -> AsyncGenerator[Connection]:
    async with serve(browser.handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        transport = WebSocketTransport(f"ws://127.0.0.1:{port}/devtools")
        async with Connection(transport) as connection:
            yield connection


def waiting_commands(connection: Connection) -> int:
    # Checks for leaks.
    return len(vars(connection)["_Connection__responses"])


async def test_responses_reach_their_command() -> None:
    async with (
        connect(FakeBrowser()) as connection,
        connection.new_page() as page,
    ):
        results = await asyncio.gather(
            page.Page.enable(),
            page.Network.enable(),
            page.Page.navigate(url="x"),
        )

        assert [r["method"] for r in results] == [
            "Page.enable",
            "Network.enable",
            "Page.navigate",
        ]
        assert results[2]["params"] == {"url": "x"}
        assert {r["sessionId"] for r in results} == {page.id}
        assert waiting_commands(connection) == 0


async def test_send_is_the_same_as_attribute_access() -> None:
    async with (
        connect(FakeBrowser()) as connection,
        connection.new_page() as page,
    ):
        result = await page.send("Page.navigate", url="x")

        assert result["method"] == "Page.navigate"
        assert result["params"] == {"url": "x"}


async def test_page_is_closed_on_exit() -> None:
    browser = FakeBrowser()
    async with connect(browser) as connection:
        async with connection.new_page() as page:
            pass

        assert browser.closed_targets == [page.target.target_id]


async def test_page_is_closed_with_what_it_opened() -> None:
    browser = FakeBrowser()
    async with connect(browser) as connection, connection.new_page() as page:
        tab = page.target.target_id
        browser.targets |= {
            "popup": target_info("popup", "page", opener_id=tab),
            "nested": target_info("nested", "page", opener_id="popup"),
            "other": target_info("other", "page"),
        }

    assert sorted(browser.closed_targets) == sorted([tab, "popup", "nested"])


async def test_unanswered_cleanup_is_given_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(connection_module, "CLOSE_PAGE_TIMEOUT", 0)
    browser = FakeBrowser()
    browser.ignored = {"Target.detachFromTarget", "Target.closeTarget"}

    async with connect(browser) as connection:
        async with connection.new_page():
            pass

        assert connection.browser.children == []


async def test_targets_lists_the_browser_targets() -> None:
    page = {
        "targetId": "a",
        "type": "page",
        "title": "Page",
        "url": "https://example.com",
        "attached": True,
        "browserContextId": "context",
        "canAccessOpener": False,  # Fields without a counterpart are ignored.
    }
    new_type = {**page, "targetId": "b", "type": "some_new_type"}

    browser = FakeBrowser()
    browser.targets = {"a": page, "b": new_type}
    async with connect(browser) as connection:
        targets = await connection.targets()

    assert targets == [
        TargetInfo(
            target_id="a",
            type=TargetType.PAGE,
            title="Page",
            url="https://example.com",
            attached=True,
            browser_context_id="context",
        ),
        TargetInfo(
            target_id="b",
            type=TargetType.OTHER,  # Unknown types are `OTHER`.
            title="Page",
            url="https://example.com",
            attached=True,
            browser_context_id="context",
        ),
    ]


async def test_pages_are_children_of_the_browser() -> None:
    async with (
        connect(FakeBrowser()) as connection,
        connection.new_page() as page,
    ):
        assert page.parent is connection.browser
        assert connection.browser.children == [page]
        assert connection.browser.target.type == TargetType.BROWSER
        assert page.target.type == TargetType.PAGE

    assert connection.browser.children == []


async def test_page_detached_by_the_browser_is_forgotten() -> None:
    browser = FakeBrowser()
    received: list[str] = []

    async def on_load(_: dict[str, Any]) -> None:
        received.append("load")

    async with connect(browser) as connection, connection.new_page() as page:
        page.Page.loadEventFired = on_load
        await browser.detach_child("", page.id)
        await until(lambda: connection.browser.children == [])

        # Events for the forgotten page are dropped.
        await browser.event(page.id, "Page.loadEventFired")
        await connection.browser.Target.getTargets()  # Answered after it.

    assert received == []


async def test_browser_events_reach_the_browser_session() -> None:
    browser = FakeBrowser()
    created: list[str] = []

    async def on_created(params: dict[str, Any]) -> None:
        created.append(params["targetInfo"]["targetId"])

    async with connect(browser) as connection:
        connection.browser.Target.targetCreated = on_created
        info = {"targetInfo": {"targetId": "new"}}
        await browser.event("", "Target.targetCreated", info)
        await until(lambda: created != [])

    assert created == ["new"]


async def test_error_response_raises() -> None:
    async def fail(ws: ServerConnection, msg: dict[str, Any]) -> None:
        error = {"message": "boom", "data": "details"}
        await ws.send(json.dumps({"id": msg["id"], "error": error}))

    async with (
        connect(FakeBrowser(fail)) as connection,
        connection.new_page() as page,
    ):
        with pytest.raises(
            CDPError, match=r"'Page\.enable' failed: boom details"
        ):
            await page.Page.enable()

        assert waiting_commands(connection) == 0


async def test_browser_closing_the_connection_fails_it() -> None:
    async def close(ws: ServerConnection, _: dict[str, Any]) -> None:
        await ws.close()

    async def run() -> None:
        async with (
            connect(FakeBrowser(close)) as connection,
            connection.new_page() as page,
        ):
            await page.Page.navigate(url="x")
            pytest.fail("the body is cancelled")

    with pytest.raises(ExceptionGroup) as error:
        await run()

    assert error.group_contains(
        CDPConnectionClosedError, match="The browser closed the connection"
    )


async def test_broken_connection_fails_it() -> None:
    async def break_off(ws: ServerConnection, _: dict[str, Any]) -> None:
        ws.transport.abort()  # Like a crash: no closing handshake.

    async def run() -> None:
        async with (
            connect(FakeBrowser(break_off)) as connection,
            connection.new_page() as page,
        ):
            await page.Page.navigate(url="x")
            pytest.fail("the body is cancelled")

    with pytest.raises(ExceptionGroup) as error:
        await run()

    assert error.group_contains(CDPConnectionClosedError, match="broke")


async def test_command_outlives_a_cancelled_wait() -> None:
    received = asyncio.Event()
    answer = asyncio.Event()

    async def reply_late(ws: ServerConnection, msg: dict[str, Any]) -> None:
        if msg["method"] == "Page.enable":
            received.set()
            await answer.wait()
        await echo(ws, msg)

    async with (
        connect(FakeBrowser(reply_late)) as connection,
        connection.new_page() as page,
    ):
        enable = page.Page.enable()
        await received.wait()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await enable
        assert waiting_commands(connection) == 1

        answer.set()
        result = await enable
        assert result["method"] == "Page.enable"
        assert waiting_commands(connection) == 0


async def test_commands_are_sent_before_they_are_awaited() -> None:
    received: list[dict[str, Any]] = []

    async def answer_all_three(
        ws: ServerConnection, msg: dict[str, Any]
    ) -> None:
        received.append(msg)
        if len(received) == 3:
            for each in received:
                await echo(ws, each)

    browser = FakeBrowser(answer_all_three)
    async with connect(browser) as connection, connection.new_page() as page:
        first = page.Page.enable()
        second = page.Network.enable()
        third = page.Runtime.enable()
        async with asyncio.timeout(5):
            results = [await first, await second, await third]

        assert [r["method"] for r in results] == [
            "Page.enable",
            "Network.enable",
            "Runtime.enable",
        ]
        # In call order.
        assert browser.commands == [
            (page.id, "Page.enable"),
            (page.id, "Network.enable"),
            (page.id, "Runtime.enable"),
        ]


async def test_command_after_close_fails_when_awaited() -> None:
    async with connect(FakeBrowser()) as connection:
        pass

    response = connection.browser.Target.getTargets()

    with pytest.raises(CDPConnectionClosedError, match="can't send"):
        await response


async def test_unanswered_commands_fail_on_close() -> None:
    browser = FakeBrowser()
    browser.ignored.add("Page.enable")
    async with connect(browser) as connection:
        response = connection.browser.Page.enable()
        # Page.enable was sent before it.
        await connection.browser.Network.enable()

    with pytest.raises(
        CDPConnectionClosedError, match=r"during 'Page\.enable'"
    ):
        await response
    assert waiting_commands(connection) == 0


async def test_events_reach_only_their_page() -> None:
    browser = FakeBrowser()
    loaded: list[str] = []

    async with (
        connect(browser) as connection,
        connection.new_page() as first,
        connection.new_page() as second,
    ):

        async def on_first_load(_: dict[str, Any]) -> None:
            loaded.append("first")

        async def on_second_load(_: dict[str, Any]) -> None:
            loaded.append("second")

        first.Page.loadEventFired = on_first_load
        second.on("Page.loadEventFired", on_second_load)
        await browser.event(second.id, "Page.loadEventFired")
        await browser.event(first.id, "Page.frameNavigated")
        await first.Page.enable()  # Its response comes after the events.
        await asyncio.sleep(0)  # Let the callbacks run.

    assert loaded == ["second"]


async def test_failing_event_callback_fails_the_connection() -> None:
    browser = FakeBrowser()

    async def on_load(_: dict[str, Any]) -> None:
        raise RuntimeError("callback failed")

    async def run() -> None:
        async with (
            connect(browser) as connection,
            connection.new_page() as page,
        ):
            page.Page.loadEventFired = on_load
            await browser.event(page.id, "Page.loadEventFired")
            await asyncio.Event().wait()  # Cancelled by the failing callback.

    with pytest.raises(ExceptionGroup) as error:
        await run()

    assert error.group_contains(RuntimeError, match="callback failed")


async def test_only_domains_and_commands_are_attributes() -> None:
    async with (
        connect(FakeBrowser()) as connection,
        connection.new_page() as page,
    ):
        with pytest.raises(AttributeError):
            page.page  # noqa: B018 (the access is the test)
        with pytest.raises(AttributeError):
            page.Page.Navigate  # noqa: B018 (the access is the test)


async def until(condition: Callable[[], bool]) -> None:
    while not condition():  # noqa: ASYNC110 (polls the fake browser)
        await asyncio.sleep(0)


def no_setup(_: Session) -> Iterator[Awaitable[object]]:
    yield from ()


async def test_each_session_is_set_up_before_it_starts() -> None:
    browser = FakeBrowser()

    def setup(session: Session) -> Iterator[Awaitable[object]]:
        yield session.Network.enable()

    async with connect(browser) as connection, connection.new_page() as page:
        await connection.for_each_session(page, setup)
        await browser.attach_child(page.id, "child")
        await until(lambda: len(browser.commands) == 5)

        [child] = page.children
        assert child.parent is page
        assert child.target.target_id == "child-target"
        assert child.target.type == TargetType.IFRAME
        # The page, then the child: set up, attaching to its own children,
        # and only then started.
        assert browser.commands == [
            (page.id, "Network.enable"),
            (page.id, "Target.setAutoAttach"),
            ("child", "Network.enable"),
            ("child", "Target.setAutoAttach"),
            ("child", "Runtime.runIfWaitingForDebugger"),
        ]


async def test_session_target_is_kept_up_to_date() -> None:
    browser = FakeBrowser()

    async with connect(browser) as connection, connection.new_page() as page:
        await connection.for_each_session(page, no_setup)
        await browser.attach_child(page.id, "child")
        await until(lambda: len(page.children) == 1)
        [child] = page.children
        assert child.target.url == ""  # Not navigated yet.

        info = target_info("child-target", "iframe", "https://frame.example")
        await browser.event(
            "", "Target.targetInfoChanged", {"targetInfo": info}
        )
        await until(lambda: child.target.url != "")

        assert child.target.url == "https://frame.example"
        assert not child.detached
        await browser.detach_child(page.id, "child")
        await until(lambda: page.children == [])
        assert child.detached


async def test_sessions_are_logged_with_their_target(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, "dnetcrawl.protocols.cdp.connection")
    browser = FakeBrowser()

    async with connect(browser) as connection, connection.new_page() as page:
        await connection.for_each_session(page, no_setup)
        await browser.attach_child(page.id, "child")
        await until(lambda: len(page.children) == 1)
        info = target_info("child-target", "iframe", "https://frame.example")
        await browser.event(
            "", "Target.targetInfoChanged", {"targetInfo": info}
        )
        await until(lambda: page.children[0].target.url != "")
        await browser.detach_child(page.id, "child")
        await until(lambda: page.children == [])

    child = [
        (f["msg"], f["target_type"], f["target_url"], f["parent_session_id"])
        for f in map(vars, caplog.records)
        if f.get("session_id") == "child"
    ]
    assert child == [
        ("Target attached", "iframe", "", page.id),
        # Where it was by then.
        ("Target detached", "iframe", "https://frame.example", page.id),
    ]


async def test_paused_child_is_started_before_its_setup_is_answered() -> None:
    # Like a service worker: a paused child answers only once it runs.
    held: list[dict[str, Any]] = []

    async def answer_once_running(
        ws: ServerConnection, msg: dict[str, Any]
    ) -> None:
        if msg.get("sessionId") != "child":
            await echo(ws, msg)
            return
        held.append(msg)
        if msg["method"] == "Runtime.runIfWaitingForDebugger":
            for each in held:
                await echo(ws, each)

    browser = FakeBrowser(answer_once_running)

    def setup(child: Session) -> Iterator[Awaitable[object]]:
        yield child.Network.enable()
        yield child.Page.addScriptToEvaluateOnNewDocument(source="1")

    async with connect(browser) as connection, connection.new_page() as page:
        await connection.for_each_session(page, setup)
        await browser.attach_child(page.id, "child")
        await until(lambda: len(held) == 4)

        assert [m["method"] for m in held] == [
            "Network.enable",
            "Page.addScriptToEvaluateOnNewDocument",
            "Target.setAutoAttach",
            "Runtime.runIfWaitingForDebugger",
        ]
        result = await page.Page.enable()  # The connection keeps working.
        assert result["method"] == "Page.enable"


async def test_child_events_reach_only_the_child() -> None:
    browser = FakeBrowser()
    received: list[str] = []

    async with connect(browser) as connection, connection.new_page() as page:
        await connection.for_each_session(page, no_setup)
        await browser.attach_child(page.id, "child")
        await until(lambda: len(browser.commands) == 3)  # The child started.
        await browser.attach_child("child", "grandchild")
        await until(lambda: len(browser.commands) == 5)

        [child] = page.children
        [grandchild] = child.children

        async def on_page(_: dict[str, Any]) -> None:
            received.append("page")

        async def on_grandchild(_: dict[str, Any]) -> None:
            received.append("grandchild")

        page.on("Network.requestWillBeSent", on_page)
        grandchild.on("Network.requestWillBeSent", on_grandchild)
        await browser.event("grandchild", "Network.requestWillBeSent")
        await until(lambda: received != [])

    assert received == ["grandchild"]


async def test_detached_child_is_forgotten() -> None:
    browser = FakeBrowser()

    async with connect(browser) as connection, connection.new_page() as page:
        await connection.for_each_session(page, no_setup)
        await browser.attach_child(page.id, "child")
        await until(lambda: len(browser.commands) == 3)  # The child started.
        await browser.attach_child("child", "grandchild")
        await until(lambda: len(browser.commands) == 5)

        await browser.detach_child(page.id, "child")
        await until(lambda: page.children == [])

        # Events for the forgotten sessions are dropped.
        await browser.event("grandchild", "Network.requestWillBeSent")
        await page.Page.enable()


async def test_commands_of_a_detached_session_fail() -> None:
    # The browser never answers them.
    browser = FakeBrowser()
    browser.ignored.add("Page.enable")
    async with connect(browser) as connection, connection.new_page() as page:
        response = page.Page.enable()
        await page.Network.enable()  # Page.enable was sent before it.
        await browser.detach_child("", page.id)

        with pytest.raises(CDPError, match="session detached"):
            await response
        assert waiting_commands(connection) == 0


async def test_child_detaching_during_setup_is_fine(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def detach_on_enable(
        ws: ServerConnection, msg: dict[str, Any]
    ) -> None:
        if msg["method"] == "Network.enable" and msg["sessionId"] == "child":
            await browser.detach_child("", msg["sessionId"])
            error = {"message": "Session with given id not found."}
            await ws.send(json.dumps({"id": msg["id"], "error": error}))
        else:
            await echo(ws, msg)

    browser = FakeBrowser(detach_on_enable)

    def setup(child: Session) -> Iterator[Awaitable[object]]:
        yield child.Network.enable()

    async with connect(browser) as connection, connection.new_page() as page:
        await connection.for_each_session(page, setup)
        await browser.attach_child(page.id, "child")
        await until(lambda: ("child", "Network.enable") in browser.commands)
        await until(lambda: page.children == [])

        result = await page.Page.enable()  # The connection keeps working.
        assert result["method"] == "Page.enable"

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_session_detaching_during_its_setup_ends_it() -> None:
    browser = FakeBrowser()
    browser.ignored.add("Network.enable")

    def setup(session: Session) -> Iterator[Awaitable[object]]:
        yield session.Network.enable()

    async with (
        connect(browser) as connection,
        connection.new_page() as page,
        asyncio.TaskGroup() as group,
    ):
        _ = group.create_task(connection.for_each_session(page, setup))
        await until(
            lambda: (page.id, "Target.setAutoAttach") in browser.commands
        )
        await browser.detach_child("", page.id)

    assert waiting_commands(connection) == 0


async def test_target_attached_again_is_set_up_again() -> None:
    # Like a frame that navigated to its parent's site, then away again.
    browser = FakeBrowser()
    set_up: list[str] = []

    def setup(session: Session) -> Iterator[Awaitable[object]]:
        set_up.append(session.id)
        yield from ()

    async with connect(browser) as connection, connection.new_page() as page:
        await connection.for_each_session(page, setup)
        await browser.attach_child(page.id, "first", target_id="frame")
        await browser.detach_child(page.id, "first")
        await browser.attach_child(page.id, "second", target_id="frame")
        await until(lambda: len(set_up) == 3)

    assert set_up == [page.id, "first", "second"]


async def test_failed_for_each_session_sets_up_nothing_more() -> None:
    async def fail_on_page(ws: ServerConnection, msg: dict[str, Any]) -> None:
        if msg["method"] == "Network.enable" and msg.get("sessionId"):
            error = {"message": "Not supported"}
            await ws.send(json.dumps({"id": msg["id"], "error": error}))
        else:
            await echo(ws, msg)

    browser = FakeBrowser(fail_on_page)
    set_up: list[str] = []

    def setup(session: Session) -> Iterator[Awaitable[object]]:
        set_up.append(session.id)
        yield session.Network.enable()

    async with connect(browser) as connection, connection.new_page() as page:
        with pytest.raises(CDPError, match="Not supported"):
            await connection.for_each_session(page, setup)
        await browser.attach_child(page.id, "child")
        await until(
            lambda: ("child", "Runtime.runIfWaitingForDebugger")
            in browser.commands
        )

    assert set_up == [page.id]


async def test_closed_tabs_set_up_nothing_more() -> None:
    browser = FakeBrowser()
    set_up: list[str] = []

    def setup(session: Session) -> Iterator[Awaitable[object]]:
        set_up.append(session.id)
        yield from ()

    async with connect(browser) as connection:
        async with connection.new_page() as page:
            await connection.for_each_session(page, setup)
        await browser.attach_child("", "shared", "shared_worker")
        await until(
            lambda: ("shared", "Runtime.runIfWaitingForDebugger")
            in browser.commands
        )

    assert set_up == [page.id]


async def test_what_pages_open_is_set_up_too() -> None:
    browser = FakeBrowser()
    set_up: list[str] = []

    def setup(session: Session) -> Iterator[Awaitable[object]]:
        set_up.append(session.target.target_id)
        yield from ()

    async with connect(browser) as connection, connection.new_page() as page:
        tab = page.target.target_id
        await connection.for_each_session(page, setup)
        await browser.attach_child("", "other-tab", "page")
        # Opened by the tab, by its popup, and a shared worker.
        await browser.attach_child("", "popup", "page", opener_id=tab)
        await browser.attach_child(
            "", "nested", "page", opener_id="popup-target"
        )
        await browser.attach_child("", "shared", "shared_worker")
        await until(lambda: len(set_up) == 4)

        assert set_up == [tab, "popup-target", "nested-target", "shared-target"]
        # Attached through the browser's session; the other tab only runs.
        assert [c.id for c in connection.browser.children] == [
            page.id,
            "other-tab",
            "popup",
            "nested",
            "shared",
        ]
        await until(
            lambda: ("other-tab", "Runtime.runIfWaitingForDebugger")
            in browser.commands
        )


async def test_each_tab_is_set_up_apart() -> None:
    browser = FakeBrowser()
    set_up: list[tuple[str, str]] = []

    def setup_of(tab: str) -> Callable[[Session], Iterator[Awaitable[object]]]:
        def setup(session: Session) -> Iterator[Awaitable[object]]:
            set_up.append((tab, session.id))
            yield from ()

        return setup

    async with connect(browser) as connection, connection.new_page() as a:
        await connection.for_each_session(a, setup_of("a"))
        async with connection.new_page() as b:
            await connection.for_each_session(b, setup_of("b"))
            for tab in (a, b):
                popup = f"popup-{tab.id}"
                await browser.attach_child(
                    "", popup, "page", opener_id=tab.target.target_id
                )
            await browser.attach_child("", "shared", "shared_worker")
            for tab in (a, b):
                await browser.attach_child(
                    tab.id, f"sw-{tab.id}", "service_worker", "sw"
                )
            await until(lambda: len(set_up) == 8)

    assert set_up == [
        ("a", a.id),
        ("b", b.id),
        # What a tab opens is set up only for it ...
        ("a", f"popup-{a.id}"),
        ("b", f"popup-{b.id}"),
        # ... but a shared worker for both, in one session, ...
        ("a", "shared"),
        ("b", "shared"),
        # ... and a service worker for both, in a session under each.
        ("a", f"sw-{a.id}"),
        ("b", f"sw-{b.id}"),
    ]


async def test_each_target_is_set_up_once() -> None:
    browser = FakeBrowser()
    set_up: list[str] = []

    def setup(session: Session) -> Iterator[Awaitable[object]]:
        set_up.append(session.id)
        yield from ()

    async with connect(browser) as connection, connection.new_page() as page:
        await connection.for_each_session(page, setup)
        # One service worker, attached twice.
        await browser.attach_child(page.id, "worker", "service_worker", "sw")
        await browser.attach_child(page.id, "again", "service_worker", "sw")
        await until(
            lambda: ("again", "Runtime.runIfWaitingForDebugger")
            in browser.commands
        )

    assert set_up == [page.id, "worker"]


async def test_failing_child_setup_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def fail_on_child(ws: ServerConnection, msg: dict[str, Any]) -> None:
        if (
            msg.get("sessionId") == "child"
            and msg["method"] == "Network.enable"
        ):
            error = {"message": "Not supported"}
            await ws.send(json.dumps({"id": msg["id"], "error": error}))
        else:
            await echo(ws, msg)

    def setup(session: Session) -> Iterator[Awaitable[object]]:
        yield session.Network.enable()

    browser = FakeBrowser(fail_on_child)
    async with connect(browser) as connection, connection.new_page() as page:
        await connection.for_each_session(page, setup)
        await browser.attach_child(page.id, "child")
        await until(lambda: caplog.records != [])

        result = await page.Page.enable()  # The connection keeps working.
        assert result["method"] == "Page.enable"

    [record] = caplog.records
    assert record.getMessage() == "Setting up a session failed"
    assert isinstance(record.exc_info and record.exc_info[1], CDPError)


async def test_failing_setup_fails_the_connection() -> None:
    browser = FakeBrowser()

    def setup(session: Session) -> Iterator[Awaitable[object]]:
        if session.target.type == TargetType.IFRAME:
            raise RuntimeError("setup failed")
        yield from ()

    async def run() -> None:
        async with (
            connect(browser) as connection,
            connection.new_page() as page,
        ):
            await connection.for_each_session(page, setup)
            await browser.attach_child(page.id, "child")
            await asyncio.Event().wait()  # Cancelled by the failing setup.

    with pytest.raises(ExceptionGroup) as error:
        await run()

    assert error.group_contains(RuntimeError, match="setup failed")
