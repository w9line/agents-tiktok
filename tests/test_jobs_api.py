"""Job and API tests. All sources are local fixtures; no network is touched."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from agents_tiktok.api import serve
from agents_tiktok.db import connect, init_db
from agents_tiktok.jobs import job_report, run_job
from agents_tiktok.models import CollectionBatch
from agents_tiktok.repository import Repository
from agents_tiktok.sources import SEARCH_PROFILES, FixtureTransport, TikTokAdapter


@pytest.fixture()
def conn(tmp_path):
    c = connect(tmp_path / "jobs.sqlite3")
    init_db(c)
    yield c
    c.close()


def _adapter(fixture_path):
    return TikTokAdapter(FixtureTransport(fixture_path))


def test_profiles_are_bounded():
    for _name, cfg in SEARCH_PROFILES.items():
        assert cfg["max_pages"] > 0 and cfg["page_size"] > 0
        assert cfg["max_comments_per_video"] > 0


def test_run_job_ingests_fixture(conn, fixture_path):
    outcome = run_job(conn, _adapter(fixture_path), query="delivery app", profile="wide")
    assert outcome.status == "succeeded"
    assert outcome.stats.videos_inserted == 3
    assert outcome.stats.comments_inserted == 3
    assert outcome.stats.evidence_created == 6
    assert outcome.pages_fetched == 2

    report = job_report(conn, outcome.run_id)
    assert report["run"]["status"] == "succeeded"
    assert report["evidence_for_run"] == 6
    assert "not a claim of complete" in report["coverage_note"]


def test_rerun_same_job_is_idempotent(conn, fixture_path):
    first = run_job(conn, _adapter(fixture_path), query="q", profile="quick")
    second = run_job(conn, _adapter(fixture_path), query="q", profile="quick")
    assert second.stats.videos_inserted == 0
    assert second.stats.comments_inserted == 0
    # Evidence is per-run, so the second run records its own citations.
    assert second.stats.evidence_created == 5
    counts = Repository(conn).counts()
    assert counts["video"] == 2
    assert counts["evidence"] == 10
    assert first.run_id != second.run_id


def test_unknown_profile_rejected(conn, fixture_path):
    with pytest.raises(ValueError):
        run_job(conn, _adapter(fixture_path), query="q", profile="turbo")


def test_transport_failure_marks_run_failed(conn):
    def boom(query, cursor, limit):
        raise ConnectionError("network unreachable")

    adapter = TikTokAdapter(boom)
    outcome = run_job(conn, adapter, query="q")
    assert outcome.status == "failed"
    assert "network unreachable" in (outcome.error or "")
    assert Repository(conn).get_run(outcome.run_id)["status"] == "failed"


def test_index_backend_failures_are_reported_on_job_not_as_success(conn):
    class IndexAdapter:
        name = "tiktok_index"

        def search(self, query, profile):
            return [
                CollectionBatch(
                    errors=("duckduckgo: search_engine_challenge (HTTP 202)",),
                    meta={"discovery": {"status": "unavailable", "backends": [{"backend": "duckduckgo"}]}},
                )
            ]

    outcome = run_job(conn, IndexAdapter(), query="coffee")

    assert outcome.status == "failed"
    assert outcome.error == "duckduckgo: search_engine_challenge (HTTP 202)"
    stored_run = Repository(conn).get_run(outcome.run_id)
    assert stored_run["error"] == outcome.error
    assert stored_run["meta"]["discovery_reports"][0]["status"] == "unavailable"


def test_index_backend_partial_failure_marks_job_partial(conn):
    class IndexAdapter:
        name = "tiktok_index"

        def search(self, query, profile):
            return [CollectionBatch(pages_fetched=1, errors=("duckduckgo: timeout",))]

    outcome = run_job(conn, IndexAdapter(), query="coffee")

    assert outcome.status == "partial"
    assert outcome.pages_fetched == 1
    assert outcome.error == "duckduckgo: timeout"


def test_partial_batch_failure_keeps_committed_pages(conn, fixture_path, monkeypatch):
    adapter = _adapter(fixture_path)

    original = Repository.ingest_batch
    calls = {"n": 0}

    def flaky(self, run_id, batch):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("second page exploded")
        return original(self, run_id, batch)

    monkeypatch.setattr(Repository, "ingest_batch", flaky)
    outcome = run_job(conn, adapter, query="q", profile="wide")
    assert outcome.status == "partial"
    assert outcome.stats.videos_inserted == 2  # first page persisted
    assert Repository(conn).counts()["video"] == 2


# ---------------------------------------------------------------- HTTP API
@pytest.fixture()
def api_server(conn, fixture_path):
    httpd = serve(conn, lambda: _adapter(fixture_path), host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield base
    httpd.shutdown()
    httpd.server_close()
    httpd.job_runner.shutdown()  # type: ignore[attr-defined]
    thread.join(timeout=5)


def _get(base, path):
    try:
        with urllib.request.urlopen(base + path, timeout=5) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def _wait_job(base, job_id, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status, report = _get(base, f"/jobs/{job_id}")
        if status == 200 and report["job"]["terminal"]:
            return report
        time.sleep(0.01)
    raise AssertionError(f"job {job_id} did not finish")


def _post(base, path, payload):
    req = urllib.request.Request(
        base + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def test_api_health_and_job_flow(api_server):
    status, body = _get(api_server, "/health")
    assert status == 200 and body["status"] == "ok"

    status, job = _post(api_server, "/jobs", {"query": "delivery", "profile": "wide"})
    assert status == 202, job
    assert job["status"] == "queued"
    assert job["execution"] == "background"
    run_id = job["job_id"]
    report = _wait_job(api_server, run_id)
    assert report["job"]["status"] == "succeeded"

    status, report = _get(api_server, f"/jobs/{run_id}")
    assert status == 200
    assert report["run"]["query"] == "delivery"

    status, results = _get(api_server, f"/jobs/{run_id}/results")
    assert status == 200
    assert len(results["videos"]) == 3
    first = results["videos"][0]
    assert first["evidence_ids"], "results must carry evidence references"
    assert first["comments"][0]["text"]


def test_api_rejects_bad_input(api_server):
    status, body = _post(api_server, "/jobs", {"profile": "quick"})
    assert status == 400 and "query" in body["error"]

    status, body = _post(api_server, "/jobs", {"query": "x", "profile": "turbo"})
    assert status == 400 and "profile" in body["error"]

    status, body = _get(api_server, "/jobs/999")
    assert status == 404

    status, body = _get(api_server, "/evidence/video/999")
    assert status == 200 and body["evidence"] == []

    status, body = _get(api_server, "/evidence/author/1")
    assert status == 400


def test_api_evidence_drilldown(api_server):
    status, job = _post(api_server, "/jobs", {"query": "q", "profile": "quick"})
    assert status == 202
    _wait_job(api_server, job["job_id"])
    status, results = _get(api_server, f"/jobs/{job['job_id']}/results")
    video = results["videos"][0]
    status, body = _get(api_server, f"/evidence/video/{video['id']}")
    assert status == 200
    assert body["evidence"][0]["source_url"].startswith("https://www.tiktok.com/")
