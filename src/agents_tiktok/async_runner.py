"""In-process background job runner: enqueue, status, cancellation, limits.

The database row in ``collection_run`` is the source of truth. A worker thread
claims a queued row with an atomic compare-and-set, then runs the ordinary
synchronous :func:`agents_tiktok.jobs.run_job` against its **own** SQLite
connection. Nothing about the corpus schema changes: an async job is the same
kind of collection run, only started in the background.

Lifecycle
---------
    queued -> running -> succeeded | partial | failed | cancelled

* ``queued``    row exists, no worker owns it yet (survives a process restart).
* ``running``   exactly one worker owns it (``worker_id`` + ``heartbeat_at``).
* terminal      finished by the runner, or ``cancelled`` by a user request.

Cancellation is cooperative and reliable in both windows:

* queued: the row is moved straight to ``cancelled``; a worker that later tries
  to claim it fails the compare-and-set and never starts collection.
* running: the ownership token is revoked immediately by ``cancel_job``; the
  worker notices at the next checkpoint (between adapter batches), stops,
  marks the row ``cancelled`` and only then does any worker touch the row's
  final state. Batches already committed by ``run_job`` stay in the corpus and
  are recorded in ``meta["batches_committed"]``.

Resource limits (per runner, enforced with primitives, not hopes)
-----------------------------------------------------------------
* ``max_concurrency`` worker threads —— excess jobs stay ``queued``.
* per-job wall-clock deadline (``job_timeout``) —— an expired job is marked
  ``failed`` with a bounded ``timed out after Ns`` error. A ``run_job`` that is
  still blocked inside its adapter is abandoned, not silently retried.
* bounded queue (``max_queue``) —— ``enqueue`` raises ``JobQueueFull`` instead
  of growing without limit.
* ``max_jobs_per_submitter`` —— the submitter is a local escape hatch for the
  MCP/HTTP surface (e.g. a ``client_id``), so one caller cannot flood the queue.

Everything here is stdlib-only and offline; the bundled adapter is fixture
backed, so a background job is a real background job over fixture data, not a
live TikTok search.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .db import connect, init_db, transaction
from .jobs import JobCancelled, JobOutcome, run_job
from .provenance import (
    FIXTURE,
    LIVE,
    PROVENANCE_KINDS,
    PROVENANCE_META_KEY,
    UNKNOWN,
    AdapterProvenance,
    CollectionAdapter,
    describe_adapter,
    provenance_note,
)
from .repository import Repository, utcnow
from .schedules import (
    MAX_SAVED_SEARCHES,
    create_saved_search,
    get_saved_search,
    list_saved_searches,
    parse_timestamp,
    scheduled_search_history,
    timestamp,
    toggle_saved_search,
)
from .sources import SEARCH_PROFILES, SourceAdapter

logger = logging.getLogger(__name__)
MAX_SCHEDULED_PER_POLL = 8
DEFAULT_JOB_TIMEOUT_SECONDS = 30.0
DEFAULT_ANALYSIS_JOB_TIMEOUT_SECONDS = 1800.0
SCALE_STALE_RUN_SECONDS = 120
MAX_SCALE_RESTART_RECOVERIES = 3


def _default_job_timeout() -> float:
    configured = os.environ.get("COMMENT_ANALYSIS_JOB_TIMEOUT_SECONDS")
    if configured is not None:
        try:
            value = float(configured)
        except ValueError as exc:
            raise ValueError("COMMENT_ANALYSIS_JOB_TIMEOUT_SECONDS must be a positive number") from exc
        if value <= 0:
            raise ValueError("COMMENT_ANALYSIS_JOB_TIMEOUT_SECONDS must be a positive number")
        return value
    if os.environ.get("COMMENT_ANALYSIS_PROVIDER", "").strip():
        return DEFAULT_ANALYSIS_JOB_TIMEOUT_SECONDS
    return DEFAULT_JOB_TIMEOUT_SECONDS

QUEUED = "queued"
RUNNING = "running"
TERMINAL_STATUSES = frozenset({"succeeded", "partial", "failed", "cancelled"})
ALL_STATUSES = frozenset({QUEUED, RUNNING}) | TERMINAL_STATUSES

# Kept for callers that pin a note; the MCP/HTTP surfaces derive it from the
# adapter actually configured (see provenance.provenance_note).
EXECUTION_NOTE = (
    "Background execution: start returns a job_id before collection finishes. "
    "Results depend on the configured source adapter; consult persisted provenance for its caveat."
)
LIVE_EXECUTION_NOTE = (
    "Background execution uses the configured live browser/index fallback. "
    "Results are bounded and may be partial or unavailable; they are not a completeness claim."
)


class JobQueueFull(RuntimeError):
    """Raised when enqueue would exceed a configured queue/submitter limit."""


class UnknownJob(LookupError):
    """Raised when a job id does not exist."""


class _UnbuildableAdapter:
    """Stand-in for a factory that could not be built: provenance stays unknown."""

    name = "unknown"

    def search(self, query: str, profile: str):  # pragma: no cover - never dispatched
        raise RuntimeError("adapter factory could not be built")


@dataclass(frozen=True)
class EnqueuedJob:
    job_id: int
    status: str

    def as_dict(self) -> dict[str, Any]:
        return {"job_id": self.job_id, "status": self.status}


class BatchCheckpoint:
    """Adapter proxy that lets the runner observe progress and cancellation.

    ``run_job`` consumes ``adapter.search(...)`` as a list, so the checkpoint
    cannot wrap iteration inside a running loop. Instead it wraps the adapter's
    ``search`` and consults the cancellation hook immediately before and after
    the adapter call; the runner additionally polls between jobs and on the
    deadline. Adapters that return many batches still finish as one adapter
    call, which is recorded honestly in the job meta.
    """

    def __init__(self, adapter: SourceAdapter, hook: Callable[[], None]) -> None:
        self._adapter = adapter
        self._hook = hook
        self.name = adapter.name

    def search(self, query: str, profile: str):
        self._hook()
        return self._adapter.search(query, profile)

    def search_with_progress(self, query: str, profile: str, *, progress_callback):
        self._hook()
        search = getattr(self._adapter, "search_with_progress", None)
        if not callable(search):
            return self._adapter.search(query, profile)

        def checkpoint(progress: dict[str, Any]) -> None:
            try:
                self._hook()
            except JobCancelled as exc:
                pages = progress.get("pages_fetched", 0)
                exc.pages_fetched = pages if isinstance(pages, int) and not isinstance(pages, bool) else 0
                raise
            progress_callback(progress)

        result = search(query, profile, progress_callback=checkpoint)
        self._hook()
        return result


def claim_job(conn: sqlite3.Connection, job_id: int, worker_id: str) -> bool:
    """Atomically move one ``queued`` job to ``running`` for this worker.

    The compare-and-set is the only place a worker may take ownership, so two
    workers can never both start the same job and a cancelled queued job can
    never be started.
    """
    with transaction(conn):
        cur = conn.execute(
            "UPDATE collection_run SET status = 'running', worker_id = ?, started_at = ?, heartbeat_at = ? "
            "WHERE id = ? AND status = 'queued'",
            (worker_id, utcnow(), utcnow(), job_id),
        )
        claimed = cur.rowcount == 1
    return claimed


def heartbeat(conn: sqlite3.Connection, job_id: int, worker_id: str) -> bool:
    """Refresh liveness for a job this worker still owns; False means lost."""
    with transaction(conn):
        cur = conn.execute(
            "UPDATE collection_run SET heartbeat_at = ? WHERE id = ? "
            "AND status = 'running' AND worker_id = ?",
            (utcnow(), job_id, worker_id),
        )
        alive = cur.rowcount == 1
    return alive


def owns_job(conn: sqlite3.Connection, job_id: int, worker_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM collection_run WHERE id = ? AND status = 'running' AND worker_id = ?",
        (job_id, worker_id),
    ).fetchone()
    return row is not None


def recover_stale_scale_jobs(conn: sqlite3.Connection, *, now: datetime | None = None) -> list[int]:
    """Requeue only stale very-deep runs; active workers keep refreshing heartbeats."""
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        raise ValueError("recovery clock must be timezone-aware")
    current = current.astimezone(UTC)
    cutoff = timestamp(current - timedelta(seconds=SCALE_STALE_RUN_SECONDS))
    recovered: list[int] = []
    with transaction(conn):
        rows = conn.execute(
            "SELECT id, meta_json FROM collection_run WHERE status = 'running' "
            "AND profile = 'very_deep' AND heartbeat_at IS NOT NULL AND heartbeat_at < ? ORDER BY id",
            (cutoff,),
        ).fetchall()
        for row in rows:
            job_id = int(row["id"])
            meta = json.loads(row["meta_json"] or "{}")
            retries = int(meta.get("scale_restart_recoveries", 0))
            if retries >= MAX_SCALE_RESTART_RECOVERIES:
                final_status = "partial" if int(meta.get("batches_committed", 0)) else "failed"
                meta["scale_recovery_exhausted"] = True
                conn.execute(
                    "UPDATE collection_run SET status = ?, finished_at = ?, error = ?, meta_json = ?, "
                    "worker_id = NULL WHERE id = ? AND status = 'running' AND heartbeat_at < ?",
                    (
                        final_status,
                        timestamp(current),
                        "interrupted scale job exceeded restart recovery limit",
                        json.dumps(meta, ensure_ascii=False),
                        job_id,
                        cutoff,
                    ),
                )
                continue
            meta["scale_restart_recoveries"] = retries + 1
            meta["scale_last_recovered_at"] = timestamp(current)
            cur = conn.execute(
                "UPDATE collection_run SET status = 'queued', worker_id = NULL, queued_at = ?, "
                "heartbeat_at = NULL, error = NULL, meta_json = ? "
                "WHERE id = ? AND status = 'running' AND heartbeat_at < ?",
                (timestamp(current), json.dumps(meta, ensure_ascii=False), job_id, cutoff),
            )
            if cur.rowcount == 1:
                recovered.append(job_id)
    return recovered


def cancel_job(conn: sqlite3.Connection, job_id: int) -> dict[str, Any]:
    """Request cancellation. Returns the job's status after the request.

    A queued job is cancelled immediately. A running job is marked ``cancelling``
    and its ownership token cleared so the worker's next checkpoint stops; the
    worker then writes the terminal ``cancelled`` row. Terminal jobs are left
    alone (``cancel(requested=False)``) instead of being rewritten.
    """
    now = utcnow()
    with transaction(conn):
        row = conn.execute("SELECT status, meta_json FROM collection_run WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise UnknownJob(f"job {job_id} not found")
        status = row["status"]
        if status in TERMINAL_STATUSES:
            return {"job_id": job_id, "status": status, "cancel_requested": False}
        meta = json.loads(row["meta_json"] or "{}")
        meta["cancel_requested_at"] = now
        if status == QUEUED:
            conn.execute(
                "UPDATE collection_run SET status = 'cancelled', finished_at = ?, error = ?, meta_json = ? "
                "WHERE id = ?",
                (now, "cancelled before the job started", json.dumps(meta, ensure_ascii=False), job_id),
            )
            return {"job_id": job_id, "status": "cancelled", "cancel_requested": True}
        # running: revoke ownership so the worker can no longer finalize as success.
        conn.execute(
            "UPDATE collection_run SET status = 'cancelling', worker_id = NULL, meta_json = ? WHERE id = ?",
            (json.dumps(meta, ensure_ascii=False), job_id),
        )
        return {"job_id": job_id, "status": "cancelling", "cancel_requested": True}


class JobRunner:
    """Bounded background worker pool over local SQLite jobs."""

    def __init__(
        self,
        db_path: str,
        adapter_factory: Callable[[], SourceAdapter],
        *,
        max_concurrency: int = 2,
        job_timeout: float | None = None,
        max_queue: int = 32,
        max_jobs_per_submitter: int = 16,
        poll_interval: float = 0.02,
        adapter: CollectionAdapter | None = None,
        now_provider: Callable[[], datetime] | None = None,
        scheduler_poll_interval: float = 1.0,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        job_timeout = _default_job_timeout() if job_timeout is None else float(job_timeout)
        if job_timeout <= 0:
            raise ValueError("job_timeout must be positive")
        if max_queue < 1:
            raise ValueError("max_queue must be at least 1")
        if max_jobs_per_submitter < 1:
            raise ValueError("max_jobs_per_submitter must be at least 1")
        if poll_interval <= 0:
            raise ValueError("poll_interval must be positive")
        if scheduler_poll_interval <= 0:
            raise ValueError("scheduler_poll_interval must be positive")
        self.db_path = db_path
        self.adapter_factory = adapter_factory
        # Provenance is fixed at construction: either the surface supplied a
        # registry entry (validated against the adapter it builds), or it is
        # derived from the adapter, or - for an unregistered factory - it stays
        # explicitly ``unknown`` instead of defaulting to a false ``fixture``.
        self.collection_adapter = adapter
        self.provenance: AdapterProvenance = (
            adapter.provenance() if adapter is not None else self._factory_provenance()
        )
        if self.provenance.kind not in PROVENANCE_KINDS:  # pragma: no cover - defensive
            raise ValueError(f"unsupported provenance kind: {self.provenance.kind!r}")
        self.max_concurrency = max_concurrency
        self.job_timeout = float(job_timeout)
        self.max_queue = max_queue
        self.max_jobs_per_submitter = max_jobs_per_submitter
        self.poll_interval = poll_interval
        self.scheduler_poll_interval = float(scheduler_poll_interval)
        self.now_provider = now_provider or (lambda: datetime.now(UTC))
        self.worker_id = f"worker-{uuid.uuid4().hex[:8]}"

        self._cond = threading.Condition()
        self._pending: list[tuple[int, threading.Event]] = []
        self._threads: list[threading.Thread] = []
        self._schedule_thread: threading.Thread | None = None
        self._scheduler_stop = threading.Event()
        self._running: set[int] = set()
        self._started = False
        self._stopped = False
        self._active = 0

        init_conn = self._connect()
        try:
            init_conn.executescript(
                "CREATE INDEX IF NOT EXISTS idx_run_status ON collection_run(status, id);"
            )
        finally:
            init_conn.close()

    # ------------------------------------------------------------ plumbing
    def _factory_provenance(self) -> AdapterProvenance:
        """Classify an injected factory by building one throwaway adapter.

        A factory that raises here (e.g. missing optional live dependency) is
        still classified ``unknown``: construction must not depend on the live
        stack being importable, and ``unknown`` never claims to be fixture data.
        """
        try:
            return describe_adapter(self.adapter_factory())
        except Exception:  # noqa: BLE001 - provenance must not fail runner construction
            return describe_adapter(_UnbuildableAdapter())

    def _connect(self) -> sqlite3.Connection:
        conn = connect(self.db_path)
        init_db(conn)
        return conn

    def start(self) -> None:
        with self._cond:
            if self._started or self._stopped:
                return
            self._started = True
            conn = self._connect()
            try:
                recover_stale_scale_jobs(conn)
                queued_ids = [
                    int(row[0])
                    for row in conn.execute(
                        "SELECT id FROM collection_run WHERE status = 'queued' ORDER BY id"
                    ).fetchall()
                ]
            finally:
                conn.close()
            already_pending = {job_id for job_id, _ in self._pending}
            self._pending.extend(
                (job_id, threading.Event())
                for job_id in queued_ids
                if job_id not in already_pending
            )
            for n in range(self.max_concurrency):
                thread = threading.Thread(
                    target=self._worker_loop, name=f"agents-tiktok-{self.worker_id}-{n}", daemon=True
                )
                self._threads.append(thread)
                thread.start()
            self._scheduler_stop.clear()
            self._schedule_thread = threading.Thread(
                target=self._schedule_loop,
                name=f"agents-tiktok-scheduler-{self.worker_id}",
                daemon=True,
            )
            self._schedule_thread.start()

    def stop(self, *, timeout: float = 5.0) -> None:
        """Stop accepting work and stop idle workers; running jobs are not killed."""
        with self._cond:
            self._stopped = True
            self._started = False
            self._pending.clear()
            self._scheduler_stop.set()
            self._cond.notify_all()
        if self._schedule_thread is not None:
            self._schedule_thread.join(timeout=timeout)
            self._schedule_thread = None
        for thread in self._threads:
            thread.join(timeout=timeout)
        self._threads.clear()

    def _schedule_loop(self) -> None:
        while not self._scheduler_stop.wait(self.scheduler_poll_interval):
            try:
                conn = self._connect()
                try:
                    recovered = recover_stale_scale_jobs(conn)
                finally:
                    conn.close()
                if recovered:
                    with self._cond:
                        pending_ids = {job_id for job_id, _ in self._pending} | self._running
                        self._pending.extend(
                            (job_id, threading.Event()) for job_id in recovered if job_id not in pending_ids
                        )
                        self._cond.notify_all()
                self.dispatch_due_schedules()
            except Exception:  # noqa: BLE001 - scheduler failures must not kill workers
                logger.exception("periodic search scheduler tick failed")

    def _worker_loop(self) -> None:
        while True:
            with self._cond:
                while not self._pending and not self._stopped:
                    self._cond.wait()
                if self._stopped:
                    return
                job_id, cancel_event = self._pending.pop(0)
                self._active += 1
                self._running.add(job_id)
            try:
                self._execute(job_id, cancel_event)
            finally:
                with self._cond:
                    self._active -= 1
                    self._running.discard(job_id)
                    self._cond.notify_all()

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Block until no queued-and-dispatched job is running (tests/lifecycle)."""
        with self._cond:
            return self._cond.wait_for(lambda: not self._pending and self._active == 0, timeout=timeout)

    # ------------------------------------------------------------- schedules
    def create_saved_search(
        self,
        *,
        query: str,
        profile: str = "quick",
        interval_seconds: int,
        enabled: bool = True,
    ) -> dict[str, Any]:
        conn = self._connect()
        try:
            saved = create_saved_search(
                conn,
                query=query,
                profile=profile,
                interval_seconds=interval_seconds,
                enabled=enabled,
                source=self.provenance.kind,
                provenance=self.provenance.as_dict(),
                now=self.now_provider(),
            )
        finally:
            conn.close()
        if enabled:
            self.start()
        return saved

    def list_saved_searches(self, *, limit: int = 50) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            searches = list_saved_searches(conn, limit=limit)
            for search in searches:
                search["configured_adapter_match"] = self._schedule_matches_adapter(search)
            return searches
        finally:
            conn.close()

    def toggle_saved_search(self, search_id: int, *, enabled: bool) -> dict[str, Any]:
        conn = self._connect()
        try:
            if enabled:
                existing = get_saved_search(conn, search_id)
                if existing is not None and not self._schedule_matches_adapter(existing):
                    raise ValueError("saved search provenance does not match this configured adapter")
            saved = toggle_saved_search(
                conn, search_id, enabled=enabled, now=self.now_provider()
            )
            saved["configured_adapter_match"] = self._schedule_matches_adapter(saved)
        finally:
            conn.close()
        if enabled:
            self.start()
        return saved

    def saved_search_history(self, search_id: int, *, limit: int = 20) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            report = scheduled_search_history(conn, search_id, limit=limit)
            if report is not None:
                report["search"]["configured_adapter_match"] = self._schedule_matches_adapter(
                    report["search"]
                )
            return report
        finally:
            conn.close()

    def run_saved_search(self, search_id: int) -> EnqueuedJob:
        """Queue one manual run through the same bounded worker and source adapter."""
        if isinstance(search_id, bool) or not isinstance(search_id, int) or search_id < 1:
            raise ValueError("search_id must be a positive integer")
        self.start()
        now = timestamp(self._now())
        occurrence_key = f"manual:{uuid.uuid4().hex}"
        job_id: int | None = None
        conn = self._connect()
        try:
            with transaction(conn):
                row = conn.execute(
                    "SELECT * FROM periodic_search WHERE id = ?", (search_id,)
                ).fetchone()
                if row is None:
                    raise ValueError(f"saved search {search_id} not found")
                if not self._schedule_matches_adapter(row):
                    raise ValueError("saved search provenance does not match this configured adapter")
                queued, active = self._queue_depths(conn, "saved-search-scheduler")
                self._check_schedule_capacity(queued, active)
                job_id = self._queue_schedule_occurrence(
                    conn,
                    row,
                    scheduled_for=now,
                    occurrence_key=occurrence_key,
                    trigger="manual",
                    created_at=now,
                )
        finally:
            conn.close()
        assert job_id is not None
        with self._cond:
            self._pending.append((job_id, threading.Event()))
            self._cond.notify()
        return EnqueuedJob(job_id, QUEUED)

    def dispatch_due_schedules(self, *, now: datetime | None = None) -> list[int]:
        """Atomically enqueue a bounded batch of due occurrences (also testable with fake time).

        Missed intervals are coalesced into one run; next_run_at advances to the
        first future interval instead of flooding the queue after an outage.
        """
        current = self._now(now)
        current_text = timestamp(current)
        dispatched: list[int] = []
        conn = self._connect()
        try:
            with transaction(conn):
                due_rows = conn.execute(
                    "SELECT * FROM periodic_search WHERE enabled = 1 AND source_kind = ? "
                    "AND next_run_at <= ? ORDER BY next_run_at, id LIMIT ?",
                    (self.provenance.kind, current_text, MAX_SAVED_SEARCHES),
                ).fetchall()
                for row in due_rows:
                    if not self._schedule_matches_adapter(row):
                        continue
                    if len(dispatched) >= MAX_SCHEDULED_PER_POLL:
                        break
                    queued, active = self._queue_depths(conn, "saved-search-scheduler")
                    try:
                        self._check_schedule_capacity(queued, active)
                    except JobQueueFull:
                        break
                    scheduled_for = str(row["next_run_at"])
                    occurrence_key = f"scheduled:{scheduled_for}"
                    exists = conn.execute(
                        "SELECT 1 FROM periodic_search_run WHERE search_id = ? AND occurrence_key = ?",
                        (row["id"], occurrence_key),
                    ).fetchone()
                    if exists is None:
                        job_id = self._queue_schedule_occurrence(
                            conn,
                            row,
                            scheduled_for=scheduled_for,
                            occurrence_key=occurrence_key,
                            trigger="scheduled",
                            created_at=current_text,
                        )
                        dispatched.append(job_id)
                    interval = int(row["interval_seconds"])
                    missed_intervals = max(
                        1,
                        int((current - parse_timestamp(scheduled_for)).total_seconds() // interval) + 1,
                    )
                    next_run = timestamp(
                        parse_timestamp(scheduled_for) + timedelta(seconds=missed_intervals * interval)
                    )
                    conn.execute(
                        "UPDATE periodic_search SET next_run_at = ?, updated_at = ? WHERE id = ?",
                        (next_run, current_text, row["id"]),
                    )
        finally:
            conn.close()
        if dispatched:
            with self._cond:
                self._pending.extend((job_id, threading.Event()) for job_id in dispatched)
                self._cond.notify_all()
        return dispatched

    def _schedule_matches_adapter(self, schedule: sqlite3.Row | dict[str, Any]) -> bool:
        if isinstance(schedule, sqlite3.Row):
            source = schedule["source_kind"]
            provenance = json.loads(schedule["provenance_json"] or "{}")
        else:
            source = schedule.get("source")
            provenance = schedule.get("provenance", {})
        return source == self.provenance.kind and provenance == self.provenance.as_dict()

    def _now(self, value: datetime | None = None) -> datetime:
        current = value if value is not None else self.now_provider()
        if current.tzinfo is None:
            raise ValueError("clock must return a timezone-aware datetime")
        return current.astimezone(UTC)

    def _check_schedule_capacity(self, queued: int, active: int) -> None:
        if active >= self.max_jobs_per_submitter:
            raise JobQueueFull(
                f"saved-search scheduler already has {active} active jobs "
                f"(limit {self.max_jobs_per_submitter})"
            )
        if queued >= self.max_queue:
            raise JobQueueFull(
                f"queue is full ({queued}/{self.max_queue} queued jobs); due schedule remains pending"
            )

    def _queue_schedule_occurrence(
        self,
        conn: sqlite3.Connection,
        schedule: sqlite3.Row,
        *,
        scheduled_for: str,
        occurrence_key: str,
        trigger: str,
        created_at: str,
    ) -> int:
        kind = self.provenance.kind
        meta = {
            "execution": "background",
            "submitter": "saved-search-scheduler",
            "job_timeout_seconds": self.job_timeout,
            "source": kind,
            PROVENANCE_META_KEY: self.provenance.as_dict(),
            "adapter_note": provenance_note(kind, self.provenance.strategy),
            "saved_search": {
                "search_id": int(schedule["id"]),
                "trigger": trigger,
                "scheduled_for": scheduled_for,
                "interval_seconds": int(schedule["interval_seconds"]),
            },
        }
        cur = conn.execute(
            "INSERT INTO collection_run(source, query, profile, status, started_at, queued_at, meta_json) "
            "VALUES (?, ?, ?, 'queued', ?, ?, ?)",
            (
                kind,
                schedule["query"],
                schedule["profile"],
                created_at,
                created_at,
                json.dumps(meta, ensure_ascii=False),
            ),
        )
        if cur.lastrowid is None:  # pragma: no cover - SQLite always yields an id
            raise RuntimeError("failed to allocate scheduled job id")
        job_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO periodic_search_run("
            "search_id, scheduled_for, occurrence_key, trigger, run_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (schedule["id"], scheduled_for, occurrence_key, trigger, job_id, created_at),
        )
        return job_id

    # ------------------------------------------------------------- public
    def enqueue(
        self,
        *,
        query: str,
        profile: str = "quick",
        source: str | None = None,
        submitter: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> EnqueuedJob:
        """Create a ``queued`` run row and wake a worker. Returns immediately.

        ``source`` is the persisted ``collection_run.source``. It is no longer
        defaulted: pass it only to override the adapter's own provenance, and a
        mismatching override is rejected (see :meth:`_resolve_source`).
        """
        if not query or not query.strip():
            raise ValueError("query must be a non-empty string")
        if profile not in SEARCH_PROFILES:
            raise ValueError(f"profile must be one of {sorted(SEARCH_PROFILES)}")
        kind = self._resolve_source(source)
        run_provenance = self.provenance
        if self.provenance.kind == UNKNOWN and source is not None:
            # Backwards compatibility for surfaces that explicitly select a
            # provenance kind for a custom adapter. The stored strategy stays
            # explicit instead of pretending the adapter itself was identified.
            run_provenance = AdapterProvenance(
                kind=kind, strategy="explicit_surface_selection", adapter_name=self.provenance.adapter_name
            )
        self.start()
        conn = self._connect()
        try:
            job_meta = {
                "execution": "background",
                "submitter": submitter,
                "job_timeout_seconds": self.job_timeout,
                "source": kind,
                PROVENANCE_META_KEY: run_provenance.as_dict(),
                "adapter_note": provenance_note(kind, run_provenance.strategy),
            }
            job_meta.update(meta or {})
            # Callers may add arbitrary details, but cannot overwrite the
            # adapter-derived source, provenance, or matching caveat.
            job_meta["source"] = kind
            job_meta[PROVENANCE_META_KEY] = run_provenance.as_dict()
            job_meta["adapter_note"] = provenance_note(kind, run_provenance.strategy)
            snap = utcnow()
            with transaction(conn):
                queued, submitter_active = self._queue_depths(conn, submitter)
                if submitter is not None and submitter_active >= self.max_jobs_per_submitter:
                    raise JobQueueFull(
                        f"submitter {submitter!r} already has {submitter_active} active jobs "
                        f"(limit {self.max_jobs_per_submitter})"
                    )
                if queued >= self.max_queue:
                    raise JobQueueFull(
                        f"queue is full ({queued}/{self.max_queue} queued jobs); retry when a job finishes"
                    )
                cur = conn.execute(
                    "INSERT INTO collection_run(source, query, profile, status, started_at, queued_at, "
                    "meta_json) VALUES (?, ?, ?, 'queued', ?, ?, ?)",
                    (kind, query.strip(), profile, snap, snap, json.dumps(job_meta, ensure_ascii=False)),
                )
                if cur.lastrowid is None:  # pragma: no cover - sqlite always returns a rowid here
                    raise RuntimeError("failed to allocate a job id")
                job_id = int(cur.lastrowid)
        finally:
            conn.close()
        with self._cond:
            self._pending.append((job_id, threading.Event()))
            self._cond.notify()
        return EnqueuedJob(job_id, QUEUED)

    def _resolve_source(self, source: str | None) -> str:
        """Return the provenance kind to persist, rejecting a mismatched override.

        The adapter is the authority. An override is allowed only when it names a
        provenance kind and either matches the adapter or the adapter is
        ``unknown`` (an unregistered injected adapter being run deliberately).
        Naming ``fixture`` for a live adapter is a hard error, and vice versa,
        because that is exactly the misattribution this guard exists to stop.
        """
        if source is None:
            return self.provenance.kind
        if source not in PROVENANCE_KINDS:
            raise ValueError(f"source must be one of {sorted(PROVENANCE_KINDS)}")
        if self.provenance.kind not in (UNKNOWN, source):
            raise ValueError(
                f"source={source!r} contradicts the configured {self.provenance.kind!r} adapter "
                f"{self.provenance.adapter_name!r}; the adapter decides provenance"
            )
        return source

    def _queue_depths(self, conn: sqlite3.Connection, submitter: str | None) -> tuple[int, int]:
        queued = int(
            conn.execute("SELECT COUNT(*) FROM collection_run WHERE status = 'queued'").fetchone()[0]
        )
        submitter_active = 0
        if submitter is not None:
            for row in conn.execute(
                "SELECT meta_json FROM collection_run WHERE status IN ('queued','running','cancelling')"
            ).fetchall():
                if json.loads(row["meta_json"] or "{}").get("submitter") == submitter:
                    submitter_active += 1
        return queued, submitter_active

    def status(self, job_id: int) -> dict[str, Any]:
        """Snapshot: persisted status plus runner progress for this job."""
        conn = self._connect()
        try:
            run = Repository(conn).get_run(job_id)
            if run is None:
                raise UnknownJob(f"job {job_id} not found")
            active = self._is_dispatched(job_id)
            # Persisted provenance wins for a job this runner may not have
            # started (e.g. re-read after restart); the live runner is a fallback
            # only for rows written before provenance was recorded.
            stored = run["meta"].get(PROVENANCE_META_KEY)
            provenance = (
                stored
                if isinstance(stored, dict) and stored.get("kind")
                else self.provenance.as_dict()
            )
            kind = str(provenance.get("kind") or UNKNOWN)
            return {
                "job_id": job_id,
                "status": run["status"],
                "terminal": run["status"] in TERMINAL_STATUSES,
                "source": run["source"],
                "provenance": provenance,
                "note": provenance_note(kind, str(provenance.get("strategy") or "unspecified")),
                "dispatched_to_this_runner": active,
                "worker_id": run["worker_id"],
                "pages_fetched": run["pages_fetched"],
                "progress": {
                    "batches_seen": run["meta"].get("batches_seen", 0),
                    "batches_committed": run["meta"].get("batches_committed", 0),
                },
                "error": run["error"],
                "queued_at": run["queued_at"],
                "started_at": run["started_at"],
                "finished_at": run["finished_at"],
                "heartbeat_at": run["heartbeat_at"],
                "execution": "background",
                "limits": {"job_timeout_seconds": self.job_timeout, "max_concurrency": self.max_concurrency},
            }
        finally:
            conn.close()

    def cancel(self, job_id: int) -> dict[str, Any]:
        conn = self._connect()
        try:
            return cancel_job(conn, job_id)
        finally:
            conn.close()

    def shutdown(self, *, drain: bool = True, timeout: float = 10.0) -> None:
        """Cancel unfinished jobs and stop workers (used on server shutdown)."""
        # Stop the producer before cancelling its current queue snapshot, so a
        # scheduler tick cannot enqueue fresh work after shutdown begins.
        self._scheduler_stop.set()
        if self._schedule_thread is not None:
            self._schedule_thread.join(timeout=timeout)
            self._schedule_thread = None
        conn = self._connect()
        try:
            for row in conn.execute(
                "SELECT id FROM collection_run WHERE status IN ('queued','running')"
            ).fetchall():
                cancel_job(conn, int(row["id"]))
        finally:
            conn.close()
        when = None
        if drain:
            self.wait_idle(timeout=timeout)
            when = timeout
        self.stop(timeout=when if when is not None else 5.0)

    # ------------------------------------------------------------- worker
    def _is_dispatched(self, job_id: int) -> bool:
        with self._cond:
            return job_id in self._running or any(jid == job_id for jid, _ in self._pending)

    def _execute(self, job_id: int, cancel_event: threading.Event) -> None:
        conn = self._connect()
        try:
            if not claim_job(conn, job_id, self.worker_id):
                return  # cancelled while queued, or claimed by another runner
            if cancel_event.is_set():
                self._finalize(conn, job_id, "cancelled", error="cancelled before collection started")
                return

            started = utcnow()
            query = self._query(conn, job_id)
            profile = self._profile(conn, job_id)
            outcome_holder: dict[str, Any] = {}

            def work() -> None:
                job_conn = self._connect()
                try:
                    outcome_holder["outcome"] = run_job(
                        job_conn,
                        self.adapter_factory(),
                        query=query,
                        profile=profile,
                        run_id=job_id,
                        cancelled=lambda: not owns_job(job_conn, job_id, self.worker_id),
                    )
                except Exception as exc:  # noqa: BLE001 - report worker/factory failures
                    outcome_holder["error"] = f"{type(exc).__name__}: {exc}"
                finally:
                    job_conn.close()

            thread = threading.Thread(target=work, name=f"job-{job_id}", daemon=True)
            thread.start()
            deadline = time.monotonic() + self.job_timeout
            while thread.is_alive():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                thread.join(timeout=min(self.poll_interval, remaining))
                if thread.is_alive():
                    heartbeat(conn, job_id, self.worker_id)

            if thread.is_alive():
                # Python cannot terminate a blocked adapter thread. Persist a
                # timeout now, revoke ownership, then keep this worker slot
                # occupied until the thread exits. That bounds stuck threads to
                # max_concurrency rather than spawning replacements forever.
                self._fail_or_cancel(
                    conn,
                    job_id,
                    error=f"timed out after {self.job_timeout:g}s",
                    extra_meta={"timeout_seconds": self.job_timeout, "started_at": started},
                )
                thread.join()
                return

            if "error" in outcome_holder:
                self._fail_or_cancel(conn, job_id, error=outcome_holder["error"])
                return
            outcome: JobOutcome = outcome_holder["outcome"]
            row = conn.execute(
                "SELECT status, worker_id FROM collection_run WHERE id = ?", (job_id,)
            ).fetchone()
            if row is not None and row["status"] == "cancelling":
                self._finalize(
                    conn,
                    job_id,
                    "cancelled",
                    error=outcome.error or "cancelled by request",
                    keep_outcome=outcome,
                )
            elif row is not None and row["worker_id"] == self.worker_id:
                # run_job has already persisted its outcome. Release the worker
                # token without changing terminal status or losing its metadata.
                self._mark_success(conn, job_id, outcome)
        except Exception as exc:  # noqa: BLE001 - a broken job must not kill the worker
            self._fail_or_cancel(conn, job_id, error=f"{type(exc).__name__}: {exc}")
        finally:
            conn.close()

    def _query(self, conn: sqlite3.Connection, job_id: int) -> str:
        return str(conn.execute("SELECT query FROM collection_run WHERE id = ?", (job_id,)).fetchone()[0])

    def _profile(self, conn: sqlite3.Connection, job_id: int) -> str:
        return str(conn.execute("SELECT profile FROM collection_run WHERE id = ?", (job_id,)).fetchone()[0])

    def _mark_success(self, conn: sqlite3.Connection, job_id: int, outcome: JobOutcome) -> None:
        run = Repository(conn).get_run(job_id) or {}
        meta = dict(run.get("meta") or {})
        # Provenance keys written at enqueue are carried over untouched: the
        # worker must not be able to relabel what the adapter really was.
        meta.update(
            {
                "batches": run.get("meta", {}).get("batches", 0),
                "stats": outcome.stats.as_dict(),
                "execution": "background",
                "worker_id": self.worker_id,
            }
        )
        meta.setdefault(PROVENANCE_META_KEY, self.provenance.as_dict())
        meta.setdefault(
            "adapter_note",
            provenance_note(
                str(meta[PROVENANCE_META_KEY].get("kind", UNKNOWN)),
                str(meta[PROVENANCE_META_KEY].get("strategy") or "unspecified"),
            ),
        )
        with transaction(conn):
            conn.execute(
                "UPDATE collection_run SET status = ?, finished_at = ?, worker_id = NULL, heartbeat_at = ?, "
                "error = ?, meta_json = ? WHERE id = ? AND worker_id = ?",
                (
                    outcome.status,
                    utcnow(),
                    utcnow(),
                    outcome.error,
                    json.dumps(meta, ensure_ascii=False),
                    job_id,
                    self.worker_id,
                ),
            )

    def _fail_or_cancel(
        self,
        conn: sqlite3.Connection,
        job_id: int,
        *,
        error: str,
        extra_meta: dict[str, Any] | None = None,
    ) -> None:
        """Fail only while owned; a concurrent cancellation takes precedence."""
        finalized = self._finalize(
            conn, job_id, "failed", error=error, extra_meta=extra_meta
        )
        if not finalized:
            self._finalize(conn, job_id, "cancelled", error="cancelled by request")

    def _finalize(
        self,
        conn: sqlite3.Connection,
        job_id: int,
        status: str,
        *,
        error: str,
        extra_meta: dict[str, Any] | None = None,
        keep_outcome: JobOutcome | None = None,
    ) -> bool:
        """Atomically finalize an owned job without overwriting terminal state."""
        if status not in {"cancelled", "failed"}:
            raise ValueError(f"unexpected finalize status: {status}")
        with transaction(conn):
            row = conn.execute(
                "SELECT status, worker_id, meta_json, pages_fetched FROM collection_run WHERE id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                return False
            if status == "failed":
                allowed = row["status"] == "running" and row["worker_id"] == self.worker_id
            else:
                allowed = (
                    row["status"] in {"running", "cancelling"}
                    and row["worker_id"] in {self.worker_id, None}
                )
            if not allowed:
                return False

            meta = json.loads(row["meta_json"] or "{}")
            meta.update({"execution": "background", "finalized_by": self.worker_id})
            pages = int(row["pages_fetched"])
            if keep_outcome is not None:
                meta["stats"] = keep_outcome.stats.as_dict()
                pages = keep_outcome.pages_fetched
            meta.update(extra_meta or {})
            cur = conn.execute(
                "UPDATE collection_run SET status = ?, finished_at = ?, pages_fetched = ?, "
                "error = ?, meta_json = ?, worker_id = NULL WHERE id = ?",
                (
                    status,
                    utcnow(),
                    pages,
                    error,
                    json.dumps(meta, ensure_ascii=False),
                    job_id,
                ),
            )
            return cur.rowcount == 1


__all__ = [
    "ALL_STATUSES",
    "BatchCheckpoint",
    "EnqueuedJob",
    "EXECUTION_NOTE",
    "JobCancelled",
    "JobQueueFull",
    "JobRunner",
    "LIVE_EXECUTION_NOTE",
    "QUEUED",
    "RUNNING",
    "TERMINAL_STATUSES",
    "FIXTURE",
    "LIVE",
    "UNKNOWN",
    "UnknownJob",
    "cancel_job",
    "claim_job",
    "heartbeat",
    "owns_job",
]
