"""Saved periodic search tests: fake time, restart, limits and MCP surface."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agents_tiktok.async_runner import JobRunner
from agents_tiktok.db import connect, init_db, transaction
from agents_tiktok.mcp_server import MCPServer
from agents_tiktok.provenance import fixture_adapter
from agents_tiktok.schedules import (
    MAX_INTERVAL_SECONDS,
    MAX_SAVED_SEARCHES,
    MIN_INTERVAL_SECONDS,
    create_saved_search,
)
from agents_tiktok.sources import FixtureTransport, TikTokAdapter


class CountingAdapter:
    name = "tiktok"
    provenance_kind = "fixture"
    provenance_strategy = "test_fixture"

    def __init__(self, fixture: Path):
        self.delegate = TikTokAdapter(FixtureTransport(fixture))
        self.queries: list[str] = []

    def search(self, query: str, profile: str):
        self.queries.append(query)
        return self.delegate.search(query, profile)


def _runner(
    db_path: Path,
    fixture: Path,
    *,
    now_provider=None,
    max_queue: int = 32,
    scheduler_poll_interval: float = 3600,
) -> JobRunner:
    adapter = CountingAdapter(fixture)
    return JobRunner(
        str(db_path),
        lambda: adapter,
        adapter=fixture_adapter(str(fixture)),
        now_provider=now_provider,
        scheduler_poll_interval=scheduler_poll_interval,
        max_queue=max_queue,
    )


def _create_fixture_search(conn, fixture: Path, *, query: str, now: datetime):
    provenance = fixture_adapter(str(fixture)).provenance().as_dict()
    return create_saved_search(
        conn,
        query=query,
        interval_seconds=60,
        source="fixture",
        provenance=provenance,
        now=now,
    )


def _wait_terminal(runner: JobRunner, job_id: int) -> dict:
    import time

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = runner.status(job_id)
        if status["terminal"]:
            return status
        time.sleep(0.01)
    raise AssertionError(f"job {job_id} did not finish: {runner.status(job_id)}")


def test_saved_search_validation_and_duplicate_enabled_guard(conn):
    now = datetime(2030, 1, 1, tzinfo=UTC)
    saved = create_saved_search(conn, query="  kittens  ", interval_seconds=60, now=now)
    assert saved["query"] == "kittens"
    assert saved["enabled"] is True
    assert saved["next_run_at"] == "2030-01-01T00:01:00.000000Z"

    with pytest.raises(ValueError, match="identical enabled"):
        create_saved_search(conn, query="KITTENS", interval_seconds=60, now=now)
    for value in (True, 59, MAX_INTERVAL_SECONDS + 1, "60"):
        with pytest.raises(ValueError, match="interval_seconds"):
            create_saved_search(conn, query="different", interval_seconds=value, now=now)
    assert MAX_SAVED_SEARCHES == 50
    assert MIN_INTERVAL_SECONDS == 60


def test_saved_search_count_limit(conn):
    now = datetime(2030, 1, 1, tzinfo=UTC)
    for i in range(MAX_SAVED_SEARCHES):
        create_saved_search(
            conn,
            query=f"saved query {i}",
            interval_seconds=60,
            enabled=False,
            now=now,
        )
    with pytest.raises(ValueError, match="saved search limit"):
        create_saved_search(conn, query="one too many", interval_seconds=60, now=now)


def test_fake_time_dispatch_duplicate_prevention_and_restart_recovery(tmp_path, fixture_path):
    db_path = tmp_path / "schedules.sqlite3"
    now = datetime(2030, 1, 1, tzinfo=UTC)
    conn = connect(db_path)
    init_db(conn)
    saved = _create_fixture_search(conn, fixture_path, query="delivery app", now=now)
    conn.close()

    first = _runner(db_path, fixture_path, now_provider=lambda: now)
    assert first.dispatch_due_schedules(now=now + timedelta(seconds=59)) == []
    ids = first.dispatch_due_schedules(now=now + timedelta(seconds=60))
    assert len(ids) == 1
    assert first.dispatch_due_schedules(now=now + timedelta(seconds=60)) == []
    first.stop()  # Simulate process loss with a durable queued job.

    restarted = _runner(db_path, fixture_path, now_provider=lambda: now + timedelta(seconds=60))
    restarted.start()
    status = _wait_terminal(restarted, ids[0])
    assert status["status"] == "succeeded"
    report = restarted.saved_search_history(saved["id"])
    assert report is not None
    assert report["summary"] == {"total": 1, "succeeded": 1}
    assert report["runs"][0]["run_id"] == ids[0]
    assert report["runs"][0]["trigger"] == "scheduled"
    assert report["runs"][0]["source"] == "fixture"
    restarted.shutdown()


def test_background_scheduler_polls_with_fake_time(tmp_path, fixture_path):
    now = [datetime(2030, 1, 15, tzinfo=UTC)]
    runner = _runner(
        tmp_path / "background-scheduler.sqlite3",
        fixture_path,
        now_provider=lambda: now[0],
        scheduler_poll_interval=0.01,
    )
    saved = runner.create_saved_search(
        query="automatically collected",
        interval_seconds=60,
        enabled=False,
    )
    runner.toggle_saved_search(saved["id"], enabled=True)
    now[0] += timedelta(seconds=60)

    try:
        deadline = time.monotonic() + 5
        report = None
        while time.monotonic() < deadline:
            report = runner.saved_search_history(saved["id"])
            if report and report["summary"].get("succeeded") == 1:
                break
            time.sleep(0.01)
        assert report is not None
        assert report["summary"] == {"total": 1, "succeeded": 1}
        assert report["runs"][0]["trigger"] == "scheduled"
    finally:
        runner.shutdown()


def test_concurrent_scheduler_ticks_enqueue_one_occurrence(tmp_path, fixture_path):
    db_path = tmp_path / "race.sqlite3"
    now = datetime(2030, 2, 1, tzinfo=UTC)
    conn = connect(db_path)
    init_db(conn)
    _create_fixture_search(conn, fixture_path, query="concurrency", now=now)
    conn.close()
    a = _runner(db_path, fixture_path)
    b = _runner(db_path, fixture_path)
    barrier = threading.Barrier(2)

    def dispatch(runner):
        barrier.wait()
        return runner.dispatch_due_schedules(now=now + timedelta(seconds=60))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(dispatch, (a, b)))
    assert sum(map(len, results)) == 1
    conn = connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM periodic_search_run").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM collection_run WHERE status = 'queued'").fetchone()[0] == 1
    finally:
        conn.close()
    a.stop()
    b.stop()


def test_scheduler_dispatch_batch_is_bounded(tmp_path, fixture_path):
    db_path = tmp_path / "batch-limit.sqlite3"
    now = datetime(2030, 2, 15, tzinfo=UTC)
    conn = connect(db_path)
    init_db(conn)
    for i in range(10):
        _create_fixture_search(conn, fixture_path, query=f"batch query {i}", now=now)
    conn.close()
    runner = _runner(db_path, fixture_path)
    due = now + timedelta(seconds=60)
    assert len(runner.dispatch_due_schedules(now=due)) == 8
    assert len(runner.dispatch_due_schedules(now=due)) == 2
    runner.stop()


def test_missed_intervals_coalesce_and_queue_full_keeps_due_schedule(tmp_path, fixture_path):
    db_path = tmp_path / "coalesce.sqlite3"
    now = datetime(2030, 3, 1, tzinfo=UTC)
    conn = connect(db_path)
    init_db(conn)
    saved = _create_fixture_search(conn, fixture_path, query="coalesce", now=now)
    conn.close()
    runner = _runner(db_path, fixture_path, max_queue=1)

    conn = connect(db_path)
    init_db(conn)
    with transaction(conn):
        conn.execute(
            "INSERT INTO collection_run(source, query, profile, status, started_at, queued_at) "
            "VALUES ('fixture', 'other', 'quick', 'queued', ?, ?)",
            ("2030-03-01T00:00:00.000000Z", "2030-03-01T00:00:00.000000Z"),
        )
    conn.close()
    far_future = now + timedelta(seconds=310)
    assert runner.dispatch_due_schedules(now=far_future) == []
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT next_run_at FROM periodic_search WHERE id = ?", (saved["id"],)).fetchone()
        assert row["next_run_at"] == "2030-03-01T00:01:00.000000Z"
        conn.execute("DELETE FROM collection_run WHERE query = 'other'")
    finally:
        conn.close()

    ids = runner.dispatch_due_schedules(now=far_future)
    assert len(ids) == 1
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT next_run_at FROM periodic_search WHERE id = ?", (saved["id"],)).fetchone()
        assert row["next_run_at"] == "2030-03-01T00:06:00.000000Z"
    finally:
        conn.close()
    runner.stop()


def test_manual_run_rejects_schedule_from_different_adapter(tmp_path, fixture_path):
    db_path = tmp_path / "provenance-mismatch.sqlite3"
    now = datetime(2030, 4, 1, tzinfo=UTC)
    conn = connect(db_path)
    init_db(conn)
    saved = create_saved_search(
        conn,
        query="source-bound",
        interval_seconds=60,
        source="live",
        provenance={"kind": "live", "strategy": "browser"},
        enabled=True,
        now=now,
    )
    conn.close()
    runner = _runner(db_path, fixture_path, now_provider=lambda: now + timedelta(seconds=60))
    assert runner.dispatch_due_schedules(now=now + timedelta(seconds=60)) == []
    assert runner.list_saved_searches()[0]["configured_adapter_match"] is False
    runner.toggle_saved_search(saved["id"], enabled=False)
    with pytest.raises(ValueError, match="provenance does not match"):
        runner.toggle_saved_search(saved["id"], enabled=True)
    with pytest.raises(ValueError, match="provenance does not match"):
        runner.run_saved_search(saved["id"])
    runner.stop()


def test_mcp_saved_search_lifecycle_manual_run_and_report(tmp_path, fixture_path):
    db_path = tmp_path / "mcp-schedules.sqlite3"
    conn = connect(db_path)
    init_db(conn)
    adapter = fixture_adapter(str(fixture_path))
    runner = JobRunner(
        str(db_path),
        adapter.factory,
        adapter=adapter,
        scheduler_poll_interval=3600,
    )
    server = MCPServer(conn, adapter, runner)

    def call(name: str, arguments: dict):
        response = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        assert response is not None
        result = response["result"]
        assert not result["isError"], result
        return result["structuredContent"]

    try:
        created = call(
            "create_scheduled_search",
            {"query": "delivery app", "profile": "quick", "interval_seconds": 3600, "enabled": False},
        )
        search_id = created["search"]["id"]
        assert created["source"] == "fixture"
        assert created["search"]["enabled"] is False
        assert call("list_scheduled_searches", {})["scheduled_searches"][0]["id"] == search_id
        enabled = call("toggle_scheduled_search", {"search_id": search_id, "enabled": True})
        assert enabled["search"]["enabled"] is True

        queued = call("run_scheduled_search", {"search_id": search_id})
        assert queued["status"] == "queued"
        terminal = _wait_terminal(runner, queued["job_id"])
        assert terminal["status"] == "succeeded"
        history = call("get_scheduled_search_history", {"search_id": search_id})
        assert history["summary"] == {"total": 1, "succeeded": 1}
        assert history["runs"][0]["run_id"] == queued["job_id"]
        assert history["runs"][0]["trigger"] == "manual"
        assert "not complete TikTok coverage" in history["coverage_note"]
    finally:
        server.close()
        conn.close()
