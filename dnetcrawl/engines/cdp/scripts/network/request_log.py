import dataclasses

from dnetcrawl.protocols.cdp.session import JSONData, Session


@dataclasses.dataclass(frozen=True)
class Hop:
    """One request of a redirect chain, with the params of its events."""

    # `Network.requestWillBeSent`.
    sent: JSONData
    # The event with its response: `Network.responseReceived`, or for a
    # redirect the next hop's `Network.requestWillBeSent`.
    received: JSONData | None = None
    # `Network.requestWillBeSentExtraInfo`.
    sent_extra: JSONData | None = None
    # `Network.responseReceivedExtraInfo`.
    received_extra: JSONData | None = None

    @property
    def response(self) -> JSONData | None:
        """Its `Network.Response`."""
        if self.received is None:
            return None
        key = "response" if "response" in self.received else "redirectResponse"
        response: JSONData | None = self.received.get(key)
        return response


@dataclasses.dataclass
class Request:
    """A request and its redirects, which share its id, with the params of
    their events as they arrived."""

    id: str
    # The id of the target each `Network.requestWillBeSent` came in.
    targets: list[str] = dataclasses.field(default_factory=list)
    # `Network.requestWillBeSent`, one per hop.
    sent: list[JSONData] = dataclasses.field(default_factory=list)
    # `Network.requestWillBeSentExtraInfo`.
    sent_extra: list[JSONData] = dataclasses.field(default_factory=list)
    # `Network.responseReceived`, for the last hop.
    received: JSONData | None = None
    # `Network.responseReceivedExtraInfo`.
    received_extra: list[JSONData] = dataclasses.field(default_factory=list)
    # `Network.loadingFinished` or `Network.loadingFailed`.
    finished: JSONData | None = None
    failed: JSONData | None = None

    @property
    def done(self) -> bool:
        return self.finished is not None or self.failed is not None

    def hops(self) -> list[Hop]:
        """Its redirect chain, each hop with its events.

        The extra info events come in any order with the others, and not for
        every hop, so each goes to the next hop that has them.
        """
        # A redirect's response and flag come with the next hop.
        received = self.sent[1:]
        has_extra = [sent.get("redirectHasExtraInfo") for sent in received]
        if self.received is not None:
            received = [*received, self.received]
            has_extra.append(self.received.get("hasExtraInfo"))
        sent_extra = iter(self.sent_extra)
        received_extra = iter(self.received_extra)
        hops = []
        for i, sent in enumerate(self.sent):
            # Unknown until its response, or from an older browser.
            if i >= len(has_extra) or has_extra[i] is not False:
                extras = next(sent_extra, None), next(received_extra, None)
            else:
                extras = None, None
            hops.append(
                Hop(sent, received[i] if i < len(received) else None, *extras)
            )
        return hops


class RequestLog:
    """The requests of the sessions it listens to, by request id.

    A request's events can come in different targets' sessions under the same
    id. Needs Network enabled on each session.
    """

    def __init__(self) -> None:
        self.requests: dict[str, Request] = {}

    def listen(self, session: Session) -> None:
        target_id = session.target.target_id

        async def sent(params: JSONData) -> None:
            request = self.__request(params)
            request.targets.append(target_id)
            request.sent.append(params)

        session.Network.requestWillBeSent = sent
        session.Network.requestWillBeSentExtraInfo = self.__sent_extra
        session.Network.responseReceived = self.__received
        session.Network.responseReceivedExtraInfo = self.__received_extra
        session.Network.loadingFinished = self.__finished
        session.Network.loadingFailed = self.__failed

    def __request(self, params: JSONData) -> Request:
        request_id = params["requestId"]
        if request_id not in self.requests:
            self.requests[request_id] = Request(request_id)
        return self.requests[request_id]

    async def __sent_extra(self, params: JSONData) -> None:
        self.__request(params).sent_extra.append(params)

    async def __received(self, params: JSONData) -> None:
        self.__request(params).received = params

    async def __received_extra(self, params: JSONData) -> None:
        self.__request(params).received_extra.append(params)

    async def __finished(self, params: JSONData) -> None:
        self.__request(params).finished = params

    async def __failed(self, params: JSONData) -> None:
        self.__request(params).failed = params
