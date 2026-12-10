"""Sessions on a fake connection, for script tests."""

from typing import cast

from dnetcrawl.protocols.cdp import (
    Connection,
    JSONData,
    Session,
    TargetInfo,
    TargetType,
)


def fake_session(
    connection: object,
    target_id: str = "t",
    kind: TargetType = TargetType.PAGE,
) -> Session:
    """A session that sends its commands to `connection.send`."""
    target = TargetInfo(
        target_id=target_id, type=kind, title="", url="", attached=True
    )
    return Session(cast(Connection, connection), f"s-{target_id}", target)


async def fire(
    session: Session, event: str, params: JSONData | None = None
) -> None:
    """Calls `session`'s callbacks of `event`, as Chrome sending it would."""
    for _, callback in session.callbacks(event):
        await callback(params or {})


async def fire_load(session: Session) -> None:
    await fire(session, "Page.loadEventFired")
