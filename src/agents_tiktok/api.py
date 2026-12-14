"""HTTP API for jobs, results and evidence drill-down.

Uses only the standard library (``http.server``) so the service has no runtime
dependencies. Adapters are injected, which keeps every test offline.

Endpoints
---------
GET  /health
POST /jobs                      {"query": str, "profile": "quick|wide|very_deep"}
GET  /jobs?limit=N
GET  /jobs/<id>                 status + coverage note
GET  /jobs/<id>/results         videos and comments stored by this run
GET  /evidence/<type>/<id>      evidence rows for a video or comment
GET  /findings?topic=...        findings with their cited evidence
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from .async_runner import JobQueueFull, JobRunner, UnknownJob
from .jobs import job_report
from .repository import Repository
from .sources import SEARCH_PROFILES, SourceAdapter

AdapterFactory = Callable[[], SourceAdapter]


def _sqlite_path(conn: sqlite3.Connection) -> str:
    row = conn.execute("PRAGMA database_list").fetchone()
    path = str(row[2]) if row is not None else ""
    if not path or path == ":memory:":
        raise ValueError("background jobs require a file-backed SQLite database")
    return path


def make_handler(
    conn: sqlite3.Connection,
    adapter_factory: AdapterFactory,
    runner: JobRunner | None = None,
    source: str | None = None,
) -> type[BaseHTTPRequestHandler]:
    repo = Repository(conn)
    db_lock = threading.RLock()
    runner = runner or JobRunner(_sqlite_path(conn), adapter_factory)
    assert runner is not None
    configured_source = source or runner.provenance.kind

    class Handler(BaseHTTPRequestHandler):
        server_version = "agents-tiktok/0.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            if self.server.verbose:  # type: ignore[attr-defined]
                super().log_message(format, *args)

        # ---------------------------------------------------------- helpers
        def _send(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _error(self, code: int, message: str) -> None:
            self._send(code, {"error": message})

        def _body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid JSON body: {exc}") from exc
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        # ------------------------------------------------------------ verbs
        def do_GET(self) -> None:  # noqa: N802
            with db_lock:
                self._do_get_locked()

        def _do_get_locked(self) -> None:
            parsed = urlparse(self.path)
            parts = [p for p in parsed.path.split("/") if p]
            qs = parse_qs(parsed.query)
            try:
                if parts == ["health"]:
                    return self._send(200, {"status": "ok", "counts": repo.counts()})

                if parts == ["jobs"]:
                    limit = int(qs.get("limit", ["50"])[0])
                    return self._send(200, {"jobs": repo.list_runs(limit)})

                if len(parts) == 2 and parts[0] == "jobs":
                    report = job_report(conn, int(parts[1]))
                    if report is None:
                        return self._error(404, "job not found")
                    return self._send(200, {**report, "job": runner.status(int(parts[1]))})

                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "results":
                    run_id = int(parts[1])
                    if repo.get_run(run_id) is None:
                        return self._error(404, "job not found")
                    return self._send(200, _run_results(conn, run_id))

                if len(parts) == 3 and parts[0] == "evidence":
                    obj_type, obj_id = parts[1], int(parts[2])
                    if obj_type not in ("video", "comment"):
                        return self._error(400, "evidence type must be video or comment")
                    return self._send(200, {"evidence": repo.evidence_for(obj_type, obj_id)})

                if parts == ["findings"]:
                    topic = qs.get("topic", [None])[0]
                    return self._send(200, {"findings": repo.list_findings(topic)})

                return self._error(404, "not found")
            except ValueError as exc:
                return self._error(400, str(exc))

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path.startswith("/jobs/") and parsed.path.endswith("/cancel"):
                parts = [part for part in parsed.path.split("/") if part]
                if len(parts) != 3:
                    return self._error(404, "not found")
                try:
                    return self._send(200, runner.cancel(int(parts[1])))
                except (UnknownJob, ValueError) as exc:
                    return self._error(404 if isinstance(exc, UnknownJob) else 400, str(exc))
            if parsed.path.rstrip("/") != "/jobs":
                return self._error(404, "not found")
            try:
                body = self._body()
            except ValueError as exc:
                return self._error(400, str(exc))
            query = body.get("query")
            profile = body.get("profile", "quick")
            submitter = body.get("submitter")
            if not isinstance(query, str) or not query.strip():
                return self._error(400, "query is required")
            if not isinstance(profile, str) or profile not in SEARCH_PROFILES:
                return self._error(400, f"profile must be one of {sorted(SEARCH_PROFILES)}")
            if submitter is not None and (not isinstance(submitter, str) or len(submitter) > 128):
                return self._error(400, "submitter must be a string of at most 128 characters")
            try:
                job = runner.enqueue(
                    query=query.strip(),
                    profile=profile,
                    submitter=submitter,
                    source=configured_source,
                )
            except JobQueueFull as exc:
                return self._send(429, {"error": str(exc)})
            job_status = runner.status(job.job_id)
            actual_source = job_status["source"]
            return self._send(
                202,
                {
                    **job.as_dict(),
                    "execution": "background",
                    "source": actual_source,
                    "provenance": job_status["provenance"],
                    "note": job_status["note"],
                    "limits": {
                        "max_concurrency": runner.max_concurrency,
                        "max_queue": runner.max_queue,
                        "job_timeout_seconds": runner.job_timeout,
                    },
                },
            )

        def do_DELETE(self) -> None:  # noqa: N802
            parts = [part for part in urlparse(self.path).path.split("/") if part]
            if len(parts) != 2 or parts[0] != "jobs":
                return self._error(404, "not found")
            try:
                return self._send(200, runner.cancel(int(parts[1])))
            except (UnknownJob, ValueError) as exc:
                return self._error(404 if isinstance(exc, UnknownJob) else 400, str(exc))

    Handler.job_runner = runner  # type: ignore[attr-defined]
    return Handler


def _run_results(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    video_ids = [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT object_id FROM evidence WHERE run_id = ? AND object_type = 'video'",
            (run_id,),
        ).fetchall()
    ]
    videos = []
    for vid in video_ids:
        row = conn.execute(
            "SELECT id, source, source_id, url, author, description, published_at FROM video WHERE id = ?",
            (vid,),
        ).fetchone()
        if row is None:
            continue
        item = dict(row)
        item["evidence_ids"] = [
            e["id"] for e in Repository(conn).evidence_for("video", vid) if e["run_id"] == run_id
        ]
        item["comments"] = [
            dict(c)
            for c in conn.execute(
                "SELECT c.id, c.source_id, c.author, c.text, c.parent_source_id, c.like_count "
                "FROM comment c JOIN evidence e ON e.object_type = 'comment' AND e.object_id = c.id "
                "WHERE e.run_id = ? AND c.video_id = ? ORDER BY c.id",
                (run_id, vid),
            ).fetchall()
        ]
        videos.append(item)
    return {"run_id": run_id, "videos": videos}


def serve(
    conn: sqlite3.Connection,
    adapter_factory: AdapterFactory,
    host: str = "127.0.0.1",
    port: int = 8080,
    verbose: bool = False,
    *,
    runner: JobRunner | None = None,
    max_concurrency: int = 2,
    job_timeout: float = 30.0,
    max_queue: int = 32,
    source: str | None = None,
) -> ThreadingHTTPServer:
    job_runner = runner or JobRunner(
        _sqlite_path(conn),
        adapter_factory,
        max_concurrency=max_concurrency,
        job_timeout=job_timeout,
        max_queue=max_queue,
    )
    job_runner.start()
    handler = make_handler(conn, adapter_factory, job_runner, source=source)
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.verbose = verbose  # type: ignore[attr-defined]
    httpd.job_runner = job_runner  # type: ignore[attr-defined]
    return httpd
