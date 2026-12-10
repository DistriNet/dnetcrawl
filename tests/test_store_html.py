from typing import Any

import pytest
from fake_cdp import fake_session, fire_load

from dnetcrawl.engines.cdp.script import CDPContext, CDPScriptError
from dnetcrawl.engines.cdp.scripts.page.store_html import (
    StoreHTML,
    StoreHTMLConfig,
)
from dnetcrawl.protocols.cdp import (
    CDPError,
    JSONData,
    Session,
    SessionSetup,
    TargetType,
)


class FakeConnection:
    """The frames of one process: its main frame `frame_id` with `html`, and
    child `frames` (id to HTML) in it. Answers the commands for their HTML,
    or fails them."""

    def __init__(
        self,
        html: str,
        frame_id: str = "t",
        frames: dict[str, str] | None = None,
    ) -> None:
        self.html = html
        self.frame_id = frame_id
        self.frames = frames or {}
        self.failing = False

    async def send(
        self, method: str, params: JSONData, session_id: str
    ) -> JSONData:
        if self.failing:
            raise CDPError(f"'{method}' failed")
        match method, params:
            case "Page.getFrameTree", _:
                return {"frameTree": self.__tree()}
            case "DOM.getDocument", _:
                return {"root": {"backendNodeId": "main"}}
            case "DOM.getOuterHTML", {"backendNodeId": "main"}:
                return {"outerHTML": self.html}
            # A child frame's owner node is its id, its document `doc:` + its id.
            case "DOM.getFrameOwner", {"frameId": frame_id}:
                return {"backendNodeId": frame_id}
            case "DOM.describeNode", {"backendNodeId": frame_id}:
                content = {"backendNodeId": f"doc:{frame_id}"}
                return {"node": {"contentDocument": content}}
            case "DOM.getOuterHTML", {"backendNodeId": document}:
                return {"outerHTML": self.frames[document.removeprefix("doc:")]}
        raise AssertionError(f"Unexpected '{method}'")

    def __tree(self) -> JSONData:
        main = {"id": self.frame_id, "url": f"https://a.test/{self.frame_id}"}
        children: list[Any] = [
            {
                "frame": {
                    "id": f,
                    "parentId": self.frame_id,
                    "url": f"https://a.test/{f}",
                }
            }
            for f in self.frames
        ]
        return {"frame": main, "childFrames": children}


def session(
    page: FakeConnection, kind: TargetType = TargetType.PAGE
) -> Session:
    return fake_session(page, page.frame_id, kind)


async def started(
    page: FakeConnection, *children: Session, **config: bool
) -> tuple[StoreHTML, Session]:
    """A started script, with the tab's and `children`'s sessions set up."""
    tab = session(page)
    script = StoreHTML(StoreHTMLConfig(**config))
    setups: list[SessionSetup] = []
    await script.start(CDPContext(tab, "https://a.test", setups.append))
    for setup in setups:
        for each in (tab, *children):
            setup(each)
    return script, tab


async def test_html_is_taken_at_the_load_event() -> None:
    page = FakeConnection("<html>loaded</html>")
    script, session = await started(page)

    await fire_load(session)
    page.html = "<html>later</html>"

    assert script.is_finished()
    [snapshot] = await script.stop()
    assert snapshot["target"] == "t"
    assert snapshot["frame"] == "t"
    assert snapshot["parent_frame"] is None
    assert snapshot["html"].read_bytes() == b"<html>loaded</html>"


async def test_multiple_html_are_taken_at_each_load_and_the_end() -> None:
    page = FakeConnection("<html>loaded</html>")
    script, session = await started(page, allow_multiple_html=True)

    await fire_load(session)
    page.html = "<html>later</html>"

    first, last = await script.stop()
    assert first["html"].read_bytes() == b"<html>loaded</html>"
    assert last["html"].read_bytes() == b"<html>later</html>"


async def test_html_is_taken_at_the_end_without_a_load() -> None:
    page = FakeConnection("<html>loading</html>")
    script, session = await started(page)

    page.failing = True
    await fire_load(session)
    page.failing = False

    [snapshot] = await script.stop()
    assert snapshot["html"].read_bytes() == b"<html>loading</html>"


@pytest.mark.parametrize("failing", [False, True])
async def test_no_html_fails_the_script(failing: bool) -> None:
    page = FakeConnection("")
    page.failing = failing
    script, _ = await started(page)

    with pytest.raises(CDPScriptError):
        await script.stop()


@pytest.mark.parametrize("all_documents", [False, True])
async def test_every_frame_and_popup_has_its_own_html(
    all_documents: bool,
) -> None:
    tab = FakeConnection(
        "<html>tab</html>", frames={"f": "<html>same-site</html>"}
    )
    cross_site = FakeConnection("<html>cross-site</html>", "x")
    popup = FakeConnection("<html>popup</html>", "p")
    # Workers have no document.
    worker = FakeConnection("", "w")
    worker.failing = True
    script, _ = await started(
        tab,
        session(cross_site, TargetType.IFRAME),
        session(popup),
        session(worker, TargetType.WORKER),
        all_documents=all_documents,
    )

    snapshots = await script.stop()
    seen = [(s["target"], s["frame"], s["parent_frame"]) for s in snapshots]
    if all_documents:
        assert seen == [
            ("t", "t", None),
            ("t", "f", "t"),
            ("x", "x", None),
            ("p", "p", None),
        ]
        html = [s["html"].read_bytes() for s in snapshots]
        assert html[1] == b"<html>same-site</html>"
    else:
        assert seen == [("t", "t", None)]


async def test_closed_popup_keeps_its_html() -> None:
    popup_page = FakeConnection("<html>popup</html>", "p")
    popup = session(popup_page)
    script, _ = await started(
        FakeConnection("<html>tab</html>"),
        popup,
        all_documents=True,
        allow_multiple_html=True,
    )

    await fire_load(popup)
    popup.detached = True
    popup_page.failing = True

    snapshots = await script.stop()
    assert [s["target"] for s in snapshots] == ["p", "t"]


async def test_target_attaching_at_the_end_is_left_out() -> None:
    setups: list[SessionSetup] = []
    popup = session(FakeConnection("<html>popup</html>", "p"))

    class AttachingPage(FakeConnection):
        async def send(
            self, method: str, params: JSONData, session_id: str
        ) -> JSONData:
            # The popup attaches while the tab is being snapshotted.
            if method == "Page.getFrameTree":
                for setup in setups:
                    setup(popup)
            return await super().send(method, params, session_id)

    tab = session(AttachingPage("<html>tab</html>"))
    script = StoreHTML(StoreHTMLConfig(all_documents=True))
    await script.start(CDPContext(tab, "https://a.test", setups.append))
    for setup in setups:
        setup(tab)

    snapshots = await script.stop()

    assert [s["target"] for s in snapshots] == ["t"]
