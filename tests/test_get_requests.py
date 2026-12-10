import base64
from typing import Any

import pytest
from fake_cdp import fake_session, fire

from dnetcrawl.engines.cdp.script import (
    CDPContext,
    CDPScriptError,
    script_registry,
)
from dnetcrawl.engines.cdp.scripts.network.get_requests import (
    GetRequests,
    GetRequestsConfig,
)
from dnetcrawl.engines.cdp.scripts.network.request_log import RequestLog
from dnetcrawl.protocols.cdp import (
    CDPError,
    JSONData,
    Session,
    SessionSetup,
    TargetType,
)
from dnetcrawl.registry import RegistryError


class FakeConnection:
    """Keeps the commands, and answers them with nothing, a paused
    response's body from `bodies`, or an error for those in `failing`."""

    def __init__(self) -> None:
        self.commands: list[tuple[str, JSONData]] = []
        self.bodies: dict[str, bytes] = {}
        self.failing: set[str] = set()

    async def send(
        self, method: str, params: JSONData, session_id: str
    ) -> JSONData:
        self.commands.append((method, params))
        if method in self.failing:
            raise CDPError(f"'{method}' failed")
        if method == "Fetch.getResponseBody":
            body = self.bodies[params["requestId"]]
            return {
                "body": base64.b64encode(body).decode(),
                "base64Encoded": True,
            }
        return {}

    def sent(self, method: str) -> list[JSONData]:
        return [params for m, params in self.commands if m == method]


def new_session(
    target_id: str = "t",
    kind: TargetType = TargetType.PAGE,
    connection: FakeConnection | None = None,
) -> Session:
    return fake_session(connection or FakeConnection(), target_id, kind)


async def listening() -> tuple[RequestLog, Session]:
    session = new_session()
    log = RequestLog()
    log.listen(session)
    return log, session


async def emit(session: Session, event: str, **params: Any) -> None:
    await fire(session, f"Network.{event}", {"requestId": "r", **params})


async def test_request_gets_its_events() -> None:
    log, session = await listening()

    await emit(session, "requestWillBeSentExtraInfo", headers={"a": "1"})
    await emit(session, "requestWillBeSent", request={"url": "https://a.test"})
    await emit(session, "responseReceivedExtraInfo", headers={"b": "2"})
    await emit(session, "responseReceived", response={"status": 200})
    await emit(session, "loadingFinished", encodedDataLength=10)

    request = log.requests["r"]
    assert request.done
    [hop] = request.hops()
    assert hop.sent["request"] == {"url": "https://a.test"}
    assert hop.response == {"status": 200}
    assert hop.sent_extra is not None
    assert hop.sent_extra["headers"] == {"a": "1"}
    assert hop.received_extra is not None
    assert hop.received_extra["headers"] == {"b": "2"}


async def test_redirect_response_belongs_to_the_hop_before() -> None:
    log, session = await listening()

    await emit(session, "requestWillBeSent", request={"url": "http://a.test"})
    await emit(
        session,
        "requestWillBeSent",
        request={"url": "https://a.test"},
        redirectResponse={"status": 301},
        redirectHasExtraInfo=True,
    )
    await emit(session, "responseReceived", response={"status": 200})

    first, second = log.requests["r"].hops()
    assert first.response == {"status": 301}
    assert second.response == {"status": 200}


async def test_late_extra_info_goes_to_its_own_hop() -> None:
    log, session = await listening()

    await emit(session, "requestWillBeSent", request={"url": "http://a.test"})
    await emit(
        session,
        "requestWillBeSent",
        request={"url": "https://a.test"},
        redirectResponse={"status": 301},
        redirectHasExtraInfo=True,
    )
    await emit(session, "requestWillBeSentExtraInfo", headers={"hop": "0"})
    await emit(session, "requestWillBeSentExtraInfo", headers={"hop": "1"})

    hops = log.requests["r"].hops()
    assert [h.sent_extra and h.sent_extra["headers"] for h in hops] == [
        {"hop": "0"},
        {"hop": "1"},
    ]


async def test_hop_without_extra_info_is_skipped() -> None:
    log, session = await listening()

    # Like an internal HSTS redirect, which never reaches the network.
    await emit(session, "requestWillBeSent", request={"url": "http://a.test"})
    await emit(session, "requestWillBeSentExtraInfo", headers={"hop": "1"})
    await emit(
        session,
        "requestWillBeSent",
        request={"url": "https://a.test"},
        redirectResponse={"status": 307},
        redirectHasExtraInfo=False,
    )

    first, second = log.requests["r"].hops()
    assert first.sent_extra is None
    assert second.sent_extra is not None
    assert second.sent_extra["headers"] == {"hop": "1"}


async def test_failed_request_is_done() -> None:
    log, session = await listening()

    await emit(session, "requestWillBeSent", request={"url": "https://a.test"})
    assert not log.requests["r"].done
    await emit(session, "loadingFailed", errorText="net::ERR_FAILED")

    assert log.requests["r"].done


async def test_extra_info_without_request_has_no_hops() -> None:
    log, session = await listening()

    await emit(session, "requestWillBeSentExtraInfo", headers={})

    assert log.requests["r"].hops() == []


def request(url: str, **params: Any) -> JSONData:
    """The params of a `Network.requestWillBeSent`, for the main frame."""
    return {
        "request": {"url": url, "method": "GET", "headers": {}},
        "timestamp": 1.0,
        "wallTime": 2.0,
        "initiator": {"type": "other"},
        "type": "Document",
        "frameId": "t",
        **params,
    }


def response(url: str, status: int) -> JSONData:
    return {
        "url": url,
        "status": status,
        "mimeType": "text/html",
        "headers": {},
    }


async def started(
    *children: Session, connection: FakeConnection | None = None, **config: Any
) -> tuple[GetRequests, Session]:
    """A started script, with the tab's and `children`'s sessions set up."""
    tab = new_session(connection=connection)
    script = GetRequests(GetRequestsConfig(**config))
    setups: list[SessionSetup] = []
    await script.start(CDPContext(tab, "http://a.test", setups.append))
    for setup in setups:
        for session in (tab, *children):
            for command in setup(session) or ():
                await command
    return script, tab


async def test_redirects_are_hops_of_one_request() -> None:
    script, session = await started()

    await emit(session, "requestWillBeSent", **request("http://a.test"))
    await emit(
        session,
        "requestWillBeSent",
        **request("https://a.test"),
        redirectResponse=response("http://a.test", 301),
        redirectHasExtraInfo=False,
    )
    await emit(
        session,
        "responseReceived",
        response=response("https://a.test", 200),
        timestamp=3.0,
        hasExtraInfo=False,
    )
    await emit(session, "loadingFinished")

    [result] = await script.stop()
    assert result["id"] == "r"
    assert result["finished"]
    assert result["error"] is None
    first, second = result["hops"]
    assert first["url"] == "http://a.test"
    assert first["response"] is not None
    assert first["response"]["status"] == 301
    assert first["response"]["timestamp"] == 1.0
    assert second["response"] is not None
    assert second["response"]["status"] == 200
    assert second["response"]["timestamp"] == 3.0


async def test_third_party_is_what_the_browser_says() -> None:
    script, session = await started()

    for request_id, same_site in [("a", True), ("b", False)]:
        sent = request("https://a.test")
        sent["request"]["isSameSite"] = same_site
        await emit(session, "requestWillBeSent", **sent, requestId=request_id)
    # From a browser that doesn't say.
    await emit(session, "requestWillBeSent", **request("https://a.test"))

    requests = await script.stop()
    assert [r["hops"][0]["third_party"] for r in requests] == [
        False,
        True,
        None,
    ]


async def test_main_request_finishes_the_script() -> None:
    script, session = await started(only_main_request=True)

    # A request of another frame comes first.
    await emit(
        session,
        "requestWillBeSent",
        **request("https://b.test", frameId="f"),
        requestId="other",
    )
    await emit(session, "requestWillBeSent", **request("https://a.test"))
    assert not script.is_finished()
    await emit(session, "loadingFailed", errorText="net::ERR_ABORTED")

    assert script.is_finished()
    [result] = await script.stop()
    assert result["id"] == "r"
    assert result["error"] == {
        "error_text": "net::ERR_ABORTED",
        "canceled": None,
        "blocked_reason": None,
    }


async def test_urls_are_truncated() -> None:
    script, session = await started()
    url = "data:text/plain," + "a" * 2000

    await emit(session, "requestWillBeSent", **request(url))

    [result] = await script.stop()
    assert len(result["hops"][0]["url"]) == 1000


async def test_unexpected_data_fails_the_script() -> None:
    script, session = await started()

    await emit(session, "requestWillBeSent", **request("https://a.test"))
    await emit(
        session,
        "responseReceived",
        response={**response("https://a.test", 200), "status": "200"},
        timestamp=3.0,
    )

    with pytest.raises(CDPScriptError, match=r"expected int @ \$\.hops\[0\]"):
        await script.stop()


@pytest.mark.parametrize("all_targets", [False, True])
async def test_requests_are_kept_by_the_target_they_are_sent_in(
    all_targets: bool,
) -> None:
    connection = FakeConnection()
    worker = new_session("w", TargetType.WORKER, connection)
    script, tab = await started(
        worker, connection=connection, all_targets=all_targets
    )

    # A worker's script: sent in its page, answered in the worker.
    script_request = request("https://a.test/w.js", type="Script")
    await emit(tab, "requestWillBeSent", **script_request)
    await emit(
        worker,
        "responseReceived",
        response=response("https://a.test/w.js", 200),
        timestamp=3.0,
    )
    await emit(worker, "loadingFinished")
    await emit(
        worker,
        "requestWillBeSent",
        **request("https://a.test/data", type="Fetch", frameId=None),
        requestId="w1",
    )

    requests = await script.stop()
    seen = [(r["id"], r["target"], r["finished"]) for r in requests]
    worker_requests = [("w1", "w", False)] if all_targets else []
    assert seen == [("r", "t", True), *worker_requests]
    # Only where it keeps requests.
    no_cache = {"cacheDisabled": True}
    assert connection.sent("Network.setCacheDisabled") == [no_cache] * (
        2 if all_targets else 1
    )


@pytest.mark.parametrize("disable_cache", [False, True])
async def test_disable_cache_turns_the_cache_off(disable_cache: bool) -> None:
    connection = FakeConnection()
    await started(connection=connection, disable_cache=disable_cache)

    disabled = connection.sent("Network.setCacheDisabled")
    assert disabled == ([{"cacheDisabled": True}] if disable_cache else [])


async def test_main_request_is_the_tabs() -> None:
    popup = new_session("p")
    script, _ = await started(popup, all_targets=True, only_main_request=True)

    # A popup's main frame has its own id.
    await emit(
        popup, "requestWillBeSent", **request("https://b.test", frameId="p")
    )

    assert not script.is_finished()
    assert await script.stop() == []


async def pause_response(
    session: Session,
    content_type: str,
    status: int = 200,
    length: int | None = None,
    **params: Any,
) -> None:
    """A `Fetch.requestPaused` for the response of request "r"."""
    headers = [{"name": "Content-Type", "value": content_type}]
    if length is not None:
        headers.append({"name": "content-length", "value": str(length)})
    await fire(
        session,
        "Fetch.requestPaused",
        {
            "requestId": "fetch-r",
            "networkId": "r",
            "request": {"url": "https://a.test"},
            "responseStatusCode": status,
            "responseHeaders": headers,
            **params,
        },
    )


async def answer_request(session: Session) -> None:
    await emit(session, "requestWillBeSent", **request("https://a.test"))
    await emit(
        session,
        "responseReceived",
        response=response("https://a.test", 200),
        timestamp=3.0,
    )


async def test_body_of_a_matching_response_is_stored() -> None:
    connection = FakeConnection()
    connection.bodies["fetch-r"] = b"<p>hi</p>"
    script, tab = await started(
        connection=connection, body_mime_types=["text/*"]
    )

    await pause_response(tab, "text/html; charset=utf-8")
    await answer_request(tab)

    [result] = await script.stop()
    final = result["hops"][-1]["response"]
    assert final is not None
    assert final["body"] is not None
    assert final["body"].read_bytes() == b"<p>hi</p>"
    assert connection.sent("Fetch.continueRequest") == [
        {"requestId": "fetch-r"}
    ]


@pytest.mark.parametrize(
    ("content_type", "status", "failing"),
    [
        ("image/png", 200, set()),
        # A redirect has no body.
        ("text/html", 301, set()),
        ("text/html", 200, {"Fetch.getResponseBody"}),
    ],
)
async def test_other_responses_have_no_body_but_go_on(
    content_type: str, status: int, failing: set[str]
) -> None:
    connection = FakeConnection()
    connection.failing = failing
    script, tab = await started(
        connection=connection, body_mime_types=["text/*"]
    )

    await pause_response(tab, content_type, status)
    await answer_request(tab)

    [result] = await script.stop()
    final = result["hops"][-1]["response"]
    assert final is not None
    assert final["body"] is None
    assert connection.sent("Fetch.continueRequest") == [
        {"requestId": "fetch-r"}
    ]


async def test_responses_only_pause_with_body_mime_types() -> None:
    connection = FakeConnection()
    await started(connection=connection)
    with_bodies = FakeConnection()
    worker = new_session("w", TargetType.WORKER, with_bodies)
    await started(
        worker, connection=with_bodies, all_targets=True, body_mime_types=["*"]
    )

    assert connection.sent("Fetch.enable") == []
    # Only the tab's: a dedicated worker has no `Fetch`.
    assert len(with_bodies.sent("Fetch.enable")) == 1


@pytest.mark.parametrize("length", [11, None])
async def test_body_over_the_size_limit_is_not_stored(
    length: int | None,
) -> None:
    connection = FakeConnection()
    connection.bodies["fetch-r"] = b"<p>hi!!</p>"
    script, tab = await started(
        connection=connection, body_mime_types=["text/*"], body_size_limit=10
    )

    await pause_response(tab, "text/html", length=length)
    await answer_request(tab)

    [result] = await script.stop()
    final = result["hops"][-1]["response"]
    assert final is not None
    assert final["body"] is None
    # Its length says it is too large before reading it.
    read = connection.sent("Fetch.getResponseBody")
    assert read == ([] if length else [{"requestId": "fetch-r"}])


async def test_request_id_sent_in_two_targets_fails_the_script() -> None:
    worker = new_session("w", TargetType.WORKER)
    script, tab = await started(worker, all_targets=True)

    await emit(tab, "requestWillBeSent", **request("https://a.test"))
    await emit(worker, "requestWillBeSent", **request("https://a.test/w.js"))

    with pytest.raises(
        CDPScriptError, match="Request r was sent in several targets: t, w"
    ):
        await script.stop()


@pytest.mark.parametrize(
    ("resource_types", "patterns"),
    [
        ([], [{"urlPattern": "*", "requestStage": "Response"}]),
        (
            ["Document", "Fetch"],
            [
                {
                    "urlPattern": "*",
                    "requestStage": "Response",
                    "resourceType": t,
                }
                for t in ["Document", "Fetch"]
            ],
        ),
    ],
)
async def test_only_responses_of_body_resource_types_pause(
    resource_types: list[str], patterns: list[JSONData]
) -> None:
    connection = FakeConnection()
    await started(
        connection=connection,
        body_mime_types=["*"],
        body_resource_types=resource_types,
    )

    assert connection.sent("Fetch.enable") == [{"patterns": patterns}]


def test_unknown_resource_type_is_a_config_error() -> None:
    with pytest.raises(RegistryError, match="document"):
        script_registry.create(
            "GetRequests",
            {"body_mime_types": ["*"], "body_resource_types": ["document"]},
        )
