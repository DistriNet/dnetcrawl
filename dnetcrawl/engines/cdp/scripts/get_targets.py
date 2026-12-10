from typing import Any, TypedDict

from dnetcrawl.engines.cdp.script import CDPContext, CDPScript, script_registry
from dnetcrawl.protocols.cdp import Session


class Target(TypedDict):
    # Chrome's target id, which other scripts' records can refer to.
    id: str
    # A `TargetType`.
    type: str
    # Its last URL; empty for an iframe that never navigated.
    url: str
    # The target it is in; `None` for the tab, popups and shared workers.
    parent: str | None
    # The page that opened it, for popups.
    opener: str | None
    crashed: bool


@script_registry.register("GetTargets")
class GetTargets(CDPScript[list[Target]]):
    """The tab and every target in it or opened from it: cross-site iframes,
    workers, service workers, popups and shared workers. `parent` and
    `opener` make it a tree."""

    async def start(self, context: CDPContext) -> None:
        # By target id; a target attached again replaces its earlier one.
        self.sessions: dict[str, Session] = {}
        self.crashed: set[str] = set()
        context.for_each_session(self.setup)

    def setup(self, session: Session) -> None:
        target_id = session.target.target_id
        self.sessions[target_id] = session

        async def on_crash(_: dict[str, Any]) -> None:
            self.crashed.add(target_id)

        session.Inspector.targetCrashed = on_crash

    async def stop(self) -> list[Target]:
        return [
            {
                "id": target_id,
                "type": session.target.type,
                "url": session.target.url,
                "parent": _parent(session),
                "opener": session.target.opener_id,
                "crashed": target_id in self.crashed,
            }
            for target_id, session in self.sessions.items()
        ]

    def is_finished(self) -> bool:
        return True


def _parent(session: Session) -> str | None:
    # The browser's target id is empty.
    return session.parent.target.target_id or None if session.parent else None
