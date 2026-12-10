import base64
from typing import Any, cast

import pytest
from fake_cdp import fake_session, fire_load

from dnetcrawl.engines.cdp.script import CDPContext, CDPScriptError
from dnetcrawl.engines.cdp.scripts.page.take_screenshot import (
    TakeScreenshot,
    TakeScreenshotConfig,
)
from dnetcrawl.protocols.cdp import (
    CDPError,
    JSONData,
    Session,
)


class FakeConnection:
    """Answers screenshots with their params, and the page's size; fails the
    methods in `failing`."""

    def __init__(self) -> None:
        self.failing: set[str] = set()

    async def send(
        self, method: str, params: JSONData, session_id: str
    ) -> JSONData:
        if method in self.failing:
            raise CDPError(f"'{method}' failed")
        match method:
            case "Page.getLayoutMetrics":
                size = {"x": 0, "y": 0, "width": 800, "height": 3000}
                return {"cssContentSize": size, "contentSize": size}
            case "Page.captureScreenshot":
                data = repr(sorted(params.items())).encode()
                return {"data": base64.b64encode(data).decode()}
        raise AssertionError(f"Unexpected '{method}'")


async def started(
    page: FakeConnection, **config: Any
) -> tuple[TakeScreenshot, Session]:
    tab = fake_session(page)
    script = TakeScreenshot(TakeScreenshotConfig(**config))
    await script.start(CDPContext(tab, "https://a.test", lambda _: None))
    return script, tab


def params(screenshot: Any) -> str:
    return cast(str, screenshot.read_bytes().decode())


async def test_viewport_is_taken_at_the_load_event() -> None:
    script, tab = await started(FakeConnection())

    await fire_load(tab)

    assert script.is_finished()
    screenshots = await script.stop()
    assert screenshots["full_page"] is None
    viewport = screenshots["viewport"]
    assert viewport is not None
    assert viewport.name == "screenshot-viewport.png"
    assert params(viewport) == "[('format', 'png')]"


async def test_full_page_is_clipped_to_the_content() -> None:
    script, _ = await started(
        FakeConnection(),
        viewport=False,
        full_page=True,
        format="jpeg",
        quality=80,
    )

    screenshots = await script.stop()

    full_page = screenshots["full_page"]
    assert full_page is not None
    assert full_page.name == "screenshot-full-page.jpeg"
    assert "'width': 800, 'height': 3000" in params(full_page)
    assert "('captureBeyondViewport', True)" in params(full_page)
    assert "('quality', 80)" in params(full_page)


async def test_a_failed_screenshot_is_retried_at_the_end() -> None:
    page = FakeConnection()
    page.failing = {"Page.getLayoutMetrics"}
    script, tab = await started(page, full_page=True)

    await fire_load(tab)
    assert not script.is_finished()
    page.failing = set()

    screenshots = await script.stop()
    assert screenshots["viewport"] is not None
    assert screenshots["full_page"] is not None


async def test_one_failed_screenshot_is_none() -> None:
    page = FakeConnection()
    page.failing = {"Page.getLayoutMetrics"}
    script, _ = await started(page, full_page=True)

    screenshots = await script.stop()

    assert screenshots["viewport"] is not None
    assert screenshots["full_page"] is None


async def test_no_screenshot_fails_the_script() -> None:
    page = FakeConnection()
    page.failing = {"Page.captureScreenshot"}
    script, _ = await started(page)

    with pytest.raises(CDPScriptError, match="viewport"):
        await script.stop()


@pytest.mark.parametrize(
    ("config", "error"),
    [
        ({"viewport": False}, "Set viewport, full_page or both"),
        ({"quality": 80}, "A png has no quality"),
        ({"format": "jpeg", "quality": 101}, "between 0 and 100"),
    ],
)
def test_invalid_config_is_refused(config: dict[str, Any], error: str) -> None:
    with pytest.raises(ValueError, match=error):
        TakeScreenshotConfig(**config)
