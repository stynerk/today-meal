"""Serve the unauthenticated replay demo on the local machine."""

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

WEB = Path(__file__).resolve().with_name("web")
RECORDS = WEB.parent.parent / "docs/reference/replay-traces"
REPLAY_NAMES = (
    "02-shopping-approved",
    "05-silence",
    "06-preference",
)
JSON_TYPE = "application/json; charset=utf-8"
ROUTES = {
    "/": (WEB / "index.html", "text/html; charset=utf-8"),
    "/demo.css": (WEB / "demo.css", "text/css; charset=utf-8"),
    "/demo.js": (WEB / "demo.js", "text/javascript; charset=utf-8"),
    **{
        f"/replays/{name}.json": (RECORDS / f"{name}.json", JSON_TYPE)
        for name in REPLAY_NAMES
    },
    **{
        f"/replays/{name}.json": (WEB / f"{name}.json", JSON_TYPE)
        for name in ("alternate", "correction-once")
    },
}


class DemoHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self._serve(send_body=True)

    def do_HEAD(self) -> None:
        self._serve(send_body=False)

    def _serve(self, *, send_body: bool) -> None:
        resource = ROUTES.get(urlsplit(self.path).path)
        if resource is None:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        path, content_type = resource
        try:
            body = path.read_bytes()
        except OSError:
            self.send_error(HTTPStatus.SERVICE_UNAVAILABLE)
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
        )
        self.end_headers()
        if send_body:
            self.wfile.write(body)


def main() -> None:
    parser = argparse.ArgumentParser(description="가족 식단 알리미 홈페이지 로컬 체험")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), DemoHandler) as server:
        print(f"http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
