"""Background job lifecycle tests; all source behavior is fixture/fake based."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from urllib.request import Request, urlopen

import pytest

from agents_tiktok.api import serve
from agents_tiktok.async_runner import JobQueueFull, JobRunner
from agents_tiktok.browser import TikTokSearchBlocked
from agents_tiktok.db import connect, init_db
from agents_tiktok.discovery import build_discovery_router
from agents_tiktok.jobs import run_job
from agents_tiktok.mcp_server import MCPServer
from agents_tiktok.models import CollectionBatch, VideoRecord, VideoWithComments
from agents_tiktok.provenance import FIXTURE, LIVE
from agents_tiktok.repository import Repository
from agents_tiktok.sources import FixtureTransport, TikTokAdapter


class PausingAdapter:
    name = "tiktok"
    provenance_kind = FIXTURE
    provenance_strategy = "test_fixture_transport"

    def __init__(self, fixture: Path, started: threading.Event, release: threading.Event):
        self.delegate = TikTokAdapter(FixtureTransport(fixture))
        self.started = started
        self.release = release
        self.queries: list[str] = []

    def search(self, query: str, profile: str):
        self.queries.append(query)
        self.started.set()
        self.release.wait(timeout=5)
        return self.delegate.search(query, profile)


class ErrorAdapter:
    name = "tiktok"
    provenance_kind = FIXTURE
    provenance_strategy = "test_fixture_transport"

    def search(self, query: str, profile: str):
        raise RuntimeError("fixture transport exploded")


def _mcp_call(server: MCPServer, request_id: int, name: str, arguments: dict) -> dict:
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert response is not None
    return response["result"]


def _wait_terminal(runner: JobRunner, job_id: int, timeout: float = 3.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = runner.status(job_id)
        if status["terminal"]:
            return status
        time.sleep(0.01)
    raise AssertionError(f"job {job_id} did not finish: {runner.status(job_id)}")


def test_model_analysis_job_timeout_uses_env_setting(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMENT_ANALYSIS_PROVIDER", "jev")
    monkeypatch.delenv("COMMENT_ANALYSIS_JOB_TIMEOUT_SECONDS", raising=False)
    default_runner = JobRunner(str(tmp_path / "model-timeout-default.sqlite3"), ErrorAdapter)
    try:
        assert default_runner.job_timeout == 1800
    finally:
        default_runner.shutdown(drain=False)

    monkeypatch.setenv("COMMENT_ANALYSIS_JOB_TIMEOUT_SECONDS", "240")
    runner = JobRunner(str(tmp_path / "model-timeout-override.sqlite3"), ErrorAdapter)
    try:
        assert runner.job_timeout == 240
    finally:
        runner.shutdown(drain=False)



def test_mcp_start_is_nonblocking_and_job_id_retrieves_completion(tmp_path, fixture_path):
    db_path = tmp_path / "async-mcp.sqlite3"
    conn = connect(db_path)
    init_db(conn)
    started, release = threading.Event(), threading.Event()
    adapter = PausingAdapter(fixture_path, started, release)
    runner = JobRunner(str(db_path), lambda: adapter, max_concurrency=1, job_timeout=3)
    server = MCPServer(conn, lambda: adapter, runner)
    try:
        start = time.monotonic()
        result = _mcp_call(server, 1, "start_search", {"query": "async fixture", "profile": "wide"})
        elapsed = time.monotonic() - start
        job_id = result["structuredContent"]["job_id"]
        assert elapsed < 0.25, f"start_search blocked for {elapsed:.3f}s"
        assert result["structuredContent"]["execution"] == "background"
        assert "not from live TikTok" in result["structuredContent"]["note"]
        assert started.wait(timeout=1), "worker did not start adapter"
        assert runner.status(job_id)["status"] in {"queued", "running"}

        release.set()
        final = _wait_terminal(runner, job_id)
        assert final["status"] == "succeeded"
        assert runner.wait_idle(timeout=1)
        assert runner.status(job_id)["worker_id"] is None
        status_reply = _mcp_call(server, 2, "get_job_status", {"job_id": job_id})
        status = status_reply["structuredContent"]
        assert status["run"]["id"] == job_id
        assert status["run"]["status"] == "succeeded"
        assert status["job"]["status"] == "succeeded"
        results = _mcp_call(server, 3, "get_job_results", {"job_id": job_id})["structuredContent"]
        assert results["run_id"] == job_id
        assert len(results["videos"]) == 3
    finally:
        release.set()
        runner.shutdown()
        conn.close()


def test_running_cancellation_finishes_and_preserves_existing_corpus(tmp_path, fixture_path):
    db_path = tmp_path / "cancel.sqlite3"
    conn = connect(db_path)
    init_db(conn)
    fixture_adapter = TikTokAdapter(FixtureTransport(fixture_path))
    existing = run_job(conn, fixture_adapter, query="existing", profile="wide")
    assert existing.status == "succeeded"
    before = Repository(conn).counts()

    started, release = threading.Event(), threading.Event()
    adapter = PausingAdapter(fixture_path, started, release)
    runner = JobRunner(str(db_path), lambda: adapter, max_concurrency=1)
    server = MCPServer(conn, lambda: adapter, runner)
    try:
        start = _mcp_call(server, 1, "start_search", {"query": "cancel me", "profile": "wide"})
        job_id = start["structuredContent"]["job_id"]
        assert started.wait(timeout=1)
        cancellation = _mcp_call(server, 2, "cancel_job", {"job_id": job_id})["structuredContent"]
        assert cancellation == {"job_id": job_id, "status": "cancelling", "cancel_requested": True}
        release.set()
        final = _wait_terminal(runner, job_id)
        assert final["status"] == "cancelled"
        after = Repository(conn).counts()
        assert after["video"] == before["video"]
        assert after["comment"] == before["comment"]
        assert conn.execute(
            "SELECT COUNT(*) FROM evidence WHERE run_id = ?", (job_id,)
        ).fetchone()[0] == 0
    finally:
        release.set()
        server.close()
        conn.close()


def test_cancel_wins_race_with_worker_finalization(tmp_path, fixture_path, monkeypatch):
    db_path = tmp_path / "cancel-race.sqlite3"
    conn = connect(db_path)
    init_db(conn)
    adapter = TikTokAdapter(FixtureTransport(fixture_path))
    finishing, release_finish = threading.Event(), threading.Event()
    original_finish = Repository.finish_run

    def pause_finish(repository, run_id, status, **kwargs):
        if status in {"succeeded", "partial"}:
            finishing.set()
            assert release_finish.wait(timeout=2)
        return original_finish(repository, run_id, status, **kwargs)

    monkeypatch.setattr(Repository, "finish_run", pause_finish)
    runner = JobRunner(str(db_path), lambda: adapter, max_concurrency=1, job_timeout=3)
    try:
        job = runner.enqueue(query="cancel at finalization", profile="wide")
        assert finishing.wait(timeout=1), "worker did not reach run finalization"
        requested = runner.cancel(job.job_id)
        assert requested["status"] == "cancelling"
        release_finish.set()
        final = _wait_terminal(runner, job.job_id)
        assert final["status"] == "cancelled"
        assert runner.wait_idle(timeout=1)
        assert runner.status(job.job_id)["worker_id"] is None
    finally:
        release_finish.set()
        runner.shutdown()
        conn.close()


def test_queue_and_submitter_limits_and_queued_cancel(tmp_path, fixture_path):
    started, release = threading.Event(), threading.Event()
    adapter = PausingAdapter(fixture_path, started, release)
    runner = JobRunner(
        str(tmp_path / "limits.sqlite3"),
        lambda: adapter,
        max_concurrency=1,
        max_queue=1,
        max_jobs_per_submitter=1,
    )
    try:
        first = runner.enqueue(query="active", submitter="user-1")
        assert started.wait(timeout=1)
        second = runner.enqueue(query="queued", submitter="user-2")
        assert runner.status(second.job_id)["status"] == "queued"
        with pytest.raises(JobQueueFull, match="queue is full"):
            runner.enqueue(query="over queue", submitter="other")
        with pytest.raises(JobQueueFull, match="submitter"):
            runner.enqueue(query="over submitter", submitter="user-1")

        cancelled = runner.cancel(second.job_id)
        assert cancelled["status"] == "cancelled"
        assert cancelled["cancel_requested"] is True
        release.set()
        assert _wait_terminal(runner, first.job_id)["status"] == "succeeded"
        assert runner.wait_idle(timeout=2)
        assert adapter.queries == ["active"]
        assert runner.status(second.job_id)["status"] == "cancelled"
    finally:
        release.set()
        runner.shutdown()


def test_worker_exception_is_persisted_as_failed(tmp_path):
    runner = JobRunner(str(tmp_path / "failed.sqlite3"), ErrorAdapter, max_concurrency=1)
    try:
        job = runner.enqueue(query="fails")
        final = _wait_terminal(runner, job.job_id)
        assert final["status"] == "failed"
        assert "fixture transport exploded" in final["error"]
        assert runner.status(job.job_id)["terminal"] is True
    finally:
        runner.shutdown()


def test_timeout_is_terminal_and_late_worker_cannot_overwrite(tmp_path, fixture_path):
    started, release = threading.Event(), threading.Event()
    adapter = PausingAdapter(fixture_path, started, release)
    runner = JobRunner(
        str(tmp_path / "timeout.sqlite3"),
        lambda: adapter,
        max_concurrency=1,
        job_timeout=0.05,
    )
    try:
        job = runner.enqueue(query="times out")
        assert started.wait(timeout=1)
        final = _wait_terminal(runner, job.job_id, timeout=1)
        assert final["status"] == "failed"
        assert "timed out after 0.05s" in final["error"]
        # The adapter thread is still held; the worker slot is not reused.
        assert not runner.wait_idle(timeout=0.05)
        release.set()
        assert runner.wait_idle(timeout=2)
        assert runner.status(job.job_id)["status"] == "failed"
    finally:
        release.set()
        runner.shutdown()


def test_http_job_endpoint_returns_early_and_cancels_running_job(tmp_path, fixture_path):
    db_path = tmp_path / "http-async.sqlite3"
    conn = connect(db_path)
    init_db(conn)
    started, release = threading.Event(), threading.Event()
    adapter = PausingAdapter(fixture_path, started, release)
    runner = JobRunner(str(db_path), lambda: adapter, max_concurrency=1, job_timeout=3)
    httpd = serve(conn, lambda: adapter, host="127.0.0.1", port=0, runner=runner)
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    try:
        request = Request(
            base + "/jobs",
            data=json.dumps({"query": "http async", "profile": "quick"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        start = time.monotonic()
        with urlopen(request, timeout=1) as response:
            accepted = json.loads(response.read())
            assert response.status == 202
        assert time.monotonic() - start < 0.25
        job_id = accepted["job_id"]
        assert accepted["status"] == "queued"
        assert started.wait(timeout=1)

        with urlopen(f"{base}/jobs/{job_id}", timeout=1) as response:
            report = json.loads(response.read())
            assert report["job"]["status"] == "running"
        cancel = Request(base + f"/jobs/{job_id}", method="DELETE")
        with urlopen(cancel, timeout=1) as response:
            requested = json.loads(response.read())
            assert requested["status"] == "cancelling"
            assert requested["cancel_requested"] is True
        release.set()
        assert _wait_terminal(runner, job_id)["status"] == "cancelled"
        with urlopen(f"{base}/jobs/{job_id}", timeout=1) as response:
            report = json.loads(response.read())
            assert report["job"]["status"] == "cancelled"
    finally:
        release.set()
        httpd.shutdown()
        httpd.server_close()
        runner.shutdown()
        server_thread.join(timeout=2)
        conn.close()


def test_http_async_live_fallback_keeps_partial_provenance(tmp_path):
    class BlockedBrowser:
        name = "tiktok"
        provenance_kind = LIVE
        provenance_strategy = "browser"

        def search(self, query, profile):
            raise TikTokSearchBlocked("TikTok search HTTP 403", status=403, pages_observed=lambda: 0)

    class IndexFixture:
        name = "tiktok_index"
        provenance_kind = LIVE
        provenance_strategy = "index"

        def search(self, query, profile):
            video = VideoWithComments(
                video=VideoRecord(
                    source="tiktok",
                    source_id="fixture-index-1",
                    url="https://www.tiktok.com/@fixture/video/123",
                    description="fixture-backed index response",
                )
            )
            return [
                CollectionBatch(
                    videos=(video,),
                    pages_fetched=1,
                    meta={"discovery": {"status": "ok", "backends": [{"backend": "fixture"}]}},
                )
            ]

    db_path = tmp_path / "async-live-fallback.sqlite3"
    conn = connect(db_path)
    init_db(conn)
    adapter = build_discovery_router(
        browser_adapter=BlockedBrowser(),
        index_adapter=IndexFixture(),
        max_retries_per_adapter=1,
        retry_delay_seconds=0,
    )
    runner = JobRunner(str(db_path), lambda: adapter, max_concurrency=1, job_timeout=3)
    httpd = serve(
        conn,
        lambda: adapter,
        host="127.0.0.1",
        port=0,
        runner=runner,
        source="live",
    )
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    try:
        request = Request(
            base + "/jobs",
            data=json.dumps({"query": "async fallback", "profile": "quick"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=1) as response:
            accepted = json.loads(response.read())
        assert accepted["source"] == "live"
        assert "live browser/index fallback" in accepted["note"]
        assert "fixture-backed" not in accepted["note"]

        final = _wait_terminal(runner, accepted["job_id"])
        assert final["status"] == "partial"
        with urlopen(f"{base}/jobs/{accepted['job_id']}", timeout=1) as response:
            report = json.loads(response.read())
        assert report["run"]["source"] == "live"
        assert report["run"]["status"] == "partial"
        expansion = report["run"]["meta"]["query_expansion"]
        trace = expansion["terms"][0]["source_meta"][0]["discovery_router"]
        assert trace["fallback_used"] is True
        assert trace["selected_adapter"] == "tiktok_index"
        assert expansion["terms_completed"] == 14
        assert "fallback used" in report["run"]["error"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        runner.shutdown()
        server_thread.join(timeout=2)
        conn.close()


def test_migrates_v1_runs_without_losing_existing_evidence(tmp_path):
    db_path = tmp_path / "legacy.sqlite3"
    conn = connect(db_path)
    conn.executescript(
        "CREATE TABLE collection_run ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, query TEXT NOT NULL, "
        "profile TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN "
        "('running','succeeded','failed','partial')), started_at TEXT NOT NULL, finished_at TEXT, "
        "pages_fetched INTEGER NOT NULL DEFAULT 0, error TEXT, meta_json TEXT NOT NULL DEFAULT '{}');"
        "CREATE TABLE evidence (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "run_id INTEGER REFERENCES collection_run(id) ON DELETE SET NULL, object_type TEXT NOT NULL, "
        "object_id INTEGER NOT NULL, source TEXT NOT NULL, source_url TEXT NOT NULL, quote TEXT, "
        "locator TEXT, captured_at TEXT NOT NULL, UNIQUE(object_type, object_id, run_id));"
        "CREATE TABLE finding (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "run_id INTEGER REFERENCES collection_run(id) ON DELETE SET NULL, topic TEXT NOT NULL, "
        "statement TEXT NOT NULL, claim_type TEXT NOT NULL, confidence REAL, created_at TEXT NOT NULL, "
        "meta_json TEXT NOT NULL DEFAULT '{}');"
        "CREATE TABLE finding_evidence ("
        "finding_id INTEGER NOT NULL REFERENCES finding(id) ON DELETE CASCADE, "
        "evidence_id INTEGER NOT NULL REFERENCES evidence(id) ON DELETE CASCADE, "
        "PRIMARY KEY(finding_id,evidence_id));"
        "INSERT INTO collection_run(source,query,profile,status,started_at) "
        "VALUES('tiktok','legacy','quick','succeeded','2020-01-01T00:00:00Z');"
        "INSERT INTO evidence(run_id,object_type,object_id,source,source_url,captured_at) "
        "VALUES(1,'video',99,'tiktok','https://example.test/99','2020-01-01T00:00:00Z');"
        "INSERT INTO finding(run_id,topic,statement,claim_type,created_at) "
        "VALUES(1,'topic','legacy finding','unknown','2020-01-01T00:00:00Z');"
        "INSERT INTO finding_evidence(finding_id,evidence_id) VALUES(1,1);"
    )
    init_db(conn)
    try:
        run = Repository(conn).get_run(1)
        assert run is not None and run["query"] == "legacy" and run["status"] == "succeeded"
        assert conn.execute("SELECT run_id FROM evidence WHERE id = 1").fetchone()[0] == 1
        assert conn.execute("SELECT run_id FROM finding WHERE id = 1").fetchone()[0] == 1
        assert tuple(
            conn.execute(
                "SELECT finding_id, evidence_id FROM finding_evidence WHERE finding_id = 1"
            ).fetchone()
        ) == (1, 1)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert {row[1] for row in conn.execute("PRAGMA table_info(collection_run)")} >= {
            "worker_id", "queued_at", "heartbeat_at"
        }
        conn.execute(
            "INSERT INTO collection_run(source,query,profile,status,started_at) "
            "VALUES('fixture','new','quick','queued','2026-01-01T00:00:00Z')"
        )
    finally:
        conn.close()
