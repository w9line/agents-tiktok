"""Persistence layer: transactional upserts, deduplication and evidence links.

Deduplication rules
-------------------
* ``video``       unique on ``(source, source_id)``
* ``comment``     unique on ``(video_id, source_id)``
* ``evidence``    unique on ``(object_type, object_id, run_id)`` so re-running
                  the same job does not multiply citations

An upsert that finds an existing row updates it **only when the content hash
changed**, and reports whether it inserted, updated or skipped. This keeps
re-observations cheap and makes ingestion idempotent.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .db import transaction
from .models import (
    CLAIM_TYPES,
    CollectionBatch,
    CommentRecord,
    FindingRecord,
    VideoRecord,
    VideoWithComments,
)


def utcnow() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass(frozen=True)
class UpsertResult:
    object_id: int
    action: str  # "inserted" | "updated" | "unchanged"


@dataclass(frozen=True)
class IngestStats:
    videos_inserted: int = 0
    videos_updated: int = 0
    videos_unchanged: int = 0
    comments_inserted: int = 0
    comments_updated: int = 0
    comments_unchanged: int = 0
    evidence_created: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "videos_inserted": self.videos_inserted,
            "videos_updated": self.videos_updated,
            "videos_unchanged": self.videos_unchanged,
            "comments_inserted": self.comments_inserted,
            "comments_updated": self.comments_updated,
            "comments_unchanged": self.comments_unchanged,
            "evidence_created": self.evidence_created,
        }


class Repository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    # ------------------------------------------------------------------ runs
    def start_run(self, source: str, query: str, profile: str, meta: dict[str, Any] | None = None) -> int:
        with transaction(self.conn):
            cur = self.conn.execute(
                "INSERT INTO collection_run(source, query, profile, status, started_at, meta_json) "
                "VALUES (?, ?, ?, 'running', ?, ?)",
                (source, query, profile, utcnow(), json.dumps(meta or {}, ensure_ascii=False)),
            )
            return int(cur.lastrowid)

    def finish_run(
        self,
        run_id: int,
        status: str,
        *,
        pages_fetched: int = 0,
        error: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        if status not in ("succeeded", "failed", "partial", "cancelled"):
            raise ValueError(f"invalid terminal status: {status}")
        existing = self.conn.execute(
            "SELECT meta_json, status FROM collection_run WHERE id = ?", (run_id,)
        ).fetchone()
        if existing and existing["status"] in ("succeeded", "failed", "partial", "cancelled"):
            return  # A timed-out late worker must not overwrite its terminal row.
        merged_meta = json.loads(existing["meta_json"] or "{}") if existing else {}
        if meta is not None:
            merged_meta.update(meta)
        merged_meta["pages_fetched"] = pages_fetched
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE collection_run SET status = ?, finished_at = ?, pages_fetched = ?, error = ?, "
                "meta_json = ? WHERE id = ? AND status = 'running'",
                (status, utcnow(), pages_fetched, error, json.dumps(merged_meta, ensure_ascii=False), run_id),
            )

    def update_progress(self, run_id: int, *, pages_fetched: int, meta: dict[str, Any]) -> None:
        """Persist bounded progress metadata without replacing the run's setup meta."""
        row = self.conn.execute("SELECT meta_json FROM collection_run WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return
        merged = json.loads(row["meta_json"] or "{}")
        merged.update(meta)
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE collection_run SET pages_fetched = ?, heartbeat_at = ?, meta_json = ? "
                "WHERE id = ? AND status = 'running'",
                (pages_fetched, utcnow(), json.dumps(merged, ensure_ascii=False), run_id),
            )

    def reopen_run(self, run_id: int) -> None:
        """Explicitly reopen a resumable partial/failed run without losing its checkpoint."""
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT status, meta_json FROM collection_run WHERE id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"run {run_id} not found")
            if row["status"] not in {"partial", "failed", "cancelled"}:
                raise ValueError("only partial, failed, or cancelled runs can be resumed explicitly")
            metadata = json.loads(row["meta_json"] or "{}")
            if metadata.get("timeout_seconds") is not None:
                raise ValueError(
                    "timed-out jobs cannot be resumed while their source call may still be running"
                )
            checkpoint = metadata.get("scale_checkpoint")
            if not isinstance(checkpoint, dict) or checkpoint.get("phase") == "done":
                raise ValueError("run has no unfinished scale checkpoint")
            self.conn.execute(
                "UPDATE collection_run SET status = 'running', finished_at = NULL, error = NULL, "
                "heartbeat_at = ? WHERE id = ?",
                (utcnow(), run_id),
            )

    def get_run(self, run_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM collection_run WHERE id = ?", (run_id,)).fetchone()
        return _run_to_dict(row) if row else None

    def list_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM collection_run ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [_run_to_dict(r) for r in rows]

    # --------------------------------------------------------------- upserts
    def upsert_video(self, video: VideoRecord) -> UpsertResult:
        now = utcnow()
        digest = video.hash()
        raw_json = json.dumps(video.raw, ensure_ascii=False, sort_keys=True, default=str)
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT id, content_hash FROM video WHERE source = ? AND source_id = ?",
                (video.source, video.source_id),
            ).fetchone()
            if row is None:
                cur = self.conn.execute(
                    "INSERT INTO video(source, source_id, url, author, description, published_at, "
                    "first_seen_at, raw_json, content_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        video.source,
                        video.source_id,
                        video.url,
                        video.author,
                        video.description,
                        video.published_at,
                        now,
                        raw_json,
                        digest,
                    ),
                )
                return UpsertResult(int(cur.lastrowid), "inserted")
            if row["content_hash"] == digest:
                return UpsertResult(int(row["id"]), "unchanged")
            self.conn.execute(
                "UPDATE video SET url = ?, author = ?, description = ?, published_at = ?, raw_json = ?, "
                "content_hash = ? WHERE id = ?",
                (video.url, video.author, video.description, video.published_at, raw_json, digest, row["id"]),
            )
            return UpsertResult(int(row["id"]), "updated")

    def upsert_comment(self, video_id: int, comment: CommentRecord) -> UpsertResult:
        now = utcnow()
        digest = comment.hash()
        raw_json = json.dumps(comment.raw, ensure_ascii=False, sort_keys=True, default=str)
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT id, content_hash FROM comment WHERE video_id = ? AND source_id = ?",
                (video_id, comment.source_id),
            ).fetchone()
            if row is None:
                cur = self.conn.execute(
                    "INSERT INTO comment(video_id, source_id, parent_source_id, author, text, like_count, "
                    "published_at, first_seen_at, raw_json, content_hash) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        video_id,
                        comment.source_id,
                        comment.parent_source_id,
                        comment.author,
                        comment.text,
                        comment.like_count,
                        comment.published_at,
                        now,
                        raw_json,
                        digest,
                    ),
                )
                return UpsertResult(int(cur.lastrowid), "inserted")
            if row["content_hash"] == digest:
                # like_count is volatile; refresh it without touching the hash.
                self.conn.execute(
                    "UPDATE comment SET like_count = ? WHERE id = ?", (comment.like_count, row["id"])
                )
                return UpsertResult(int(row["id"]), "unchanged")
            self.conn.execute(
                "UPDATE comment SET parent_source_id = ?, author = ?, text = ?, like_count = ?, "
                "published_at = ?, raw_json = ?, content_hash = ? WHERE id = ?",
                (
                    comment.parent_source_id,
                    comment.author,
                    comment.text,
                    comment.like_count,
                    comment.published_at,
                    raw_json,
                    digest,
                    row["id"],
                ),
            )
            return UpsertResult(int(row["id"]), "updated")

    # -------------------------------------------------------------- evidence
    def add_evidence(
        self,
        *,
        run_id: int,
        object_type: str,
        object_id: int,
        source: str,
        source_url: str,
        quote: str | None = None,
        locator: str | None = None,
    ) -> int | None:
        """Attach an evidence row; returns None when the link already existed."""
        if object_type not in ("video", "comment"):
            raise ValueError(f"invalid object_type: {object_type}")
        with transaction(self.conn):
            cur = self.conn.execute(
                "INSERT INTO evidence(run_id, object_type, object_id, source, source_url, quote, locator, "
                "captured_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(object_type, object_id, run_id) DO NOTHING",
                (run_id, object_type, object_id, source, source_url, quote, locator, utcnow()),
            )
            return int(cur.lastrowid) if cur.rowcount else None

    def evidence_for(self, object_type: str, object_id: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM evidence WHERE object_type = ? AND object_id = ? ORDER BY id",
            (object_type, object_id),
        ).fetchall()
        return [dict(r) for r in rows]

    def comment_analysis_targets(
        self, run_id: int, source: str, video_source_id: str
    ) -> dict[str, dict[str, int]]:
        """Return this run's stored comment IDs and exact evidence IDs for one video."""
        rows = self.conn.execute(
            "SELECT c.source_id, c.id AS comment_id, e.id AS evidence_id "
            "FROM comment c JOIN video v ON v.id = c.video_id "
            "JOIN evidence e ON e.object_type = 'comment' AND e.object_id = c.id AND e.run_id = ? "
            "WHERE v.source = ? AND v.source_id = ? ORDER BY c.id",
            (run_id, source, video_source_id),
        ).fetchall()
        return {
            str(row["source_id"]): {
                "comment_id": int(row["comment_id"]),
                "source_evidence_id": int(row["evidence_id"]),
            }
            for row in rows
        }

    def add_comment_analysis(
        self,
        *,
        run_id: int,
        comment_id: int,
        source_evidence_id: int,
        provider: str,
        model: str,
        prompt_version: str,
        status: str,
        decision: str | None,
        score: float | None,
        confidence: float | None,
        rationale: str | None,
        evidence_quote: str | None,
        raw_input: dict[str, Any],
        raw_response: dict[str, Any] | None,
        error: str | None,
    ) -> None:
        """Persist one advisory annotation linked to the exact collected comment evidence."""
        if status not in {"analyzed", "error"}:
            raise ValueError(f"invalid analysis status: {status}")
        if status == "analyzed" and decision not in {
            "relevant",
            "not_relevant",
            "insufficient_context",
        }:
            raise ValueError("analyzed comment requires a supported decision")
        if status == "error" and decision is not None:
            raise ValueError("failed analysis cannot carry a decision")
        linked = self.conn.execute(
            "SELECT 1 FROM evidence WHERE id = ? AND run_id = ? AND object_type = 'comment' "
            "AND object_id = ?",
            (source_evidence_id, run_id, comment_id),
        ).fetchone()
        if linked is None:
            raise ValueError("analysis source evidence must cite this comment in this run")
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO comment_analysis("
                "run_id, comment_id, source_evidence_id, provider, model, prompt_version, status, "
                "decision, score, confidence, rationale, evidence_quote, raw_input_json, raw_response_json, "
                "error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id, comment_id, provider, model, prompt_version) DO UPDATE SET "
                "source_evidence_id = excluded.source_evidence_id, status = excluded.status, "
                "decision = excluded.decision, score = excluded.score, confidence = excluded.confidence, "
                "rationale = excluded.rationale, evidence_quote = excluded.evidence_quote, "
                "raw_input_json = excluded.raw_input_json, raw_response_json = excluded.raw_response_json, "
                "error = excluded.error, created_at = excluded.created_at",
                (
                    run_id,
                    comment_id,
                    source_evidence_id,
                    provider,
                    model,
                    prompt_version,
                    status,
                    decision,
                    score,
                    confidence,
                    rationale,
                    evidence_quote,
                    json.dumps(raw_input, ensure_ascii=False, sort_keys=True, default=str),
                    json.dumps(raw_response, ensure_ascii=False, sort_keys=True, default=str)
                    if raw_response is not None
                    else None,
                    error,
                    utcnow(),
                ),
            )

    def comment_analyses_for_run(self, run_id: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM comment_analysis WHERE run_id = ? ORDER BY comment_id, id", (run_id,)
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["raw_input"] = json.loads(item.pop("raw_input_json"))
            raw_response = item.pop("raw_response_json")
            item["raw_response"] = json.loads(raw_response) if raw_response is not None else None
            result.append(item)
        return result

    # --------------------------------------------------------------- ingest
    def ingest_batch(self, run_id: int, batch: CollectionBatch) -> IngestStats:
        """Persist one collector batch atomically.

        Either every video, comment and evidence row in the batch lands, or the
        transaction rolls back and the exception propagates unchanged.
        """
        counters = {
            "videos_inserted": 0,
            "videos_updated": 0,
            "videos_unchanged": 0,
            "comments_inserted": 0,
            "comments_updated": 0,
            "comments_unchanged": 0,
            "evidence_created": 0,
        }
        with transaction(self.conn):
            for item in batch.videos:
                self._ingest_video(run_id, item, counters)
        return IngestStats(**counters)

    def _ingest_video(self, run_id: int, item: VideoWithComments, counters: dict[str, int]) -> None:
        video = item.video
        res = self.upsert_video(video)
        counters[f"videos_{res.action}"] += 1
        if (
            self.add_evidence(
                run_id=run_id,
                object_type="video",
                object_id=res.object_id,
                source=video.source,
                source_url=video.url,
                quote=video.description,
                locator=f"video:{video.source_id}",
            )
            is not None
        ):
            counters["evidence_created"] += 1

        for comment in item.comments:
            cres = self.upsert_comment(res.object_id, comment)
            counters[f"comments_{cres.action}"] += 1
            if (
                self.add_evidence(
                    run_id=run_id,
                    object_type="comment",
                    object_id=cres.object_id,
                    source=video.source,
                    source_url=video.url,
                    quote=comment.text,
                    locator=f"comment:{comment.source_id}",
                )
                is not None
            ):
                counters["evidence_created"] += 1

    # -------------------------------------------------------------- findings
    def add_finding(self, run_id: int | None, finding: FindingRecord) -> int:
        if finding.claim_type not in CLAIM_TYPES:
            raise ValueError(f"invalid claim_type: {finding.claim_type}")
        if not finding.evidence_ids:
            raise ValueError("a finding must cite at least one evidence id")
        with transaction(self.conn):
            placeholders = ",".join("?" for _ in finding.evidence_ids)
            found = self.conn.execute(
                f"SELECT id FROM evidence WHERE id IN ({placeholders})", finding.evidence_ids
            ).fetchall()
            if len(found) != len(set(finding.evidence_ids)):
                raise ValueError("finding references unknown evidence id")
            cur = self.conn.execute(
                "INSERT INTO finding(run_id, topic, statement, claim_type, confidence, "
                "created_at, meta_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    finding.topic,
                    finding.statement,
                    finding.claim_type,
                    finding.confidence,
                    utcnow(),
                    json.dumps(finding.meta, ensure_ascii=False),
                ),
            )
            finding_id = int(cur.lastrowid)
            self.conn.executemany(
                "INSERT INTO finding_evidence(finding_id, evidence_id) VALUES (?, ?)",
                [(finding_id, eid) for eid in finding.evidence_ids],
            )
            return finding_id

    def list_findings(self, topic: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if topic is None:
            rows = self.conn.execute("SELECT * FROM finding ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM finding WHERE topic = ? ORDER BY id DESC LIMIT ?", (topic, limit)
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["evidence"] = [
                dict(e)
                for e in self.conn.execute(
                    "SELECT e.* FROM evidence e JOIN finding_evidence fe ON fe.evidence_id = e.id "
                    "WHERE fe.finding_id = ? ORDER BY e.id",
                    (r["id"],),
                ).fetchall()
            ]
            out.append(d)
        return out

    # ---------------------------------------------------------------- reads
    def get_video(self, video_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM video WHERE id = ?", (video_id,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["evidence"] = self.evidence_for("video", video_id)
        return d

    def list_comments(self, video_id: int, limit: int = 500) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM comment WHERE video_id = ? ORDER BY id LIMIT ?", (video_id, limit)
        ).fetchall()
        return [dict(r) for r in rows]

    def search_comments(self, needle: str, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT c.*, v.source AS video_source, v.source_id AS video_source_id, v.url AS video_url "
            "FROM comment c JOIN video v ON v.id = c.video_id "
            "WHERE c.text LIKE ? ORDER BY c.id LIMIT ?",
            (f"%{needle}%", limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def counts(self) -> dict[str, int]:
        return {
            table: int(self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in ("collection_run", "video", "comment", "evidence", "finding")
        }


def _run_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["meta"] = json.loads(d.pop("meta_json") or "{}")
    return d


def iter_batches(items: Iterable[VideoWithComments]) -> Iterable[CollectionBatch]:
    """Convenience helper for fixture-driven ingestion in tests."""
    for item in items:
        yield CollectionBatch(videos=(item,), pages_fetched=1)
