from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen

from agents_tiktok.api import serve
from agents_tiktok.db import connect, init_db
from agents_tiktok.jobs import run_job
from agents_tiktok.sources import FixtureTransport, TikTokAdapter
from ui.server import make_handler


class FakeAPIHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _json(self, data: object, status: int = 200) -> None:
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/health"):
            return self._json({"status": "ok", "path": self.path})
        return self._json({"error": "not found"}, 404)

    def do_DELETE(self) -> None:  # noqa: N802
        return self._json({"deleted": self.path}, 200)

    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        return self._json({"received": body}, 202)


def start(server: HTTPServer) -> threading.Thread:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


def test_proxy_exercises_real_api_routes_with_fixture_records(tmp_path):
    fixture_path = Path(__file__).parent / "fixtures" / "tiktok_search.json"
    conn = connect(tmp_path / "ui-api.sqlite3")
    init_db(conn)
    adapter = TikTokAdapter(FixtureTransport(fixture_path))
    outcome = run_job(conn, adapter, query="delivery app", profile="wide")
    assert outcome.status == "succeeded"
    assert outcome.stats.videos_inserted == 3

    api = serve(conn, lambda: adapter, host="127.0.0.1", port=0)
    api_thread = start(api)
    proxy = ThreadingHTTPServer(
        ("127.0.0.1", 0), make_handler(f"http://127.0.0.1:{api.server_port}")
    )
    proxy_thread = start(proxy)
    base = f"http://127.0.0.1:{proxy.server_port}"
    try:
        with urlopen(f"{base}/api/health") as response:
            health = json.loads(response.read())
            assert health["status"] == "ok"
        with urlopen(f"{base}/api/jobs?limit=100") as response:
            runs = json.loads(response.read())["jobs"]
            assert len(runs) == 1 and runs[0]["query"] == "delivery app"
        with urlopen(f"{base}/api/jobs/1") as response:
            report = json.loads(response.read())
            assert report["run"]["status"] == "succeeded"
            assert report["evidence_for_run"] == 6
        with urlopen(f"{base}/api/jobs/1/results") as response:
            results = json.loads(response.read())
            assert len(results["videos"]) == 3
            assert len(results["videos"][0]["comments"]) == 2
            comment_id = results["videos"][0]["comments"][0]["id"]
        with urlopen(f"{base}/api/evidence/comment/{comment_id}") as response:
            evidence = json.loads(response.read())["evidence"]
            assert len(evidence) == 1 and evidence[0]["run_id"] == 1
        with urlopen(f"{base}/api/findings") as response:
            assert json.loads(response.read())["findings"] == []

        request = Request(
            f"{base}/api/jobs",
            data=json.dumps({"query": "second fixture job", "profile": "quick"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request) as response:
            posted = json.loads(response.read())
            assert response.status == 202
            assert posted["job_id"] == 2 and posted["status"] == "queued"
            assert posted["execution"] == "background"
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with urlopen(f"{base}/api/jobs/2") as response:
                report = json.loads(response.read())
            if report["job"]["terminal"]:
                break
            time.sleep(0.01)
        assert report["job"]["status"] == "succeeded"
    finally:
        proxy.shutdown()
        proxy.server_close()
        proxy_thread.join(timeout=2)
        api.shutdown()
        api.server_close()
        api.job_runner.shutdown()  # type: ignore[attr-defined]
        api_thread.join(timeout=2)
        conn.close()


def test_ui_static_files_are_served():
    proxy = ThreadingHTTPServer(("127.0.0.1", 0), make_handler("http://127.0.0.1:1"))
    thread = start(proxy)
    try:
        with urlopen(f"http://127.0.0.1:{proxy.server_port}/") as response:
            html = response.read().decode()
            assert response.status == 200
            assert 'id="graph-svg"' in html
        with urlopen(f"http://127.0.0.1:{proxy.server_port}/app.js") as response:
            js = response.read().decode()
            assert response.status == 200
            assert "Evidence graph" not in js
            assert "function buildGraph" in js
            assert "Cancel job" in js
    finally:
        proxy.shutdown()
        proxy.server_close()
        thread.join(timeout=2)


def test_same_origin_proxy_forwards_get_query_post_and_delete():
    api = ThreadingHTTPServer(("127.0.0.1", 0), FakeAPIHandler)
    api_thread = start(api)
    proxy = ThreadingHTTPServer(
        ("127.0.0.1", 0), make_handler(f"http://127.0.0.1:{api.server_port}")
    )
    proxy_thread = start(proxy)
    base = f"http://127.0.0.1:{proxy.server_port}"
    try:
        with urlopen(f"{base}/api/health?probe=1") as response:
            payload = json.loads(response.read())
            assert response.status == 200
            assert payload == {"status": "ok", "path": "/health?probe=1"}
        request = Request(
            f"{base}/api/jobs",
            data=json.dumps({"query": "actual API contract", "profile": "quick"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request) as response:
            payload = json.loads(response.read())
            assert response.status == 202
            assert payload["received"] == {"query": "actual API contract", "profile": "quick"}
        request = Request(f"{base}/api/jobs/23", method="DELETE")
        with urlopen(request) as response:
            payload = json.loads(response.read())
            assert response.status == 200
            assert payload["deleted"] == "/jobs/23"
    finally:
        proxy.shutdown()
        proxy.server_close()
        proxy_thread.join(timeout=2)
        api.shutdown()
        api.server_close()
        api_thread.join(timeout=2)
