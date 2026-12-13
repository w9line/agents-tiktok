"""Asynchronous job execution for collection runs.

Jobs are plain rows plus a worker function, so the service works without a
broker. ``run_job`` is synchronous and testable; the CLI wraps it in a thread.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

from .discovery import DiscoveryError
from .models import CollectionBatch
from .repository import IngestStats, Repository
from .sources import SEARCH_PROFILES, SourceAdapter


@dataclass
class JobOutcome:
    run_id: int
    status: str
    stats: IngestStats
    pages_fetched: int
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "pages_fetched": self.pages_fetched,
            "stats": self.stats.as_dict(),
            "error": self.error,
        }


def run_job(
    conn: sqlite3.Connection,
    adapter: SourceAdapter,
    *,
    query: str,
    profile: str = "quick",
    meta: dict[str, Any] | None = None,
) -> JobOutcome:
    """Execute one search job end to end.

    A failing batch does not discard batches already committed: the run is
    marked ``partial`` and the error is recorded. A failure before any batch
    commits marks the run ``failed``.
    """
    if profile not in SEARCH_PROFILES:
        raise ValueError(f"unknown profile: {profile}; expected one of {sorted(SEARCH_PROFILES)}")

    repo = Repository(conn)
    run_id = repo.start_run(adapter.name, query, profile, meta=meta)
    totals = {
        "videos_inserted": 0,
        "videos_updated": 0,
        "videos_unchanged": 0,
        "comments_inserted": 0,
        "comments_updated": 0,
        "comments_unchanged": 0,
        "evidence_created": 0,
    }
    pages = 0
    committed_batches = 0
    errors: list[str] = []
    batch_errors: list[str] = []
    batch_meta: list[dict[str, Any]] = []
    discovery_reports: list[dict[str, Any]] = []

    try:
        batches: list[CollectionBatch] = adapter.search(query, profile)
    except DiscoveryError as exc:
        error = f"{type(exc).__name__}: {exc}"
        repo.finish_run(
            run_id,
            "failed",
            pages_fetched=exc.pages_fetched,
            error=error,
            meta={"discovery_router": exc.as_dict()},
        )
        return JobOutcome(run_id, "failed", IngestStats(), exc.pages_fetched, error)
    except Exception as exc:  # noqa: BLE001 - recorded, not swallowed
        error = f"{type(exc).__name__}: {exc}"
        repo.finish_run(run_id, "failed", error=error)
        return JobOutcome(run_id, "failed", IngestStats(), 0, error)

    for batch in batches:
        # Preserve observed source coverage even when persistence fails; router
        # traces also include pages counted by failed provider attempts.
        pages += batch.pages_fetched
        route_trace = batch.meta.get("discovery_router", {})
        pages += int(route_trace.get("pages_fetched_failed_attempts", 0))
        batch_meta.append(batch.meta)
        batch_errors.extend(batch.errors)
        discovery_report = batch.meta.get("discovery")
        if isinstance(discovery_report, dict):
            discovery_reports.append(discovery_report)
        try:
            stats = repo.ingest_batch(run_id, batch)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {exc}")
            break
        for key, value in stats.as_dict().items():
            totals[key] += value
        committed_batches += 1

    error = "; ".join(errors) or None
    if error is not None:
        status = "partial" if committed_batches else "failed"
    elif batch_errors:
        # A browser/index batch with observed pages and errors is partial, never
        # successful. Empty/challenged responses with no observed pages fail.
        status = "partial" if pages > 0 else "failed"
        error = "; ".join(batch_errors[:20])
    else:
        status = "succeeded"

    run_meta: dict[str, Any] = {
        "batches": committed_batches,
        "profile": profile,
        "batch_meta": batch_meta,
        "batch_errors": batch_errors,
        # Browser collector names retained for consumers of the live adapter.
        "collection_errors": batch_errors,
        "collection_batches": batch_meta,
    }
    if discovery_reports:
        run_meta["discovery_reports"] = discovery_reports
    repo.finish_run(
        run_id,
        status,
        pages_fetched=pages,
        error=error,
        meta=run_meta,
    )
    return JobOutcome(run_id, status, IngestStats(**totals), pages, error)


def job_report(conn: sqlite3.Connection, run_id: int) -> dict[str, Any] | None:
    """Status + results for one run, including evidence counts."""
    repo = Repository(conn)
    run = repo.get_run(run_id)
    if run is None:
        return None
    counts = repo.counts()
    evidence = conn.execute("SELECT COUNT(*) FROM evidence WHERE run_id = ?", (run_id,)).fetchone()[0]
    return {
        "run": run,
        "evidence_for_run": int(evidence),
        "corpus_counts": counts,
        "coverage_note": (
            "Counts reflect what was actually stored for this run. "
            "They are not a claim of complete TikTok coverage."
        ),
    }


def dump_run_meta(run: dict[str, Any]) -> str:
    return json.dumps(run.get("meta", {}), ensure_ascii=False, sort_keys=True)
