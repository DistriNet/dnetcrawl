import dataclasses
import enum
from typing import Any, Self


class TargetType(enum.StrEnum):
    """The type of a target, as Chrome reports it."""

    PAGE = "page"
    TAB = "tab"
    IFRAME = "iframe"
    WORKER = "worker"
    SHARED_WORKER = "shared_worker"
    SERVICE_WORKER = "service_worker"
    WORKLET = "worklet"
    SHARED_STORAGE_WORKLET = "shared_storage_worklet"
    AUCTION_WORKLET = "auction_worklet"
    BACKGROUND_PAGE = "background_page"
    WEBVIEW = "webview"
    BROWSER = "browser"
    BROWSER_UI = "browser_ui"
    ASSISTIVE_TECHNOLOGY = "assistive_technology"
    OTHER = "other"

    @classmethod
    def _missing_(cls, value: object) -> "TargetType":
        # Types added by newer Chrome versions.
        return cls.OTHER


@dataclasses.dataclass(frozen=True)
class TargetInfo:
    """A target of the browser, as `Target.TargetInfo` describes it."""

    target_id: str
    type: TargetType
    title: str
    url: str
    # Whether any client is attached to it.
    attached: bool
    opener_id: str | None = None
    browser_context_id: str | None = None

    @classmethod
    def from_cdp(cls, info: dict[str, Any]) -> Self:
        return cls(
            target_id=info["targetId"],
            type=TargetType(info["type"]),
            title=info["title"],
            url=info["url"],
            attached=info["attached"],
            opener_id=info.get("openerId"),
            browser_context_id=info.get("browserContextId"),
        )
