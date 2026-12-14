#!/usr/bin/env python3
"""Independent read-only verification of the persisted live MCP smoke run."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db", nargs="?", default="/data/corpus.sqlite3")
    args = parser.parse_args()
    conn = sqlite3.connect(f"file:{args.db}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    run = conn.execute(
        "SELECT id, source, status, query, pages_fetched, meta_json FROM collection_run "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if run is None:
        raise RuntimeError("no collection run persisted")
    meta = json.loads(run["meta_json"] or "{}")
    provenance = meta.get("provenance", {})
    if run["source"] != "live" or provenance.get("kind") != "live":
        raise RuntimeError(f"incorrect live source/provenance: {run['source']!r} / {provenance!r}")
    if not isinstance(run["query"], str) or not run["query"].strip():
        raise RuntimeError(f"missing persisted query: {run['query']!r}")
    traces = [
        batch.get("discovery_router", {})
        for batch in meta.get("batch_meta", [])
        if isinstance(batch, dict)
    ]
    selected = [item.get("selected_adapter") for item in traces]
    if "tiktok" not in selected:
        raise RuntimeError(f"browser adapter was not selected: {selected!r}")
    videos = conn.execute(
        "SELECT DISTINCT v.source_id, v.url FROM video v "
        "JOIN evidence e ON e.object_type='video' AND e.object_id=v.id AND e.run_id=? "
        "WHERE v.source='tiktok' ORDER BY v.source_id",
        (run["id"],),
    ).fetchall()
    comments = conn.execute(
        "SELECT COUNT(DISTINCT object_id) FROM evidence WHERE run_id=? AND object_type='comment'",
        (run["id"],),
    ).fetchone()[0]
    evidence = conn.execute("SELECT COUNT(*) FROM evidence WHERE run_id=?", (run["id"],)).fetchone()[0]
    conn.close()
    if not videos or evidence < len(videos):
        raise RuntimeError(f"missing persisted videos/evidence: {len(videos)} videos, {evidence} evidence")
    print(
        json.dumps(
            {
                "verified_read_only": True,
                "run_id": run["id"],
                "source": run["source"],
                "provenance": provenance,
                "status": run["status"],
                "query": run["query"],
                "pages_fetched": run["pages_fetched"],
                "selected_adapter": selected,
                "videos": [{"id": row["source_id"], "url": row["url"]} for row in videos],
                "video_count": len(videos),
                "comment_evidence_count": int(comments),
                "evidence_count": int(evidence),
                "fixture_claim": False,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"LIVE DB VERIFY FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
