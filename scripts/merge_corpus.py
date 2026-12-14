#!/usr/bin/env python3
"""Offline, idempotent merge of a collection SQLite DB into an existing corpus.

The source is opened in SQLite read-only mode. The target path is always
explicit; this command never selects or discovers a live/public corpus by
itself. Re-running with the same ``--source-key`` preserves run/evidence
identity and does not duplicate records.

    python scripts/merge_corpus.py --source-db backfill.sqlite3 --db corpus.sqlite3
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

_SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src"
if _SOURCE_ROOT.is_dir() and str(_SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(_SOURCE_ROOT))

from agents_tiktok.db import connect, transaction  # noqa: E402

MERGE_TABLES = (
    "collection_run",
    "video",
    "comment",
    "evidence",
    "comment_analysis",
    "finding",
    "finding_evidence",
)
REQUIRED_COLUMNS: dict[str, set[str]] = {
    "collection_run": {
        "id", "source", "query", "profile", "status", "started_at", "finished_at",
        "pages_fetched", "error", "meta_json", "worker_id", "queued_at", "heartbeat_at",
    },
    "video": {
        "id", "source", "source_id", "url", "author", "description", "published_at",
        "first_seen_at", "raw_json", "content_hash",
    },
    "comment": {
        "id", "video_id", "source_id", "parent_source_id", "author", "text", "like_count",
        "published_at", "first_seen_at", "raw_json", "content_hash",
    },
    "evidence": {
        "id", "run_id", "object_type", "object_id", "source", "source_url", "quote",
        "locator", "captured_at",
    },
    "comment_analysis": {
        "id", "run_id", "comment_id", "source_evidence_id", "provider", "model",
        "prompt_version", "status", "decision", "score", "confidence", "rationale",
        "evidence_quote", "raw_input_json", "raw_response_json", "error", "created_at",
    },
    "finding": {
        "id", "run_id", "topic", "statement", "claim_type", "confidence", "created_at", "meta_json",
    },
    "finding_evidence": {"finding_id", "evidence_id"},
}

MERGE_LEDGER_SQL = """
CREATE TABLE IF NOT EXISTS corpus_merge_run_map (
    source_key TEXT NOT NULL,
    source_run_id INTEGER NOT NULL,
    target_run_id INTEGER NOT NULL REFERENCES collection_run(id) ON DELETE CASCADE,
    PRIMARY KEY (source_key, source_run_id)
);
CREATE TABLE IF NOT EXISTS corpus_merge_evidence_map (
    source_key TEXT NOT NULL,
    source_evidence_id INTEGER NOT NULL,
    target_evidence_id INTEGER NOT NULL REFERENCES evidence(id) ON DELETE CASCADE,
    PRIMARY KEY (source_key, source_evidence_id)
);
CREATE TABLE IF NOT EXISTS corpus_merge_finding_map (
    source_key TEXT NOT NULL,
    source_finding_id INTEGER NOT NULL,
    target_finding_id INTEGER NOT NULL REFERENCES finding(id) ON DELETE CASCADE,
    PRIMARY KEY (source_key, source_finding_id)
);
"""

RUN_COLUMNS = (
    "id", "source", "query", "profile", "status", "started_at", "finished_at",
    "pages_fetched", "error", "meta_json", "worker_id", "queued_at", "heartbeat_at",
)
VIDEO_COLUMNS = (
    "source", "source_id", "url", "author", "description", "published_at", "first_seen_at",
    "raw_json", "content_hash",
)
COMMENT_COLUMNS = (
    "video_id", "source_id", "parent_source_id", "author", "text", "like_count",
    "published_at", "first_seen_at", "raw_json", "content_hash",
)
EVIDENCE_COLUMNS = (
    "run_id", "object_type", "object_id", "source", "source_url", "quote", "locator", "captured_at",
)
ANALYSIS_COLUMNS = (
    "run_id", "comment_id", "source_evidence_id", "provider", "model", "prompt_version", "status",
    "decision", "score", "confidence", "rationale", "evidence_quote", "raw_input_json",
    "raw_response_json", "error", "created_at",
)
FINDING_COLUMNS = ("run_id", "topic", "statement", "claim_type", "confidence", "created_at", "meta_json")


def open_source_readonly(path: str | Path) -> sqlite3.Connection:
    """Open an existing source DB read-only, including WAL-backed data."""
    source_path = Path(path).expanduser().resolve(strict=True)
    if not source_path.is_file():
        raise ValueError(f"source database is not a file: {source_path}")
    conn = sqlite3.connect(f"{source_path.as_uri()}?mode=ro", uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }


def _validate_schema(conn: sqlite3.Connection, label: str) -> None:
    tables = _table_names(conn)
    for table, required in REQUIRED_COLUMNS.items():
        if table not in tables:
            raise ValueError(f"{label} database is missing required table {table!r}")
        columns = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        missing = sorted(required - columns)
        if missing:
            raise ValueError(f"{label} table {table!r} is missing columns: {', '.join(missing)}")


def _counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {
        table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        for table in MERGE_TABLES
    }


def _values(row: sqlite3.Row, columns: tuple[str, ...]) -> tuple[Any, ...]:
    return tuple(row[column] for column in columns)


def _insert_row(
    conn: sqlite3.Connection,
    table: str,
    columns: tuple[str, ...],
    values: tuple[Any, ...],
) -> int:
    placeholders = ", ".join("?" for _ in columns)
    names = ", ".join(columns)
    cursor = conn.execute(f"INSERT INTO {table} ({names}) VALUES ({placeholders})", values)
    return int(cursor.lastrowid)


def _copy_run(
    source_row: sqlite3.Row,
    target: sqlite3.Connection,
    source_key: str,
) -> int:
    source_id = int(source_row["id"])
    try:
        meta: Any = json.loads(source_row["meta_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        meta = {"source_meta_json": source_row["meta_json"]}
    if not isinstance(meta, dict):
        meta = {"source_meta": meta}
    meta["merged_from"] = {"source_key": source_key, "source_run_id": source_id}
    values = list(_values(source_row, RUN_COLUMNS))
    values[9] = json.dumps(meta, ensure_ascii=False, sort_keys=True, default=str)
    occupied = target.execute("SELECT 1 FROM collection_run WHERE id = ?", (source_id,)).fetchone()
    if occupied is None:
        names = ", ".join(RUN_COLUMNS)
        placeholders = ", ".join("?" for _ in RUN_COLUMNS)
        target.execute(
            f"INSERT INTO collection_run ({names}) VALUES ({placeholders})",
            tuple(values),
        )
        return source_id
    return _insert_row(target, "collection_run", RUN_COLUMNS[1:], tuple(values[1:]))


def _map_run(
    row: sqlite3.Row,
    target: sqlite3.Connection,
    source_key: str,
    run_map: dict[int, int],
    counts: dict[str, int],
) -> None:
    source_id = int(row["id"])
    existing = target.execute(
        "SELECT target_run_id FROM corpus_merge_run_map WHERE source_key = ? AND source_run_id = ?",
        (source_key, source_id),
    ).fetchone()
    if existing is not None:
        target_id = int(existing[0])
        if target.execute("SELECT 1 FROM collection_run WHERE id = ?", (target_id,)).fetchone() is None:
            raise RuntimeError(f"merge ledger points to missing target run {target_id}")
        counts["runs_unchanged"] += 1
    else:
        target_id = _copy_run(row, target, source_key)
        target.execute(
            "INSERT INTO corpus_merge_run_map(source_key, source_run_id, target_run_id) VALUES (?, ?, ?)",
            (source_key, source_id, target_id),
        )
        counts["runs_inserted"] += 1
    run_map[source_id] = target_id


def merge_corpus(
    source: sqlite3.Connection,
    target: sqlite3.Connection,
    *,
    source_key: str,
    source_run_id: int | None = None,
) -> dict[str, Any]:
    """Merge a read-only source connection into target in one atomic transaction.

    ``source_key`` is a stable caller-supplied identity for this source database
    (the CLI defaults it to the resolved source path). It makes run/evidence
    remapping stable across repeated merges. Conflicting target source records
    are left untouched; source rows are copied only when their natural key is
    absent from the target.
    """
    if not isinstance(source_key, str) or not source_key.strip():
        raise ValueError("source_key must be a non-empty stable string")
    if source_run_id is not None and (not isinstance(source_run_id, int) or isinstance(source_run_id, bool)):
        raise ValueError("source_run_id must be an integer when provided")
    source.execute("PRAGMA query_only = ON")
    _validate_schema(source, "source")
    _validate_schema(target, "target")

    if source_run_id is None:
        source_runs = source.execute("SELECT * FROM collection_run ORDER BY id").fetchall()
    else:
        selected_run = source.execute(
            "SELECT * FROM collection_run WHERE id = ?", (source_run_id,)
        ).fetchone()
        if selected_run is None:
            raise ValueError(f"source run {source_run_id} not found")
        source_runs = [selected_run]

    owns_source_transaction = not source.in_transaction
    if owns_source_transaction:
        source.execute("BEGIN")
    try:
        source_counts = _counts(source)
        inserted = {name: 0 for name in MERGE_TABLES}
        unchanged = {name: 0 for name in MERGE_TABLES}
        target_before = _counts(target)
        with transaction(target):
            for statement in MERGE_LEDGER_SQL.split(";"):
                statement = statement.strip()
                if statement:
                    target.execute(statement)

            counters = {
                "runs_inserted": 0,
                "runs_unchanged": 0,
                "videos_inserted": 0,
                "videos_unchanged": 0,
                "comments_inserted": 0,
                "comments_unchanged": 0,
                "evidence_inserted": 0,
                "evidence_unchanged": 0,
                "comment_analysis_inserted": 0,
                "comment_analysis_unchanged": 0,
                "findings_inserted": 0,
                "findings_unchanged": 0,
                "finding_evidence_inserted": 0,
                "finding_evidence_unchanged": 0,
            }
            run_map: dict[int, int] = {}
            for row in source_runs:
                _map_run(row, target, source_key, run_map, counters)

            video_map: dict[int, int] = {}
            for row in source.execute("SELECT * FROM video ORDER BY id"):
                source_video_id = int(row["id"])
                match = target.execute(
                    "SELECT id FROM video WHERE source = ? AND source_id = ?",
                    (row["source"], row["source_id"]),
                ).fetchone()
                if match is not None:
                    target_video_id = int(match[0])
                    counters["videos_unchanged"] += 1
                else:
                    target_video_id = _insert_row(target, "video", VIDEO_COLUMNS, _values(row, VIDEO_COLUMNS))
                    counters["videos_inserted"] += 1
                video_map[source_video_id] = target_video_id

            comment_map: dict[int, int] = {}
            for row in source.execute("SELECT * FROM comment ORDER BY id"):
                source_video_id = int(row["video_id"])
                target_video_id = video_map.get(source_video_id)
                if target_video_id is None:
                    raise ValueError(f"comment {row['id']} references missing source video {source_video_id}")
                match = target.execute(
                    "SELECT id FROM comment WHERE video_id = ? AND source_id = ?",
                    (target_video_id, row["source_id"]),
                ).fetchone()
                if match is not None:
                    target_comment_id = int(match[0])
                    counters["comments_unchanged"] += 1
                else:
                    comment_values = list(_values(row, COMMENT_COLUMNS))
                    comment_values[0] = target_video_id
                    target_comment_id = _insert_row(target, "comment", COMMENT_COLUMNS, tuple(comment_values))
                    counters["comments_inserted"] += 1
                comment_map[int(row["id"])] = target_comment_id

            evidence_map: dict[int, int] = {}
            evidence_sql = "SELECT * FROM evidence"
            evidence_params: tuple[Any, ...] = ()
            if source_run_id is not None:
                evidence_sql += " WHERE run_id = ?"
                evidence_params = (source_run_id,)
            evidence_sql += " ORDER BY id"
            for row in source.execute(evidence_sql, evidence_params):
                source_evidence_id = int(row["id"])
                previous = target.execute(
                    "SELECT target_evidence_id FROM corpus_merge_evidence_map "
                    "WHERE source_key = ? AND source_evidence_id = ?",
                    (source_key, source_evidence_id),
                ).fetchone()
                if previous is not None:
                    target_evidence_id = int(previous[0])
                    evidence_exists = target.execute(
                        "SELECT 1 FROM evidence WHERE id = ?", (target_evidence_id,)
                    ).fetchone()
                    if evidence_exists is None:
                        raise RuntimeError(
                            f"merge ledger points to missing target evidence {target_evidence_id}"
                        )
                    counters["evidence_unchanged"] += 1
                    evidence_map[source_evidence_id] = target_evidence_id
                    continue

                object_map = video_map if row["object_type"] == "video" else comment_map
                target_object_id = object_map.get(int(row["object_id"]))
                if target_object_id is None:
                    raise ValueError(
                        f"evidence {source_evidence_id} references missing {row['object_type']} "
                        f"{row['object_id']}"
                    )
                source_run_id = row["run_id"]
                target_run_id = None if source_run_id is None else run_map.get(int(source_run_id))
                if source_run_id is not None and target_run_id is None:
                    raise ValueError(
                        f"evidence {source_evidence_id} references missing source run {source_run_id}"
                    )

                existing_evidence = None
                if target_run_id is not None:
                    existing_evidence = target.execute(
                        "SELECT id FROM evidence WHERE object_type = ? AND object_id = ? AND run_id = ?",
                        (row["object_type"], target_object_id, target_run_id),
                    ).fetchone()
                if existing_evidence is not None:
                    target_evidence_id = int(existing_evidence[0])
                    counters["evidence_unchanged"] += 1
                else:
                    values = list(_values(row, EVIDENCE_COLUMNS))
                    values[0] = target_run_id
                    values[2] = target_object_id
                    target_evidence_id = _insert_row(target, "evidence", EVIDENCE_COLUMNS, tuple(values))
                    counters["evidence_inserted"] += 1
                target.execute(
                    "INSERT INTO corpus_merge_evidence_map("
                    "source_key, source_evidence_id, target_evidence_id) "
                    "VALUES (?, ?, ?)",
                    (source_key, source_evidence_id, target_evidence_id),
                )
                evidence_map[source_evidence_id] = target_evidence_id

            analysis_sql = "SELECT * FROM comment_analysis"
            analysis_params: tuple[Any, ...] = ()
            if source_run_id is not None:
                analysis_sql += " WHERE run_id = ?"
                analysis_params = (source_run_id,)
            analysis_sql += " ORDER BY id"
            for row in source.execute(analysis_sql, analysis_params):
                target_run_id = run_map.get(int(row["run_id"]))
                target_comment_id = comment_map.get(int(row["comment_id"]))
                target_evidence_id = evidence_map.get(int(row["source_evidence_id"]))
                if target_run_id is None or target_comment_id is None or target_evidence_id is None:
                    raise ValueError(f"comment analysis {row['id']} has a dangling source reference")
                exists = target.execute(
                    "SELECT 1 FROM comment_analysis WHERE run_id = ? AND comment_id = ? "
                    "AND provider = ? AND model = ? AND prompt_version = ?",
                    (target_run_id, target_comment_id, row["provider"], row["model"], row["prompt_version"]),
                ).fetchone()
                if exists is not None:
                    counters["comment_analysis_unchanged"] += 1
                    continue
                values = list(_values(row, ANALYSIS_COLUMNS))
                values[0] = target_run_id
                values[1] = target_comment_id
                values[2] = target_evidence_id
                _insert_row(target, "comment_analysis", ANALYSIS_COLUMNS, tuple(values))
                counters["comment_analysis_inserted"] += 1

            finding_map: dict[int, int] = {}
            finding_sql = "SELECT * FROM finding"
            finding_params: tuple[Any, ...] = ()
            if source_run_id is not None:
                finding_sql += " WHERE run_id = ?"
                finding_params = (source_run_id,)
            finding_sql += " ORDER BY id"
            for row in source.execute(finding_sql, finding_params):
                source_finding_id = int(row["id"])
                previous = target.execute(
                    "SELECT target_finding_id FROM corpus_merge_finding_map "
                    "WHERE source_key = ? AND source_finding_id = ?",
                    (source_key, source_finding_id),
                ).fetchone()
                if previous is not None:
                    target_finding_id = int(previous[0])
                    finding_exists = target.execute(
                        "SELECT 1 FROM finding WHERE id = ?", (target_finding_id,)
                    ).fetchone()
                    if finding_exists is None:
                        raise RuntimeError(
                            f"merge ledger points to missing target finding {target_finding_id}"
                        )
                    counters["findings_unchanged"] += 1
                else:
                    source_run_id = row["run_id"]
                    target_run_id = None if source_run_id is None else run_map.get(int(source_run_id))
                    if source_run_id is not None and target_run_id is None:
                        raise ValueError(
                            f"finding {source_finding_id} references missing source run {source_run_id}"
                        )
                    values = list(_values(row, FINDING_COLUMNS))
                    values[0] = target_run_id
                    target_finding_id = _insert_row(target, "finding", FINDING_COLUMNS, tuple(values))
                    target.execute(
                        "INSERT INTO corpus_merge_finding_map("
                        "source_key, source_finding_id, target_finding_id) "
                        "VALUES (?, ?, ?)",
                        (source_key, source_finding_id, target_finding_id),
                    )
                    counters["findings_inserted"] += 1
                finding_map[source_finding_id] = target_finding_id

            for row in source.execute("SELECT finding_id, evidence_id FROM finding_evidence"):
                if source_run_id is not None and int(row["finding_id"]) not in finding_map:
                    continue
                target_finding_id = finding_map.get(int(row["finding_id"]))
                target_evidence_id = evidence_map.get(int(row["evidence_id"]))
                if target_finding_id is None or target_evidence_id is None:
                    raise ValueError("finding_evidence contains a dangling source reference")
                cursor = target.execute(
                    "INSERT INTO finding_evidence(finding_id, evidence_id) VALUES (?, ?) "
                    "ON CONFLICT(finding_id, evidence_id) DO NOTHING",
                    (target_finding_id, target_evidence_id),
                )
                if cursor.rowcount:
                    counters["finding_evidence_inserted"] += 1
                else:
                    counters["finding_evidence_unchanged"] += 1

            inserted.update(
                {
                    "collection_run": counters["runs_inserted"],
                    "video": counters["videos_inserted"],
                    "comment": counters["comments_inserted"],
                    "evidence": counters["evidence_inserted"],
                    "comment_analysis": counters["comment_analysis_inserted"],
                    "finding": counters["findings_inserted"],
                    "finding_evidence": counters["finding_evidence_inserted"],
                }
            )
            unchanged.update(
                {
                    "collection_run": counters["runs_unchanged"],
                    "video": counters["videos_unchanged"],
                    "comment": counters["comments_unchanged"],
                    "evidence": counters["evidence_unchanged"],
                    "comment_analysis": counters["comment_analysis_unchanged"],
                    "finding": counters["findings_unchanged"],
                    "finding_evidence": counters["finding_evidence_unchanged"],
                }
            )
            target_after = _counts(target)
            report = {
                "source_key": source_key,
                "source_run_id": source_run_id,
                "source_counts": source_counts,
                "target_counts_before": target_before,
                "target_counts_after": target_after,
                "inserted": inserted,
                "unchanged": unchanged,
                "evidence_inserted": counters["evidence_inserted"],
                "evidence_unchanged": counters["evidence_unchanged"],
                "id_remaps": {
                    "collection_runs": sum(old_id != new_id for old_id, new_id in run_map.items()),
                    "videos": sum(old_id != new_id for old_id, new_id in video_map.items()),
                    "comments": sum(old_id != new_id for old_id, new_id in comment_map.items()),
                    "evidence": sum(old_id != new_id for old_id, new_id in evidence_map.items()),
                },
            }
        if owns_source_transaction:
            source.execute("COMMIT")
        return report
    except BaseException:
        if owns_source_transaction and source.in_transaction:
            source.execute("ROLLBACK")
        raise


def merge_databases(
    source_path: str | Path,
    target_path: str | Path,
    *,
    source_key: str | None = None,
    source_run_id: int | None = None,
) -> dict[str, Any]:
    """Open source read-only and merge into an explicitly named existing target."""
    source_file = Path(source_path).expanduser().resolve(strict=True)
    target_file = Path(target_path).expanduser().resolve(strict=True)
    if source_file == target_file:
        raise ValueError("source and target database paths must be different")
    if not source_file.is_file() or not target_file.is_file():
        raise ValueError("source and target database paths must refer to existing files")
    stable_key = source_key if source_key is not None else str(source_file)
    source = open_source_readonly(source_file)
    target = connect(target_file)
    try:
        return merge_corpus(source, target, source_key=stable_key, source_run_id=source_run_id)
    finally:
        source.close()
        target.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source-db",
        required=True,
        type=Path,
        help="collection DB to read (opened read-only)",
    )
    parser.add_argument("--db", required=True, type=Path, help="existing target corpus DB; no default path")
    parser.add_argument(
        "--source-key",
        help="stable identity for this source DB (defaults to its resolved path; set explicitly when moved)",
    )
    parser.add_argument("--source-run-id", type=int, help="merge only this collection_run from the source DB")
    args = parser.parse_args(argv)
    report = merge_databases(
        args.source_db,
        args.db,
        source_key=args.source_key,
        source_run_id=args.source_run_id,
    )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
