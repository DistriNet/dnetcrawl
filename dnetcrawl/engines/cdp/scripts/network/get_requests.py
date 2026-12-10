import dataclasses
from collections.abc import Awaitable, Iterator
from typing import Any, TypedDict

from dnetcrawl.engines.cdp.script import (
    CDPContext,
    CDPScript,
    CDPScriptError,
    script_registry,
)
from dnetcrawl.engines.cdp.scripts.network import request_log
from dnetcrawl.engines.cdp.scripts.network.response_bodies import (
    ResourceType,
    ResponseBodies,
)
from dnetcrawl.file import File
from dnetcrawl.protocols.cdp.session import JSONData, Session
from dnetcrawl.protocols.cdp.target import TargetType
from dnetcrawl.registry import Configured
from dnetcrawl.utils.parsing import ParseError, parse_camel_case

# The types below take CDP's names, in snake case, where they share them.


class Response(TypedDict):
    url: str
    status: int
    mime_type: str
    remote_ip_address: str | None
    protocol: str | None
    # When it arrived, in seconds like the request's `timestamp`.
    timestamp: float
    headers: dict[str, Any]
    # As received (e.g. with `Set-Cookie`); None without extra info.
    extra_headers: dict[str, Any] | None
    # With `body_mime_types`, when it matches.
    body: File | None


class Hop(TypedDict):
    """One request of a redirect chain."""

    url: str
    method: str
    # A `ResourceType`.
    type: str | None
    frame_id: str | None
    # As CDP's `Network.Initiator`.
    initiator: dict[str, Any]
    # Seconds since an arbitrary point; `wall_time` since the epoch.
    timestamp: float
    wall_time: float
    # Whether the browser sees it as cross-site to the page; None when the
    # browser doesn't say.
    third_party: bool | None
    post_data: str | None
    # As the page made them, e.g. without cookies.
    headers: dict[str, Any]
    # As sent; None without extra info.
    extra_headers: dict[str, Any] | None
    # Its redirect or final response.
    response: Response | None


class LoadingError(TypedDict):
    error_text: str
    canceled: bool | None
    blocked_reason: str | None


class Request(TypedDict):
    """A request and its redirects, which share its id."""

    id: str
    # The id of the target it was sent in (see `GetTargets`), which isn't
    # always the one that gets the response.
    target: str
    hops: list[Hop]
    # Whether it loaded completely.
    finished: bool
    error: LoadingError | None


@dataclasses.dataclass
class GetRequestsConfig:
    only_main_request: bool = False
    url_size_limit: int | None = 1000
    # Also the requests of every target in the tab or opened from it (see
    # `GetTargets`). Otherwise only the tab's, which include its same-site
    # iframes'.
    all_targets: bool = False
    # Every request then goes to the network; otherwise a cached resource has
    # no extra info.
    disable_cache: bool = True
    # `fnmatch` patterns of the MIME types whose response body to store.
    # Every response of `body_resource_types` then pauses until the script
    # saw it, a matching one until it has its body, so leave out streams. A
    # service worker's answers have no body; only its own request (with
    # `all_targets`) has it.
    body_mime_types: list[str] = dataclasses.field(default_factory=list)
    # In bytes; larger bodies aren't stored. Chrome reads a body without a
    # `Content-Length` whole before its size is known.
    body_size_limit: int | None = 10_000_000
    # Only responses of these types pause for `body_mime_types`; all when
    # empty.
    body_resource_types: list[ResourceType] = dataclasses.field(
        default_factory=list
    )


@script_registry.register("GetRequests")
class GetRequests(CDPScript[list[Request]], Configured[GetRequestsConfig]):
    async def start(self, context: CDPContext) -> None:
        self.__tab = context.tab
        # Also the id of the tab's main frame.
        self.__tab_id = context.tab.target.target_id
        self.__log = request_log.RequestLog()
        self.__bodies = (
            ResponseBodies(
                self.config.body_mime_types,
                self.config.body_size_limit,
                self.config.body_resource_types,
            )
            if self.config.body_mime_types
            else None
        )
        context.for_each_session(self.__setup)

    def __setup(self, session: Session) -> Iterator[Awaitable[object]]:
        # Every session: a request's events can come in another target's.
        self.__log.listen(session)
        if session is not self.__tab and not self.config.all_targets:
            return
        if self.config.disable_cache:
            yield session.Network.setCacheDisabled(cacheDisabled=True)
        # Dedicated workers have no `Fetch`; their page sends their requests.
        if self.__bodies and session.target.type != TargetType.WORKER:
            yield self.__bodies.listen(session)

    async def stop(self) -> list[Request]:
        requests = [
            request
            for request in self.__log.requests.values()
            if request.targets
            and (self.config.all_targets or request.targets[0] == self.__tab_id)
        ]
        if self.config.only_main_request:
            main = self.__main()
            requests = [] if main is None else [main]
        for logged in requests:
            # The log groups requests by id across targets.
            if len(set(logged.targets)) > 1:
                raise CDPScriptError(
                    f"Request {logged.id} was sent in several targets: "
                    f"{', '.join(dict.fromkeys(logged.targets))}"
                )
        try:
            parsed = [
                parse_camel_case(_request(request), Request)
                for request in requests
            ]
        except ParseError as e:
            raise CDPScriptError(f"Unexpected request data: {e}") from e
        for request in parsed:
            # Only a request's final response has a body.
            final = request["hops"][-1]["response"]
            if final is not None and self.__bodies:
                final["body"] = self.__bodies.bodies.get(request["id"])
        if self.config.url_size_limit:
            for request in parsed:
                _truncate_urls(request, self.config.url_size_limit)
        return parsed

    def is_finished(self) -> bool:
        # Otherwise requests come until the timeout.
        if not self.config.only_main_request:
            return False
        main = self.__main()
        return main is not None and main.done

    def __main(self) -> request_log.Request | None:
        """The request of the page itself: the first document of the tab's
        main frame."""
        return next(
            (
                request
                for request in self.__log.requests.values()
                if request.sent
                and request.sent[0].get("type") == "Document"
                and request.sent[0].get("frameId") == self.__tab_id
            ),
            None,
        )


def _request(request: request_log.Request) -> JSONData:
    """`request` as its events give it, for `Request`."""
    return {
        "id": request.id,
        "target": request.targets[0],
        "hops": [_hop(hop) for hop in request.hops()],
        "finished": request.finished is not None,
        "error": request.failed,
    }


def _hop(hop: request_log.Hop) -> JSONData:
    request = hop.sent.get("request", {})
    same_site = request.get("isSameSite")
    return {
        **hop.sent,
        **request,
        "third_party": None if same_site is None else not same_site,
        "extra_headers": _headers(hop.sent_extra),
        "response": _response(hop),
    }


def _response(hop: request_log.Hop) -> JSONData | None:
    if hop.received is None or hop.response is None:
        return None
    return {
        **hop.response,
        "timestamp": hop.received.get("timestamp"),
        "extra_headers": _headers(hop.received_extra),
    }


def _headers(extra_info: JSONData | None) -> JSONData | None:
    return None if extra_info is None else extra_info.get("headers")


def _truncate_urls(request: Request, limit: int) -> None:
    for hop in request["hops"]:
        hop["url"] = hop["url"][:limit]
        if isinstance(url := hop["initiator"].get("url"), str):
            hop["initiator"]["url"] = url[:limit]
        if hop["response"] is not None:
            hop["response"]["url"] = hop["response"]["url"][:limit]
