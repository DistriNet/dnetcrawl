import pytest
from fake_cdp import fake_session, fire_load

from dnetcrawl.engines.cdp.script import CDPContext, CDPScriptError
from dnetcrawl.engines.cdp.scripts.network.get_cookies import (
    GetCookies,
    GetCookiesConfig,
)
from dnetcrawl.protocols.cdp import (
    CDPError,
    JSONData,
    Session,
)

COOKIE = {
    "name": "a",
    "value": "1",
    "domain": "a.test",
    "path": "/",
    "expires": -1,
    "size": 2,
    "httpOnly": False,
    "secure": True,
    "session": True,
    "sameSite": "Lax",
    "priority": "Medium",
    "sourceScheme": "Secure",
    "sourcePort": 443,
    "partitionKey": {"topLevelSite": "https://a.test"},
    # Not in `Cookie`, so dropped.
    "sameParty": False,
}


class FakeConnection:
    """Answers the cookie commands with `cookies`, or fails them."""

    def __init__(self, cookies: list[JSONData]) -> None:
        self.cookies = cookies
        self.failing = False
        self.sent: list[tuple[str, JSONData]] = []

    async def send(
        self, method: str, params: JSONData, session_id: str
    ) -> JSONData:
        self.sent.append((method, params))
        if self.failing:
            raise CDPError(f"'{method}' failed")
        return {"cookies": self.cookies}


async def started(
    connection: FakeConnection, **config: list[str]
) -> tuple[GetCookies, Session]:
    tab = fake_session(connection)
    script = GetCookies(GetCookiesConfig(**config))
    await script.start(CDPContext(tab, "https://a.test", lambda _: None))
    return script, tab


async def test_cookies_are_taken_at_the_end() -> None:
    connection = FakeConnection([COOKIE])
    script, tab = await started(connection)

    await fire_load(tab)
    assert script.is_finished()
    connection.cookies = [{**COOKIE, "value": "2"}]

    [cookie] = await script.stop()
    assert cookie["value"] == "2"
    assert cookie["http_only"] is False
    assert cookie["same_site"] == "Lax"
    assert cookie["partition_key"] == {"topLevelSite": "https://a.test"}
    assert "same_party" not in cookie
    assert connection.sent[-1] == ("Storage.getCookies", {})


async def test_cookies_of_the_load_are_kept_when_the_end_fails() -> None:
    connection = FakeConnection([COOKIE])
    script, tab = await started(connection)

    await fire_load(tab)
    connection.failing = True

    assert [c["name"] for c in await script.stop()] == ["a"]


async def test_no_cookies_fail_the_script() -> None:
    connection = FakeConnection([COOKIE])
    connection.failing = True
    script, tab = await started(connection)

    await fire_load(tab)

    assert not script.is_finished()
    with pytest.raises(CDPScriptError, match="Couldn't get the cookies"):
        await script.stop()


async def test_cookie_urls_only_get_their_cookies() -> None:
    connection = FakeConnection([COOKIE])
    script, _ = await started(connection, cookie_urls=["https://a.test"])

    await script.stop()

    assert connection.sent == [
        ("Network.getCookies", {"urls": ["https://a.test"]})
    ]
