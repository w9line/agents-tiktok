from __future__ import annotations

import json
import sqlite3

import pytest

from agents_tiktok.db import connect, init_db
from scripts.merge_corpus import main, merge_databases, open_source_readonly


def _database(path):
    conn = connect(path)
    init_db(conn)
    conn.close()
    return path


def _run(conn, run_id: int, *, query: str = "query") -> None:
    conn.execute(
        "INSERT INTO collection_run(id, source, query, profile, status, started_at) "
        "VALUES (?, 'tiktok', ?, 'quick', 'succeeded', '2026-01-01T00:00:00Z')",
        (run_id, query),
    )


def _video(conn, video_id: int, source_id: str, *, description: str = "source description") -> None:
    conn.execute(
        "INSERT INTO video(id, source, source_id, url, author, description, "
        "first_seen_at, raw_json, content_hash) "
        "VALUES (?, 'tiktok', ?, ?, 'source-author', ?, '2026-01-01T00:00:00Z', '{}', ?)" ,
        (video_id, source_id, f"https://tiktok.test/{source_id}", description, f"hash-{source_id}"),
    )


def _comment(conn, comment_id: int, video_id: int, source_id: str, *, text: str = "source text") -> None:
    conn.execute(
        "INSERT INTO comment(id, video_id, source_id, author, text, first_seen_at, raw_json, content_hash) "
        "VALUES (?, ?, ?, 'source-commenter', ?, '2026-01-01T00:00:00Z', '{}', ?)" ,
        (comment_id, video_id, source_id, text, f"hash-{source_id}"),
    )


def _evidence(
    conn,
    evidence_id: int,
    run_id: int,
    object_type: str,
    object_id: int,
    *,
    quote: str = "source quote",
) -> None:
    conn.execute(
        "INSERT INTO evidence(id, run_id, object_type, object_id, source, source_url, quote, captured_at) "
        "VALUES (?, ?, ?, ?, 'source', 'https://evidence.test/item', ?, '2026-01-01T00:00:00Z')",
        (evidence_id, run_id, object_type, object_id, quote),
    )


def _seed_selected_run_dbs(tmp_path):
    source_path = _database(tmp_path / "source.sqlite3")
    target_path = _database(tmp_path / "target.sqlite3")
    source = connect(source_path)
    _run(source, 1, query="already-public-index-import")
    _run(source, 2, query="pending-backfill")
    _video(source, 1, "shared", description="source version must not replace target")
    _video(source, 2, "new-video")
    _comment(source, 1, 1, "shared-comment", text="source version must not replace target")
    _comment(source, 2, 1, "new-comment")
    _evidence(source, 1, 1, "video", 1, quote="already-public evidence")
    _evidence(source, 2, 2, "video", 1, quote="selected shared video observation")
    _evidence(source, 3, 2, "video", 2, quote="selected new video observation")
    _evidence(source, 4, 2, "comment", 1, quote="selected duplicate comment observation")
    _evidence(source, 5, 2, "comment", 2, quote="selected new comment observation")
    source.close()

    target = connect(target_path)
    _run(target, 1, query="public-index-import")
    _run(target, 2, query="unrelated-target-run")
    _video(target, 1, "target-id-collision", description="untouched collision row")
    _video(target, 2, "another-target-id-collision")
    _video(target, 900, "shared", description="authoritative public description")
    _comment(target, 800, 900, "shared-comment", text="authoritative public comment")
    _evidence(target, 1, 1, "video", 900, quote="existing public evidence")
    target.close()
    return source_path, target_path


def test_cli_merges_only_selected_run_and_remaps_references_without_overwrite(tmp_path, capsys):
    source_path, target_path = _seed_selected_run_dbs(tmp_path)

    assert main(
        [
            "--source-db",
            str(source_path),
            "--db",
            str(target_path),
            "--source-key",
            "candidate-batch",
            "--source-run-id",
            "2",
        ]
    ) == 0
    report = json.loads(capsys.readouterr().out)

    target = connect(target_path)
    assert target.execute("SELECT COUNT(*) FROM collection_run").fetchone()[0] == 3
    mapped_run_id = target.execute(
        "SELECT target_run_id FROM corpus_merge_run_map "
        "WHERE source_key='candidate-batch' AND source_run_id=2"
    ).fetchone()[0]
    assert mapped_run_id == 3
    assert target.execute(
        "SELECT COUNT(*) FROM corpus_merge_run_map WHERE source_key='candidate-batch' AND source_run_id=1"
    ).fetchone()[0] == 0
    assert target.execute(
        "SELECT COUNT(*) FROM evidence WHERE run_id = ?", (mapped_run_id,)
    ).fetchone()[0] == 4
    assert target.execute(
        "SELECT COUNT(*) FROM evidence WHERE quote='existing public evidence'"
    ).fetchone()[0] == 1
    assert target.execute(
        "SELECT COUNT(*) FROM evidence WHERE quote='already-public evidence'"
    ).fetchone()[0] == 0

    shared_video_id = target.execute(
        "SELECT id FROM video WHERE source='tiktok' AND source_id='shared'"
    ).fetchone()[0]
    new_video_id = target.execute(
        "SELECT id FROM video WHERE source='tiktok' AND source_id='new-video'"
    ).fetchone()[0]
    assert shared_video_id == 900
    assert new_video_id not in {1, 2}
    assert target.execute("SELECT description FROM video WHERE id=?", (shared_video_id,)).fetchone()[0] == (
        "authoritative public description"
    )
    shared_comment_id = target.execute(
        "SELECT id FROM comment WHERE video_id=? AND source_id='shared-comment'", (shared_video_id,)
    ).fetchone()[0]
    new_comment_id = target.execute(
        "SELECT id FROM comment WHERE video_id=? AND source_id='new-comment'", (shared_video_id,)
    ).fetchone()[0]
    assert shared_comment_id == 800
    assert new_comment_id not in {1, 2}
    assert target.execute("SELECT text FROM comment WHERE id=?", (shared_comment_id,)).fetchone()[0] == (
        "authoritative public comment"
    )

    remapped_evidence = target.execute(
        "SELECT object_type, object_id, run_id, quote FROM evidence WHERE run_id=? ORDER BY quote",
        (mapped_run_id,),
    ).fetchall()
    assert {(row[0], row[1]) for row in remapped_evidence} == {
        ("video", shared_video_id),
        ("video", new_video_id),
        ("comment", shared_comment_id),
        ("comment", new_comment_id),
    }
    assert all(row[2] == mapped_run_id for row in remapped_evidence)
    core_tables = ("collection_run", "video", "comment", "evidence")
    assert {name: report["inserted"][name] for name in core_tables} == {
        "collection_run": 1,
        "video": 1,
        "comment": 1,
        "evidence": 4,
    }
    assert all(value == 0 for name, value in report["inserted"].items() if name not in core_tables)
    assert report["id_remaps"]["collection_runs"] == 1
    merged_run_meta = target.execute(
        "SELECT meta_json FROM collection_run WHERE id = ?", (mapped_run_id,)
    ).fetchone()[0]
    assert json.loads(merged_run_meta)["merged_from"] == {
        "source_key": "candidate-batch",
        "source_run_id": 2,
    }
    assert target.execute("PRAGMA foreign_key_check").fetchall() == []
    target.close()


def test_repeat_merge_is_idempotent_then_adds_only_new_source_records(tmp_path):
    source_path = _database(tmp_path / "source.sqlite3")
    target_path = _database(tmp_path / "target.sqlite3")
    source = connect(source_path)
    _run(source, 2, query="pending-backfill")
    _video(source, 10, "first-video")
    _comment(source, 20, 10, "first-comment")
    _evidence(source, 30, 2, "video", 10)
    _evidence(source, 31, 2, "comment", 20)
    source.close()

    first = merge_databases(source_path, target_path, source_key="stable-source", source_run_id=2)
    target = connect(target_path)
    target_run_id = target.execute(
        "SELECT target_run_id FROM corpus_merge_run_map WHERE source_key='stable-source' AND source_run_id=2"
    ).fetchone()[0]
    baseline = {
        table: target.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("collection_run", "video", "comment", "evidence")
    }
    target.close()

    second = merge_databases(source_path, target_path, source_key="stable-source", source_run_id=2)
    core_tables = ("collection_run", "video", "comment", "evidence")
    assert {name: second["inserted"][name] for name in core_tables} == {
        "collection_run": 0,
        "video": 0,
        "comment": 0,
        "evidence": 0,
    }
    assert all(value == 0 for name, value in second["inserted"].items() if name not in core_tables)
    assert {name: second["unchanged"][name] for name in core_tables} == {
        "collection_run": 1,
        "video": 1,
        "comment": 1,
        "evidence": 2,
    }

    writer = connect(source_path)
    _video(writer, 11, "newly-seen-video")
    _comment(writer, 21, 11, "newly-seen-comment")
    _evidence(writer, 32, 2, "video", 11)
    _evidence(writer, 33, 2, "comment", 21)
    writer.close()
    third = merge_databases(source_path, target_path, source_key="stable-source", source_run_id=2)

    target = connect(target_path)
    assert target.execute(
        "SELECT target_run_id FROM corpus_merge_run_map WHERE source_key='stable-source' AND source_run_id=2"
    ).fetchone()[0] == target_run_id
    assert {
        table: target.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in baseline
    } == {"collection_run": baseline["collection_run"], "video": baseline["video"] + 1,
          "comment": baseline["comment"] + 1, "evidence": baseline["evidence"] + 2}
    assert {name: third["inserted"][name] for name in core_tables} == {
        "collection_run": 0,
        "video": 1,
        "comment": 1,
        "evidence": 2,
    }
    assert all(value == 0 for name, value in third["inserted"].items() if name not in core_tables)
    target.close()
    assert first["inserted"]["collection_run"] == 1


def test_merge_failure_rolls_back_target_rows_and_ledger_tables(tmp_path):
    source_path = _database(tmp_path / "source.sqlite3")
    target_path = _database(tmp_path / "target.sqlite3")
    source = connect(source_path)
    _run(source, 2)
    _video(source, 10, "valid-video")
    _evidence(source, 20, 2, "video", 999)
    source.close()

    target = connect(target_path)
    before = {
        table: target.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("collection_run", "video", "comment", "evidence")
    }
    target.close()
    with pytest.raises(ValueError, match="missing video 999"):
        merge_databases(source_path, target_path, source_key="rollback-source", source_run_id=2)

    target = connect(target_path)
    assert {
        table: target.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in before
    } == before
    assert target.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name LIKE 'corpus_merge_%'"
    ).fetchone()[0] == 0
    target.close()


def test_source_connection_is_read_only(tmp_path):
    source_path = _database(tmp_path / "source.sqlite3")
    source = open_source_readonly(source_path)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            source.execute("INSERT INTO collection_run(source, query, profile, status, started_at) "
                           "VALUES ('x', 'x', 'x', 'succeeded', 'now')")
    finally:
        source.close()
