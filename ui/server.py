#!/usr/bin/env python3
"""Serve the static UI and proxy same-origin /api/* requests to agents-tiktok.

The project API intentionally has no CORS middleware. This UI-local bridge keeps
browser requests same-origin during local development without changing backend
code. Production deployments can instead route /api/* through their own proxy.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

UI_ROOT = Path(__file__).resolve().parent
DIRECT_OPENER = build_opener(ProxyHandler({}))


def make_handler(api_base: str = "http://127.0.0.1:8080") -> type[BaseHTTPRequestHandler]:
    api_base = api_base.rstrip("/")

    class Handler(BaseHTTPRequestHandler):
        server_version = "agents-tiktok-ui/0.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            if os.environ.get("AGENTS_TIKTOK_UI_QUIET") != "1":
                super().log_message(format, *args)

        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _proxy(self) -> None:
            parsed = urlsplit(self.path)
            upstream_path = parsed.path.removeprefix("/api") or "/"
            url = f"{api_base}{upstream_path}"
            if parsed.query:
                url = f"{url}?{parsed.query}"
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length else None
            headers = {"Accept": self.headers.get("Accept", "application/json")}
            if self.headers.get("Content-Type"):
                headers["Content-Type"] = self.headers["Content-Type"]
            request = Request(url, data=body, headers=headers, method=self.command)
            try:
                with DIRECT_OPENER.open(request, timeout=15) as response:
                    payload = response.read()
                    content_type = response.headers.get("Content-Type", "application/json; charset=utf-8")
                    self._send(response.status, content_type, payload)
            except HTTPError as error:
                payload = error.read()
                content_type = error.headers.get("Content-Type", "application/json; charset=utf-8")
                self._send(error.code, content_type, payload)
            except (URLError, TimeoutError, OSError) as error:
                payload = json.dumps({"error": f"API proxy could not reach {api_base}: {error}"}).encode()
                self._send(502, "application/json; charset=utf-8", payload)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            if parsed.path == "/api" or parsed.path.startswith("/api/"):
                return self._proxy()
            requested = parsed.path.lstrip("/") or "index.html"
            target = (UI_ROOT / requested).resolve()
            if not target.is_relative_to(UI_ROOT) or not target.is_file():
                return self._send(404, "text/plain; charset=utf-8", b"Not found")
            content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            if content_type.startswith("text/") or content_type in (
                "application/javascript", "application/json"
            ):
                content_type += "; charset=utf-8"
            return self._send(200, content_type, target.read_bytes())

        def do_POST(self) -> None:  # noqa: N802
            if urlsplit(self.path).path.startswith("/api/"):
                return self._proxy()
            self._send(405, "application/json; charset=utf-8", b'{"error":"method not allowed"}')

        def do_PUT(self) -> None:  # noqa: N802
            self._send(405, "application/json; charset=utf-8", b'{"error":"method not allowed"}')

        def do_DELETE(self) -> None:  # noqa: N802
            if urlsplit(self.path).path.startswith("/api/"):
                return self._proxy()
            self._send(405, "application/json; charset=utf-8", b'{"error":"method not allowed"}')

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--api",
        default=os.environ.get("AGENTS_TIKTOK_API", "http://127.0.0.1:8080"),
        help="backend API base URL (default: AGENTS_TIKTOK_API or http://127.0.0.1:8080)",
    )
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(args.api))
    print(f"UI:  http://{args.host}:{args.port}/  (static files from {UI_ROOT})")
    print(f"API: {args.api} via same-origin /api proxy")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
