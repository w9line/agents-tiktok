"""Asynchronous job execution for collection runs.

Jobs are plain rows plus a worker function, so the service works without a
broker. ``run_job`` is synchronous and testable; the CLI wraps it in a thread.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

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
    collection_errors: list[str] = []
    batch_meta: list[dict[str, Any]] = []
    error: str | None = None

    try:
        batches: list[CollectionBatch] = adapter.search(query, profile)
    except Exception as exc:  # noqa: BLE001 - recorded, not swallowed
        repo.finish_run(run_id, "failed", error=f"{type(exc).__name__}: {exc}")
        return JobOutcome(run_id, "failed", IngestStats(), 0, f"{type(exc).__name__}: {exc}")

    for batch in batches:
        try:
            stats = repo.ingest_batch(run_id, batch)
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
            break
        for key, value in stats.as_dict().items():
            totals[key] += value
        pages += batch.pages_fetched
        committed_batches += 1
        collection_errors.extend(batch.errors)
        if batch.meta:
            batch_meta.append(batch.meta)

    has_collected_records = any(
        totals[key] > 0
        for key in (
            "videos_inserted",
            "videos_updated",
            "videos_unchanged",
            "comments_inserted",
            "comments_updated",
            "comments_unchanged",
        )
    )
    if error is not None:
        status = "partial" if committed_batches else "failed"
    elif collection_errors:
        status = "partial" if has_collected_records else "failed"
        error = "; ".join(collection_errors)
    else:
        status = "succeeded"

    repo.finish_run(
        run_id,
        status,
        pages_fetched=pages,
        error=error,
        meta={
            "batches": committed_batches,
            "profile": profile,
            "collection_errors": collection_errors,
            "collection_batches": batch_meta,
        },
    )
    return JobOutcome(run_id, status, IngestStats(**totals), pages, error)


def job_report(conn: sqlite3.Connection, run_id: int) -> dict[str, Any] | None:
    """Status + results for one run, including evidence counts."""
    repo = Repository(conn)
    run = repo.get_run(run_id)
    if run is None:
        return None
    counts = repo.counts()
    evidence = conn.execute(
        "SELECT COUNT(*) FROM evidence WHERE run_id = ?", (run_id,)
    ).fetchone()[0]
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
