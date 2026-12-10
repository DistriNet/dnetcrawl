import asyncio
import contextlib
import itertools
import json
import logging
import reprlib
from collections.abc import AsyncGenerator, Awaitable, Callable
from types import TracebackType
from typing import Self

from dnetcrawl.protocols.cdp.session import (
    CDPConnectionClosedError,
    CDPError,
    JSONData,
    Session,
    SessionSetup,
)
from dnetcrawl.protocols.cdp.target import TargetInfo, TargetType
from dnetcrawl.protocols.cdp.transport import Transport
from dnetcrawl.utils.promise import Promise
from dnetcrawl.utils.scope import Scope

log = logging.getLogger(__name__)
# Every message sent and received, at DEBUG; separate so it can be silenced.
wire_log = logging.getLogger("dnetcrawl.protocols.cdp.wire")
# Shortens messages for logs; long enough for method names and ids.
_short = reprlib.Repr(maxstring=60, maxother=60).repr


# The browser itself, which has no target of its own.
BROWSER_TARGET = TargetInfo(
    target_id="", type=TargetType.BROWSER, title="", url="", attached=True
)

# What closing a page may fail with: the page or the connection is gone, or
# the browser doesn't answer.
CLOSE_PAGE_ERRORS = (CDPError, CDPConnectionClosedError, TimeoutError)

# Seconds closing a page may take.
CLOSE_PAGE_TIMEOUT = 5.0

# What the browser's session attaches: pages (tabs, and popups, also those
# opened with `noopener`) and shared workers. The rest attaches under them.
_TOP_LEVEL = [{"type": TargetType.PAGE}, {"type": TargetType.SHARED_WORKER}]

type _Claim = Callable[[Session, Session], list[Awaitable[object]] | None]
"""What a `for_each_session` sends to set up a session its parent attached,
or `None` if the session isn't one of its."""


class Connection:
    """A DevTools Protocol connection to a browser, over `transport`.

    From the first `new_page` on, it attaches every page and shared worker,
    new ones paused, and runs each once the `for_each_session` calls that take
    it set it up.
    """

    def __init__(self, transport: Transport) -> None:
        self.__transport = transport
        # Without receiving, no command can get its response.
        self.__receiving = False
        self.__scope = Scope()
        self.__ids = itertools.count()
        # Each command waiting for its response: the response, its method and
        # its session's id.
        self.__responses: dict[int, tuple[Promise[JSONData], str, str]] = {}
        # Commands to send, by id, in call order.
        self.__outbox = asyncio.Queue[tuple[int, str]]()
        self.browser = Session(self, "", BROWSER_TARGET)
        self.__sessions: dict[str, Session] = {self.browser.id: self.browser}
        # Each `for_each_session`'s session and claim.
        self.__claims: list[tuple[Session, _Claim]] = []
        # The answer to each session's `Target.setAutoAttach`, by session id.
        self.__auto_attached: dict[str, Promise[JSONData]] = {}
        # Events that change the sessions. Handled right away instead of in a
        # callback task, so no event of a new session is missed.
        self.__session_events = {
            "Target.attachedToTarget": self.__attached,
            "Target.detachedFromTarget": self.__detached,
            "Target.targetInfoChanged": self.__target_changed,
        }

    async def __aenter__(self) -> Self:
        await self.__transport.open()
        await self.__scope.__aenter__()
        self.__receiving = True
        self.__scope.spawn(self.__receive(), "cdp-receive")
        self.__scope.spawn(self.__write(), "cdp-write")
        try:
            # Keeps each session's `target` up to date.
            with contextlib.suppress(CDPError):
                await self.browser.Target.setDiscoverTargets(discover=True)
        except BaseException as e:
            await self.__aexit__(type(e), e, e.__traceback__)
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        try:
            # Stops receiving and the event callbacks before closing.
            await self.__scope.__aexit__(exc_type, exc_val, exc_tb)
        finally:
            # Also when receiving never started.
            self.__closed()
            await self.__transport.close()

    async def targets(self) -> list[TargetInfo]:
        """Every target of the browser (pages, iframes, workers, ...)."""
        response = await self.browser.Target.getTargets()
        return [TargetInfo.from_cdp(info) for info in response["targetInfos"]]

    def send(
        self, method: str, params: JSONData, session_id: str = ""
    ) -> Promise[JSONData]:
        """Sends a command, in call order, and returns its response.

        Sent whether or not the response is awaited, so several commands can
        be underway before the first is answered.
        """
        response = Promise[JSONData]()
        if not self.__receiving:
            response.fail(
                CDPConnectionClosedError(
                    f"Connection closed, can't send '{method}'"
                )
            )
            return response
        msg_id = next(self.__ids)
        message: JSONData = {"id": msg_id, "method": method, "params": params}
        if session_id:
            message["sessionId"] = session_id
        self.__responses[msg_id] = (response, method, session_id)
        self.__outbox.put_nowait((msg_id, json.dumps(message)))
        return response

    @contextlib.asynccontextmanager
    async def new_page(self) -> AsyncGenerator[Session]:
        """A session on a new page, which is closed again on exit, with the
        popups it opened, theirs, and so on."""
        await self.__auto_attach(self.browser)
        target = await self.browser.Target.createTarget(url="about:blank")
        # Its `Target.attachedToTarget` event comes before the response.
        [session] = [
            s
            for s in self.browser.children
            if s.target.target_id == target["targetId"]
        ]
        try:
            yield session
        finally:
            # Closing detaches its session too.
            with contextlib.suppress(*CLOSE_PAGE_ERRORS):
                async with asyncio.timeout(CLOSE_PAGE_TIMEOUT):
                    await self.__close_page(target["targetId"])
            # Normally by its `Target.detachedFromTarget` event.
            if not session.detached:
                self.__forget(session)

    async def for_each_session(
        self, session: Session, setup: SessionSetup
    ) -> None:
        """Runs `setup` on `session` and, from now on, on each session under it
        (cross-site iframes, workers, the service worker, and theirs) and on
        its pages' popups and shared workers, each before its target runs.
        Targets already running are set up as they attach; popups and shared
        workers that already exist are not.

        Popups and shared workers attach through the browser's session, so
        their `parent` is the browser's; `target.opener_id` is the page that
        opened a popup. A shared worker belongs to no page, so every call
        active when it starts sets it up, in one session.

        Once per target and call: a target attached again (such as a service
        worker under a page and its popup) is only set up by other calls.

        A failing command fails this, and stops it. For a later session, it is
        logged unless that session detached meanwhile; a setup that raises
        fails the connection.
        """
        # The session each target was set up in, by target id.
        set_up: dict[str, Session] = {}

        def start(session: Session) -> list[Awaitable[object]]:
            set_up[session.target.target_id] = session
            return [*(setup(session) or ()), self.__auto_attach(session)]

        def claim(
            parent: Session, child: Session
        ) -> list[Awaitable[object]] | None:
            target = child.target
            if (known := set_up.get(target.target_id)) and not known.detached:
                return None
            if parent is self.browser:
                ours = (
                    target.type == TargetType.SHARED_WORKER
                    or target.opener_id in set_up
                )
            else:
                ours = set_up.get(parent.target.target_id) is parent
            return start(child) if ours else None

        sent = start(session)
        self.__claims.append((session, claim))
        try:
            await _settle(session, sent)
        except BaseException:
            self.__claims.remove((session, claim))
            raise

    def __auto_attach(self, session: Session) -> Promise[JSONData]:
        """Has `session` attach its new targets paused, once; the browser's
        only its top-level ones."""
        if sent := self.__auto_attached.get(session.id):
            return sent
        sent = self.__auto_attached[session.id] = session.Target.setAutoAttach(
            autoAttach=True,
            waitForDebuggerOnStart=True,
            flatten=True,
            **({"filter": _TOP_LEVEL} if session is self.browser else {}),
        )
        return sent

    def __claim(self, parent: Session, child: Session, waiting: bool) -> None:
        """Sets up a session `parent` attached for each `for_each_session` that
        takes it, then runs it. A session none takes stays attached, unused."""
        self.__claims = [(s, c) for s, c in self.__claims if not s.detached]
        sent = [
            response
            for _, claim in self.__claims
            for response in claim(parent, child) or ()
        ]
        if waiting:
            sent.append(child.Runtime.runIfWaitingForDebugger())
        self.__scope.spawn(self.__set_up(child, sent), "cdp-set-up")

    async def __set_up(
        self, child: Session, sent: list[Awaitable[object]]
    ) -> None:
        try:
            await _settle(child, sent)
        except (CDPError, CDPConnectionClosedError) as e:
            log.warning(
                "Setting up a session failed",
                exc_info=e,
                extra=_log_fields(child),
            )

    async def __close_page(self, page_id: str) -> None:
        """Closes a page and what it opened."""
        pages = [t for t in await self.targets() if t.type == TargetType.PAGE]
        closing = {page_id}
        while (
            opened := {t.target_id for t in pages if t.opener_id in closing}
            - closing
        ):
            closing |= opened
        closed = [self.browser.Target.closeTarget(targetId=i) for i in closing]
        for response in closed:
            await response

    async def __write(self) -> None:
        while True:
            try:
                msg_id, message = await self.__outbox.get()
            except asyncio.QueueShutDown:
                return  # The connection closed.
            wire_log.debug("> '%s'", _short(message))
            try:
                await self.__transport.send(message)
            except ConnectionError as e:
                # Receiving fails too, with every other command.
                if entry := self.__responses.pop(msg_id, None):
                    response, method, _ = entry
                    error = CDPConnectionClosedError(
                        f"Connection closed, can't send '{method}'"
                    )
                    error.__cause__ = e
                    response.fail(error)

    async def __receive(self) -> None:
        try:
            # Only `__aexit__` may close it, so a normal close fails too.
            async for raw in self.__transport.receive():
                message = json.loads(raw)
                wire_log.debug("< '%s'", _short(message))
                self.__dispatch(message)
            raise CDPConnectionClosedError("The browser closed the connection")
        except ConnectionError as e:
            raise CDPConnectionClosedError("The connection broke") from e
        finally:
            self.__closed()

    def __closed(self) -> None:
        self.__receiving = False
        # Unsent commands fail below.
        self.__outbox.shutdown(immediate=True)
        for response, method, _ in self.__responses.values():
            response.fail(
                CDPConnectionClosedError(f"Connection closed during '{method}'")
            )
        self.__responses.clear()

    def __dispatch(self, message: JSONData) -> None:
        if "id" in message:
            self.__resolve_response(message)
        elif "method" in message:
            session = self.__sessions.get(message.get("sessionId", ""))
            if session is None:
                return
            method, params = message["method"], message.get("params", {})
            if handle := self.__session_events.get(method):
                handle(session, params)
            for name, callback in session.callbacks(method):
                self.__scope.spawn(callback(params), name)
        else:
            log.warning(
                "Invalid DevTools message",
                extra={"cdp_message": _short(message)},
            )

    def __attached(self, parent: Session, params: JSONData) -> None:
        target = TargetInfo.from_cdp(params["targetInfo"])
        child = Session(self, params["sessionId"], target, parent)
        self.__sessions[child.id] = child
        parent.children.append(child)
        log.debug("Target attached", extra=_log_fields(child))
        # Right away, so no event of the session is missed.
        self.__claim(parent, child, params["waitingForDebugger"])

    def __target_changed(self, _: Session, params: JSONData) -> None:
        target = TargetInfo.from_cdp(params["targetInfo"])
        for session in self.__sessions.values():
            if session.target.target_id == target.target_id:
                session.target = target

    def __detached(self, _: Session, params: JSONData) -> None:
        if child := self.__sessions.get(params["sessionId"]):
            self.__forget(child)

    def __forget(self, session: Session) -> None:
        for child in list(session.children):
            self.__forget(child)
        del self.__sessions[session.id]
        self.__auto_attached.pop(session.id, None)
        session.detached = True
        # Its commands in flight, which the browser never answers.
        for msg_id, (response, method, session_id) in list(
            self.__responses.items()
        ):
            if session_id == session.id:
                del self.__responses[msg_id]
                response.fail(CDPError(f"'{method}' failed: session detached"))
        if session.parent is not None:
            session.parent.children.remove(session)
        log.debug("Target detached", extra=_log_fields(session))

    def __resolve_response(self, message: JSONData) -> None:
        entry = self.__responses.pop(message["id"], None)
        if entry is None:
            return  # Its command failed to send.
        response, method, _ = entry
        if "error" in message:
            error = message["error"]
            response.fail(
                CDPError(
                    f"'{method}' failed: {error.get('message')} {error.get('data', '')}"
                )
            )
        else:
            response.resolve(message.get("result", {}))


def _log_fields(session: Session) -> dict[str, object]:
    """What and where `session` is, for logs."""
    return {
        "session_id": session.id,
        # Empty for the browser's.
        "parent_session_id": session.parent and session.parent.id,
        "target_type": session.target.type,
        "target_id": session.target.target_id,
        # Often empty when attached, until the target navigates.
        "target_url": session.target.url,
    }


async def _settle(session: Session, sent: list[Awaitable[object]]) -> None:
    """Awaits every response, then raises the first error, unless `session`
    detached meanwhile."""
    # Each awaited in a task of its own, so none is left unawaited when this
    # is cancelled.
    results = await asyncio.gather(*sent, return_exceptions=True)
    errors = [r for r in results if isinstance(r, Exception)]
    if errors and not session.detached:
        raise errors[0]
