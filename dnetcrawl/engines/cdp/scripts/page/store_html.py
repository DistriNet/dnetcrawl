import asyncio
import dataclasses
import functools
import logging
from collections.abc import Iterator
from typing import TypedDict

from dnetcrawl.engines.cdp.script import (
    CDPContext,
    CDPScript,
    CDPScriptError,
    script_registry,
)
from dnetcrawl.file import File
from dnetcrawl.protocols.cdp.session import CDPError, JSONData, Session
from dnetcrawl.protocols.cdp.target import TargetType
from dnetcrawl.registry import Configured

log = logging.getLogger(__name__)


class Snapshot(TypedDict):
    """The document of one frame."""

    # The target its frame is in (see `GetTargets`): the tab, a popup, or a
    # cross-site iframe.
    target: str
    # A target's main frame has the target's id.
    frame: str
    # The frame it is in; None for a page's main frame.
    parent_frame: str | None
    url: str
    html: File


@dataclasses.dataclass
class StoreHTMLConfig:
    # Also at later load events, and at the end.
    allow_multiple_html: bool = False
    # Also every other document: the iframes (wherever they run), the popups
    # the tab opens, and theirs.
    all_documents: bool = False


@script_registry.register("StoreHTML")
class StoreHTML(CDPScript[list[Snapshot]], Configured[StoreHTMLConfig]):
    """The page's DOM as HTML (as scripts left it, not as the server sent
    it), at its load event; at the end without one. An iframe is only in its
    parent's HTML as its element."""

    async def start(self, context: CDPContext) -> None:
        self.__tab = context.tab
        # By target id.
        self.__sessions: dict[str, Session] = {}
        self.__snapshots: list[Snapshot] = []
        # One snapshot at a time, so a frame isn't taken twice at once.
        self.__lock = asyncio.Lock()
        context.for_each_session(self.__setup)

    def __setup(self, session: Session) -> None:
        has_document = session.target.type in (
            TargetType.PAGE,
            TargetType.IFRAME,
        )
        if session is not self.__tab and not (
            self.config.all_documents and has_document
        ):
            return
        self.__sessions[session.target.target_id] = session
        session.Page.loadEventFired = functools.partial(self.__loaded, session)

    async def stop(self) -> list[Snapshot]:
        async with self.__lock:
            # Targets can still attach meanwhile.
            for session in list(self.__sessions.values()):
                # A closed target's earlier snapshots stay.
                if not session.detached:
                    await self.__snapshot(session)
        if not self.is_finished():
            raise CDPScriptError("Couldn't get the page's HTML")
        return self.__snapshots

    def is_finished(self) -> bool:
        # The tab's main frame has its id.
        return self.__has_snapshot(self.__tab.target.target_id)

    async def __loaded(self, session: Session, _: JSONData) -> None:
        async with self.__lock:
            await self.__snapshot(session)

    async def __snapshot(self, session: Session) -> None:
        """Snapshots the frames of `session`'s process."""
        try:
            tree = (await session.Page.getFrameTree())["frameTree"]
        except CDPError as e:
            # The page may have navigated meanwhile.
            log.debug("No frames", extra={"error": str(e)})
            return
        frames = _frames(tree) if self.config.all_documents else [tree["frame"]]
        for frame in frames:
            if (
                self.__has_snapshot(frame["id"])
                and not self.config.allow_multiple_html
            ):
                continue
            try:
                html = await _html(session, frame["id"], frame is tree["frame"])
            except CDPError as e:
                # The frame may have gone away meanwhile.
                log.debug("No HTML of a frame", extra={"error": str(e)})
                continue
            if html:
                name = f"webpage-html-{len(self.__snapshots)}.html"
                self.__snapshots.append(
                    {
                        "target": session.target.target_id,
                        "frame": frame["id"],
                        "parent_frame": frame.get("parentId"),
                        "url": frame["url"],
                        "html": File(name, content=html.encode()),
                    }
                )

    def __has_snapshot(self, frame_id: str) -> bool:
        return any(s["frame"] == frame_id for s in self.__snapshots)


def _frames(tree: JSONData) -> Iterator[JSONData]:
    """The frames of a `Page.FrameTree`, parents first."""
    yield tree["frame"]
    for child in tree.get("childFrames", []):
        yield from _frames(child)


async def _html(session: Session, frame_id: str, main: bool) -> str | None:
    """The document of a frame of `session`, as HTML with its doctype and
    comments; None for a frame without one."""
    if main:
        document = await session.DOM.getDocument(depth=0)
        node = document["root"]
    else:
        owner = await session.DOM.getFrameOwner(frameId=frame_id)
        element = await session.DOM.describeNode(
            backendNodeId=owner["backendNodeId"], pierce=True
        )
        node = element["node"].get("contentDocument")
        if node is None:
            return None
    html: str = (
        await session.DOM.getOuterHTML(backendNodeId=node["backendNodeId"])
    )["outerHTML"]
    return html
