"""A site with every kind of target a page has: a cross-site iframe with a
cross-site iframe and a worker of its own, a worker and a service worker,
which attach through the page; a popup with a worker and a `noopener` popup of
its own, and a shared worker, which attach through the browser.

Its popups need `allow_popups`.
"""

import http.server
import urllib.parse
from typing import Any

# Each script reports a fetch to /r/<name>, with what the injected script set.
REPORT = "fetch('/r/{name}?injected=' + self.injected);"
PAGES = {
    # On localhost.
    "/": (
        "text/html",
        """<iframe src="http://127.0.0.1:{port}/frame"></iframe>"""
        # A same-site iframe, in the page's process.
        """<iframe srcdoc="<p>same-site</p>"></iframe><script>"""
        + REPORT.format(name="page")
        + """document.cookie = 'page=1';
        new Worker('/worker.js');
        navigator.serviceWorker.register('/service-worker.js');
        window.open('/popup');
        new SharedWorker('/shared-worker.js');</script>""",
    ),
    "/worker.js": ("text/javascript", REPORT.format(name="worker")),
    "/service-worker.js": (
        "text/javascript",
        "self.addEventListener('install', e => e.waitUntil("
        + REPORT.format(name="service-worker").rstrip(";")
        + "));",
    ),
    "/popup": (
        "text/html",
        "<script>"
        + REPORT.format(name="popup")
        + """new Worker('/popup-worker.js');
        window.open('/nested-popup', '_blank', 'noopener');</script>""",
    ),
    "/popup-worker.js": (
        "text/javascript",
        REPORT.format(name="popup-worker"),
    ),
    "/nested-popup": (
        "text/html",
        "<script>" + REPORT.format(name="nested-popup") + "</script>",
    ),
    "/shared-worker.js": (
        "text/javascript",
        REPORT.format(name="shared-worker"),
    ),
    # On 127.0.0.1, another site: a cross-site iframe, with a cross-site
    # iframe and a worker of its own.
    "/frame": (
        "text/html",
        """<iframe src="http://localhost:{port}/nested-frame"></iframe><script>"""
        + REPORT.format(name="frame")
        + "new Worker('/frame-worker.js');</script>",
    ),
    "/frame-worker.js": (
        "text/javascript",
        REPORT.format(name="frame-worker"),
    ),
    "/nested-frame": (
        "text/html",
        "<script>" + REPORT.format(name="nested-frame") + "</script>",
    ),
}
REPORTERS = {
    "page",
    "worker",
    "service-worker",
    "frame",
    "frame-worker",
    "nested-frame",
    "popup",
    "popup-worker",
    "nested-popup",
    "shared-worker",
}


class Site:
    """Serves `PAGES`, and collects their reports."""

    def __init__(self) -> None:
        self.reports: dict[str, str] = {}
        site = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                url = urllib.parse.urlsplit(self.path)
                if url.path.startswith("/r/"):
                    query = urllib.parse.parse_qs(url.query)
                    site.reports[url.path[3:]] = query["injected"][0]
                    self.send_response(204)
                    self.end_headers()
                    return
                if url.path not in PAGES:
                    self.send_response(404)
                    self.end_headers()
                    return
                content_type, body = PAGES[url.path]
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.end_headers()
                self.wfile.write(body.replace("{port}", str(port)).encode())

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 (the base class's name)
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self.server.server_port
        self.url = f"http://localhost:{port}/"
