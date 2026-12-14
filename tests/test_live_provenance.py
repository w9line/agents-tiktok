import json
import runpy
import sqlite3
import sys
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import pytest

from agents_tiktok.live_provenance import discovery_router_traces

ROOT = Path(__file__).resolve().parents[1]
SMOKE_VERIFIER = runpy.run_path(str(ROOT / "scripts" / "live-mcp-smoke.py"))
DB_VERIFIER = runpy.run_path(str(ROOT / "scripts" / "verify-live-db.py"))


def _trace(selected_adapter: str) -> dict:
    return {"selected_adapter": selected_adapter, "fallback_used": False, "attempts": []}


def _db_with_run(tmp_path: Path, meta: dict, *, source: str = "live") -> Path:
    db_path = tmp_path / f"smoke-{len(list(tmp_path.glob('smoke-*.sqlite3')))}.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE collection_run (
                id INTEGER PRIMARY KEY, source TEXT, status TEXT, query TEXT,
                profile TEXT, pages_fetched INTEGER, meta_json TEXT
            );
            CREATE TABLE video (id INTEGER PRIMARY KEY, source_id TEXT, url TEXT, source TEXT);
            CREATE TABLE evidence (
                id INTEGER PRIMARY KEY, run_id INTEGER, object_type TEXT, object_id INTEGER
            );
            """
        )
        conn.execute(
            "INSERT INTO collection_run VALUES (1, ?, 'partial', 'robot', 'quick', 1, ?)",
            (source, json.dumps(meta)),
        )
        conn.execute(
            "INSERT INTO video VALUES (1, 'real-id', 'https://www.tiktok.com/@a/video/real-id', 'tiktok')"
        )
        conn.execute("INSERT INTO evidence VALUES (1, 1, 'video', 1)")
    return db_path


def test_discovery_router_traces_supports_legacy_batch_metadata():
    traces = discovery_router_traces({"batch_meta": [{"discovery_router": _trace("tiktok")}]})

    assert [item["selected_adapter"] for item in traces] == ["tiktok"]


def test_discovery_router_traces_supports_query_expansion_source_metadata():
    meta = {
        "query_expansion": {
            "terms": [
                {"source_meta": [{"discovery_router": _trace("tiktok_index")}]},
                {"source_meta": [{"discovery_router": _trace("tiktok")}]},
            ]
        }
    }

    assert [item["selected_adapter"] for item in discovery_router_traces(meta)] == [
        "tiktok_index",
        "tiktok",
    ]


def test_discovery_router_traces_supports_multiple_expansion_reports_and_ignores_other_paths():
    meta = {
        "query_expansion": [
            {"terms": [{"source_meta": [{"discovery_router": _trace("tiktok")}] }]},
            {"terms": [{"source_meta": [{"discovery_router": _trace("tiktok_index")}] }]},
        ],
        "unrelated": {"discovery_router": _trace("tiktok")},
    }

    assert [item["selected_adapter"] for item in discovery_router_traces(meta)] == [
        "tiktok",
        "tiktok_index",
    ]


def test_live_smoke_verifier_accepts_expansion_browser_trace_and_keeps_index_only_rejected(tmp_path: Path):
    browser_db = _db_with_run(
        tmp_path,
        {
            "provenance": {"kind": "live", "strategy": "browser+index"},
            "query_expansion": {"terms": [{"source_meta": [{"discovery_router": _trace("tiktok") }]}]},
        },
    )

    result = SMOKE_VERIFIER["verify_db"](str(browser_db), 1)
    assert result["selected_adapter"] == ["tiktok"]
    assert result["video_count"] == 1
    assert result["fixture_claim"] is False

    index_db = _db_with_run(
        tmp_path,
        {
            "provenance": {"kind": "live", "strategy": "browser+index"},
            "query_expansion": {"terms": [{"source_meta": [{"discovery_router": _trace("tiktok_index") }]}]},
        },
    )
    with pytest.raises(RuntimeError, match="live browser was not the selected discovery adapter"):
        SMOKE_VERIFIER["verify_db"](str(index_db), 1)

    fixture_db = _db_with_run(
        tmp_path,
        {
            "provenance": {"kind": "fixture", "strategy": "browser+index"},
            "query_expansion": {"terms": [{"source_meta": [{"discovery_router": _trace("tiktok") }]}]},
        },
        source="fixture",
    )
    with pytest.raises(RuntimeError, match="run was not persisted as live"):
        SMOKE_VERIFIER["verify_db"](str(fixture_db), 1)


def test_read_only_db_verifier_accepts_expansion_trace_and_rejects_index_only(tmp_path: Path, monkeypatch):
    browser_db = _db_with_run(
        tmp_path,
        {
            "provenance": {"kind": "live"},
            "query_expansion": {"terms": [{"source_meta": [{"discovery_router": _trace("tiktok") }]}]},
        },
    )
    monkeypatch.setattr(sys, "argv", ["verify-live-db.py", str(browser_db)])
    output = StringIO()
    with redirect_stdout(output):
        assert DB_VERIFIER["main"]() == 0
    assert '"selected_adapter": [\n    "tiktok"' in output.getvalue()

    index_db = _db_with_run(
        tmp_path,
        {
            "provenance": {"kind": "live"},
            "query_expansion": {"terms": [{"source_meta": [{"discovery_router": _trace("tiktok_index") }]}]},
        },
    )
    monkeypatch.setattr(sys, "argv", ["verify-live-db.py", str(index_db)])
    with pytest.raises(RuntimeError, match="browser adapter was not selected"):
        DB_VERIFIER["main"]()

    fixture_db = _db_with_run(
        tmp_path,
        {
            "provenance": {"kind": "fixture"},
            "query_expansion": {"terms": [{"source_meta": [{"discovery_router": _trace("tiktok") }]}]},
        },
        source="fixture",
    )
    monkeypatch.setattr(sys, "argv", ["verify-live-db.py", str(fixture_db)])
    with pytest.raises(RuntimeError, match="incorrect live source/provenance"):
        DB_VERIFIER["main"]()
