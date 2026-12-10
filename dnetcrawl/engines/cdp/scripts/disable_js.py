import dataclasses
from collections.abc import Awaitable, Iterator

from dnetcrawl.engines.cdp.script import CDPContext, CDPScript, script_registry
from dnetcrawl.protocols.cdp import Session, TargetType
from dnetcrawl.registry import Configured


@dataclasses.dataclass
class DisableJSConfig:
    # Only the tab's session, which covers same-process frames; cross-site
    # iframes, their workers and popups still run JavaScript.
    only_tab: bool = False


@script_registry.register("DisableJS")
class DisableJS(CDPScript[None], Configured[DisableJSConfig]):
    """Turns JavaScript off in the page and its frames, so no worker starts
    either."""

    async def start(self, context: CDPContext) -> None:
        if self.config.only_tab:
            await context.tab.Emulation.setScriptExecutionDisabled(value=True)
        else:
            context.for_each_session(self.setup)

    def setup(self, session: Session) -> Iterator[Awaitable[object]]:
        if session.target.type in (TargetType.PAGE, TargetType.IFRAME):
            yield session.Emulation.setScriptExecutionDisabled(value=True)

    async def stop(self) -> None:
        pass

    def is_finished(self) -> bool:
        return True
