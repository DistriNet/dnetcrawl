import base64
import fnmatch
import logging
from collections.abc import Awaitable
from typing import Literal

from dnetcrawl.file import File
from dnetcrawl.protocols.cdp.session import (
    CDPConnectionClosedError,
    CDPError,
    JSONData,
    Session,
)

log = logging.getLogger(__name__)

# CDP's `Network.ResourceType`: what the page requested it for, known before
# the response (unlike its MIME type).
type ResourceType = Literal[
    "Document",  # A page's or iframe's.
    "Stylesheet",
    "Image",
    "Media",  # Audio and video.
    "Font",
    "Script",  # Also a worker's.
    "TextTrack",  # Subtitles.
    "XHR",  # `XMLHttpRequest`.
    "Fetch",  # `fetch()`.
    "Prefetch",
    "EventSource",
    "WebSocket",
    "Manifest",
    "SignedExchange",
    "Ping",  # `navigator.sendBeacon()`, `<a ping>`.
    "CSPViolationReport",
    "Preflight",  # CORS.
    "FedCM",
    "EmailVerification",
    "Other",
]


class ResponseBodies:
    """The bodies of the responses whose MIME type matches one of
    `mime_types` (`fnmatch` patterns), by the request's Network id, up to
    `size_limit` bytes.

    Every response of `resource_types` (all without) pauses (`Fetch`) before
    it reaches the page, so its body is kept even when the page navigates
    away right after. A matching one stays paused until it has its body, so
    a stream waits for its end. Answers of a service worker don't pause.
    """

    def __init__(
        self,
        mime_types: list[str],
        size_limit: int | None,
        resource_types: list[ResourceType],
    ) -> None:
        self.mime_types = mime_types
        self.size_limit = size_limit
        self.resource_types = resource_types
        self.bodies: dict[str, File] = {}

    def listen(self, session: Session) -> Awaitable[object]:
        """Starts pausing `session`'s responses, once the returned command
        is sent."""

        async def paused(params: JSONData) -> None:
            await self.__paused(session, params)

        session.Fetch.requestPaused = paused
        pattern = {"urlPattern": "*", "requestStage": "Response"}
        patterns = [{**pattern, "resourceType": t} for t in self.resource_types]
        return session.Fetch.enable(patterns=patterns or [pattern])

    async def __paused(self, session: Session, params: JSONData) -> None:
        try:
            if (network_id := self.__wanted(params)) is not None:
                body = await session.Fetch.getResponseBody(
                    requestId=params["requestId"]
                )
                content = (
                    base64.b64decode(body["body"])
                    if body["base64Encoded"]
                    else body["body"].encode()
                )
                # Without a `Content-Length`, only known now.
                if not self.__too_large(len(content)):
                    name = f"response-{network_id}"
                    self.bodies[network_id] = File(name, content=content)
        except (CDPError, CDPConnectionClosedError) as e:
            log.debug("No response body", extra={"error": str(e)})
        finally:
            try:
                await session.Fetch.continueRequest(
                    requestId=params["requestId"]
                )
            except (CDPError, CDPConnectionClosedError) as e:
                # The page may have closed.
                log.debug("Response not continued", extra={"error": str(e)})

    def __wanted(self, params: JSONData) -> str | None:
        """The Network id of the request, if its body is wanted."""
        status = params.get("responseStatusCode")
        # Without a status it failed; a redirect has no body to keep.
        if status is None or 300 <= status < 400:
            return None
        content_type = _header(params, "content-type") or ""
        mime_type = content_type.split(";")[0].strip().lower()
        if not any(fnmatch.fnmatch(mime_type, p) for p in self.mime_types):
            return None
        length = _header(params, "content-length")
        if (
            length is not None
            and length.isdigit()
            and self.__too_large(int(length))
        ):
            return None
        network_id: str | None = params.get("networkId")
        return network_id

    def __too_large(self, size: int) -> bool:
        return self.size_limit is not None and size > self.size_limit


def _header(params: JSONData, name: str) -> str | None:
    """A response header of a `Fetch.requestPaused`, by lowercase name."""
    return next(
        (
            header["value"]
            for header in params.get("responseHeaders", [])
            if header["name"].lower() == name
        ),
        None,
    )
