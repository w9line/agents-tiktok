"""SQLite-backed saved periodic searches and their bounded run history."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from .db import transaction
from .sources import SEARCH_PROFILES

MIN_INTERVAL_SECONDS = 60
MAX_INTERVAL_SECONDS = 30 * 24 * 60 * 60
MAX_SAVED_SEARCHES = 50
MAX_HISTORY_LIMIT = 100


def as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("time must include a timezone")
    return value.astimezone(UTC)


def timestamp(value: datetime) -> str:
    return as_utc(value).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _schedule_dict(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    result["enabled"] = bool(result["enabled"])
    result["source"] = result.pop("source_kind")
    result["provenance"] = json.loads(result.pop("provenance_json") or "{}")
    return result


def _validate_query_profile_interval(query: str, profile: str, interval_seconds: int) -> None:
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must be a non-empty string")
    if len(query.strip()) > 500:
        raise ValueError("query must be at most 500 characters")
    if not isinstance(profile, str) or profile not in SEARCH_PROFILES:
        raise ValueError(f"profile must be one of {sorted(SEARCH_PROFILES)}")
    if (
        isinstance(interval_seconds, bool)
        or not isinstance(interval_seconds, int)
        or not MIN_INTERVAL_SECONDS <= interval_seconds <= MAX_INTERVAL_SECONDS
    ):
        raise ValueError(
            f"interval_seconds must be an integer from {MIN_INTERVAL_SECONDS} to {MAX_INTERVAL_SECONDS}"
        )


def create_saved_search(
    conn: sqlite3.Connection,
    *,
    query: str,
    profile: str = "quick",
    interval_seconds: int,
    enabled: bool = True,
    source: str = "unknown",
    provenance: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Persist a saved search. The first automatic run is one interval later."""
    _validate_query_profile_interval(query, profile, interval_seconds)
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a boolean")
    if source not in {"live", "fixture", "unknown"}:
        raise ValueError("source must be live, fixture or unknown")
    stored_provenance = provenance or {"kind": source, "strategy": "unspecified"}
    if not isinstance(stored_provenance, dict) or stored_provenance.get("kind") != source:
        raise ValueError("provenance kind must match source")
    current = as_utc(now or datetime.now(UTC))
    created = timestamp(current)
    next_run = timestamp(current + timedelta(seconds=interval_seconds))
    with transaction(conn):
        count = int(conn.execute("SELECT COUNT(*) FROM periodic_search").fetchone()[0])
        if count >= MAX_SAVED_SEARCHES:
            raise ValueError(f"saved search limit reached ({MAX_SAVED_SEARCHES})")
        try:
            cur = conn.execute(
                "INSERT INTO periodic_search(query, profile, source_kind, provenance_json, interval_seconds, "
                "enabled, created_at, updated_at, next_run_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    query.strip(),
                    profile,
                    source,
                    json.dumps(stored_provenance, ensure_ascii=False, sort_keys=True),
                    interval_seconds,
                    int(enabled),
                    created,
                    created,
                    next_run,
                ),
            )
        except sqlite3.IntegrityError as exc:
            if enabled:
                raise ValueError("an identical enabled saved search already exists") from exc
            raise
        row = conn.execute("SELECT * FROM periodic_search WHERE id = ?", (cur.lastrowid,)).fetchone()
        assert row is not None
        return _schedule_dict(row)


def list_saved_searches(conn: sqlite3.Connection, *, limit: int = MAX_SAVED_SEARCHES) -> list[dict[str, Any]]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_SAVED_SEARCHES:
        raise ValueError(f"limit must be an integer from 1 to {MAX_SAVED_SEARCHES}")
    rows = conn.execute("SELECT * FROM periodic_search ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [_schedule_dict(row) for row in rows]


def get_saved_search(conn: sqlite3.Connection, search_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM periodic_search WHERE id = ?", (search_id,)).fetchone()
    return _schedule_dict(row) if row else None


def toggle_saved_search(
    conn: sqlite3.Connection,
    search_id: int,
    *,
    enabled: bool,
    now: datetime | None = None,
) -> dict[str, Any]:
    if isinstance(search_id, bool) or not isinstance(search_id, int) or search_id < 1:
        raise ValueError("search_id must be a positive integer")
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a boolean")
    current = as_utc(now or datetime.now(UTC))
    with transaction(conn):
        row = conn.execute("SELECT * FROM periodic_search WHERE id = ?", (search_id,)).fetchone()
        if row is None:
            raise ValueError(f"saved search {search_id} not found")
        interval = int(row["interval_seconds"])
        next_run = timestamp(current + timedelta(seconds=interval)) if enabled else row["next_run_at"]
        try:
            conn.execute(
                "UPDATE periodic_search SET enabled = ?, updated_at = ?, next_run_at = ? WHERE id = ?",
                (int(enabled), timestamp(current), next_run, search_id),
            )
        except sqlite3.IntegrityError as exc:
            if enabled:
                raise ValueError("an identical enabled saved search already exists") from exc
            raise
        updated = conn.execute("SELECT * FROM periodic_search WHERE id = ?", (search_id,)).fetchone()
        assert updated is not None
        return _schedule_dict(updated)


def scheduled_search_history(
    conn: sqlite3.Connection, search_id: int, *, limit: int = 20
) -> dict[str, Any] | None:
    if isinstance(search_id, bool) or not isinstance(search_id, int) or search_id < 1:
        raise ValueError("search_id must be a positive integer")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_HISTORY_LIMIT:
        raise ValueError(f"limit must be an integer from 1 to {MAX_HISTORY_LIMIT}")
    schedule = get_saved_search(conn, search_id)
    if schedule is None:
        return None
    summary_rows = conn.execute(
        "SELECT r.status, COUNT(*) AS count FROM periodic_search_run sr "
        "JOIN collection_run r ON r.id = sr.run_id WHERE sr.search_id = ? GROUP BY r.status",
        (search_id,),
    ).fetchall()
    summary = {"total": sum(int(row["count"]) for row in summary_rows)}
    summary.update({str(row["status"]): int(row["count"]) for row in summary_rows})
    rows = conn.execute(
        "SELECT sr.scheduled_for, sr.trigger, r.id AS run_id, r.source, r.query, r.profile, r.status, "
        "r.started_at, r.finished_at, r.pages_fetched, r.error, r.meta_json "
        "FROM periodic_search_run sr JOIN collection_run r ON r.id = sr.run_id "
        "WHERE sr.search_id = ? ORDER BY sr.id DESC LIMIT ?",
        (search_id, limit),
    ).fetchall()
    runs = []
    for row in rows:
        item = dict(row)
        item["meta"] = json.loads(item.pop("meta_json") or "{}")
        item["evidence_count"] = int(
            conn.execute("SELECT COUNT(*) FROM evidence WHERE run_id = ?", (item["run_id"],)).fetchone()[0]
        )
        runs.append(item)
    return {
        "search": schedule,
        "summary": summary,
        "runs": runs,
        "coverage_note": (
            "Counts describe recorded runs and observed data only, not complete TikTok coverage."
        ),
    }


__all__ = [
    "MAX_HISTORY_LIMIT",
    "MAX_INTERVAL_SECONDS",
    "MAX_SAVED_SEARCHES",
    "MIN_INTERVAL_SECONDS",
    "as_utc",
    "create_saved_search",
    "get_saved_search",
    "list_saved_searches",
    "parse_timestamp",
    "scheduled_search_history",
    "timestamp",
    "toggle_saved_search",
]
