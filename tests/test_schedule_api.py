from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from agents_tiktok.api import serve
from agents_tiktok.async_runner import JobRunner
from agents_tiktok.db import connect, init_db
from agents_tiktok.provenance import fixture_adapter


@pytest.fixture()
def schedule_api(tmp_path, fixture_path):
    db_path = tmp_path / "schedule-api.sqlite3"
    conn = connect(db_path)
    init_db(conn)
    adapter = fixture_adapter(str(fixture_path))
    runner = JobRunner(
        str(db_path),
        adapter.factory,
        adapter=adapter,
        scheduler_poll_interval=3600,
    )
    server = serve(conn, adapter.factory, host="127.0.0.1", port=0, runner=runner)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        yield base
    finally:
        server.shutdown()
        server.server_close()
        runner.shutdown()
        thread.join(timeout=5)
        conn.close()


def _get(base: str, path: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(base + path, timeout=5) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read().decode())


def _post(base: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    body = json.dumps(payload or {}).encode()
    request = urllib.request.Request(
        base + path,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read().decode())


def _wait_job(base: str, job_id: int) -> dict:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status, report = _get(base, f"/jobs/{job_id}")
        if status == 200 and report["job"]["terminal"]:
            return report
        time.sleep(0.01)
    raise AssertionError(f"job {job_id} did not finish")


def test_schedule_http_create_list_toggle_manual_run_history_and_report(schedule_api):
    status, listed = _get(schedule_api, "/schedules")
    assert status == 200 and listed["schedules"] == []

    status, created = _post(
        schedule_api,
        "/schedules",
        {
            "query": "  delivery app  ",
            "profile": "wide",
            "interval_seconds": 3600,
            "enabled": False,
        },
    )
    assert status == 201, created
    schedule = created["schedule"]
    schedule_id = schedule["id"]
    assert schedule["query"] == "delivery app"
    assert schedule["enabled"] is False
    assert schedule["source"] == "fixture"
    assert schedule["provenance"]["kind"] == "fixture"
    assert schedule["configured_adapter_match"] is True

    status, listed = _get(schedule_api, "/schedules?limit=50")
    assert status == 200 and listed["schedules"][0]["id"] == schedule_id

    status, enabled = _post(schedule_api, f"/schedules/{schedule_id}/enabled", {"enabled": True})
    assert status == 200 and enabled["schedule"]["enabled"] is True

    status, queued = _post(schedule_api, f"/schedules/{schedule_id}/run")
    assert status == 202, queued
    assert queued["execution"] == "background"
    assert queued["source"] == "fixture"
    completed = _wait_job(schedule_api, queued["job_id"])
    assert completed["job"]["status"] == "succeeded"

    status, history = _get(schedule_api, f"/schedules/{schedule_id}/history?limit=20")
    assert status == 200
    assert history["search"]["id"] == schedule_id
    assert history["summary"] == {"total": 1, "succeeded": 1}
    run = history["runs"][0]
    assert run["run_id"] == queued["job_id"]
    assert run["trigger"] == "manual"
    assert run["source"] == "fixture"
    assert run["evidence_count"] > 0
    assert "not complete TikTok coverage" in history["coverage_note"]

    status, report = _get(schedule_api, f"/jobs/{run['run_id']}")
    assert status == 200
    assert report["run"]["status"] == "succeeded"
    assert report["evidence_for_run"] == run["evidence_count"]
    status, results = _get(schedule_api, f"/jobs/{run['run_id']}/results")
    assert status == 200 and results["videos"]

    status, paused = _post(schedule_api, f"/schedules/{schedule_id}/enabled", {"enabled": False})
    assert status == 200 and paused["schedule"]["enabled"] is False


def test_schedule_http_rejects_source_spoofing_and_invalid_input(schedule_api):
    status, payload = _post(
        schedule_api,
        "/schedules",
        {"query": "x", "interval_seconds": 60, "source": "live"},
    )
    assert status == 400 and "unsupported schedule fields" in payload["error"]

    for payload in (
        {"query": "x", "interval_seconds": True},
        {"query": "x", "interval_seconds": 59},
        {"query": "x", "interval_seconds": 60, "enabled": "true"},
        {"query": "x", "interval_seconds": 60, "profile": "turbo"},
        {"query": " " * 501, "interval_seconds": 60},
    ):
        status, response = _post(schedule_api, "/schedules", payload)
        assert status == 400, response

    status, response = _post(schedule_api, "/schedules/1/enabled", {"enabled": 1})
    assert status == 400
    status, response = _post(schedule_api, "/schedules/1/enabled", {"enabled": False, "source": "live"})
    assert status == 400


def test_schedule_http_rejects_unknown_ids_and_unbounded_history(schedule_api):
    status, response = _get(schedule_api, "/schedules/999/history")
    assert status == 404
    status, response = _post(schedule_api, "/schedules/999/enabled", {"enabled": True})
    assert status == 404
    status, response = _post(schedule_api, "/schedules/999/run")
    assert status == 404
    status, response = _get(schedule_api, "/schedules/1/history?limit=101")
    assert status == 400
