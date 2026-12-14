#!/usr/bin/env python3
"""Run one bounded, real ``robot`` search through the live MCP stdio interface.

This is an opt-in network smoke check, not an offline unit test. It validates
MCP start -> status -> results, then independently reads SQLite to confirm the
run is live-provenance, the browser route produced real video IDs, and evidence
was persisted. It deliberately refuses to accept a fixture or index-only run.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
import time
from typing import Any

TERMINAL = {"succeeded", "partial", "failed", "cancelled"}


class McpProcess:
    def __init__(self, command: list[str]) -> None:
        self.proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        self.next_id = 1

    def send(self, message: dict[str, Any]) -> dict[str, Any]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError(f"MCP server exited early (code {self.proc.poll()})")
        try:
            return json.loads(line)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"MCP stdout was not JSON-RPC: {line[:200]!r}") from exc

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        request_id = self.next_id
        self.next_id += 1
        return self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})

    def notify(self, method: str, params: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()

    def close(self) -> None:
        if self.proc.stdin is not None and not self.proc.stdin.closed:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)


def content(response: dict[str, Any]) -> dict[str, Any]:
    if "error" in response:
        raise RuntimeError(f"MCP JSON-RPC error: {response['error']}")
    result = response.get("result")
    if not isinstance(result, dict) or result.get("isError"):
        raise RuntimeError(f"MCP tool error: {result}")
    structured = result.get("structuredContent")
    if not isinstance(structured, dict):
        texts = result.get("content", [])
        if texts and isinstance(texts[0], dict):
            structured = json.loads(texts[0].get("text", "{}"))
    if not isinstance(structured, dict):
        raise RuntimeError("MCP tool returned no structured object")
    return structured


def verify_db(db_path: str, run_id: int) -> dict[str, Any]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT id, source, status, query, profile, pages_fetched, meta_json "
        "FROM collection_run WHERE id = ?",
        (run_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"run {run_id} was not persisted in collection_run")
    meta = json.loads(row["meta_json"] or "{}")
    provenance = meta.get("provenance", {})
    if row["source"] != "live" or provenance.get("kind") != "live":
        raise RuntimeError(
            f"run was not persisted as live: source={row['source']!r}, provenance={provenance!r}"
        )
    if provenance.get("strategy") != "browser+index":
        raise RuntimeError(f"unexpected MCP live strategy: {provenance!r}")

    trace_candidates: list[dict[str, Any]] = []
    for batch in meta.get("batch_meta", []):
        if not isinstance(batch, dict):
            continue
        trace = batch.get("discovery_router")
        if isinstance(trace, dict):
            trace_candidates.append(trace)
    selected = [trace.get("selected_adapter") for trace in trace_candidates]
    if "tiktok" not in selected:
        raise RuntimeError(f"live browser was not the selected discovery adapter: {selected!r}")

    videos = conn.execute(
        "SELECT v.source_id, v.url FROM video v "
        "JOIN evidence e ON e.object_type='video' AND e.object_id=v.id AND e.run_id=? "
        "WHERE v.source='tiktok' ORDER BY v.source_id",
        (run_id,),
    ).fetchall()
    comments = conn.execute(
        "SELECT COUNT(DISTINCT object_id) FROM evidence WHERE run_id=? AND object_type='comment'",
        (run_id,),
    ).fetchone()[0]
    evidence = conn.execute("SELECT COUNT(*) FROM evidence WHERE run_id=?", (run_id,)).fetchone()[0]
    conn.close()
    if not videos:
        raise RuntimeError("no real TikTok video records were persisted")
    if evidence < len(videos):
        raise RuntimeError(f"unexpected evidence count {evidence} for {len(videos)} videos")
    return {
        "run_id": run_id,
        "source": row["source"],
        "provenance": provenance,
        "status": row["status"],
        "query": row["query"],
        "profile": row["profile"],
        "pages_fetched": row["pages_fetched"],
        "selected_adapter": selected,
        "video_count": len(videos),
        "comment_evidence_count": int(comments),
        "evidence_count": int(evidence),
        "videos": [{"id": v["source_id"], "url": v["url"]} for v in videos],
        "fixture_claim": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="/data/corpus.sqlite3")
    parser.add_argument("--timeout", type=int, default=190)
    parser.add_argument("--query", default="robot")
    args = parser.parse_args()

    command = [
        sys.executable,
        "-m",
        "agents_tiktok",
        "--db",
        args.db,
        "mcp",
        "--live",
        "--videos",
        "2",
        "--comments",
        "2",
    ]
    client = McpProcess(command)
    try:
        init = client.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "live-smoke", "version": "1"},
            },
        )
        if init.get("error") or init.get("result", {}).get("serverInfo", {}).get("source") != "live":
            raise RuntimeError(f"MCP initialize did not report live source: {init}")
        client.notify("notifications/initialized", {})

        failures: list[dict[str, Any]] = []
        accepted: tuple[dict[str, Any], dict[str, Any], str, int] | None = None
        for attempt_number in range(1, 3):
            start = content(
                client.request(
                    "tools/call",
                    {"name": "start_search", "arguments": {"query": args.query, "profile": "quick"}},
                )
            )
            if start.get("source") != "live" or start.get("provenance", {}).get("kind") != "live":
                raise RuntimeError(f"MCP start_search did not report live provenance: {start}")
            if start.get("execution") != "background":
                raise RuntimeError(f"MCP did not enqueue a background collection: {start}")
            job_id = start.get("job_id")
            if not isinstance(job_id, int):
                raise RuntimeError(f"MCP start_search did not return integer job_id: {start}")

            deadline = time.monotonic() + args.timeout
            last_status: dict[str, Any] = {}
            while time.monotonic() < deadline:
                last_status = content(
                    client.request(
                        "tools/call",
                        {"name": "get_job_status", "arguments": {"job_id": job_id}},
                    )
                )
                job = last_status.get("job", {})
                status = job.get("status", last_status.get("status"))
                if status in TERMINAL:
                    break
                time.sleep(1)
            else:
                raise TimeoutError(f"MCP job {job_id} did not finish in {args.timeout}s: {last_status}")

            result = content(
                client.request(
                    "tools/call",
                    {"name": "get_job_results", "arguments": {"job_id": job_id}},
                )
            )
            mcp_video_count = len(result.get("videos", []))
            if status in {"succeeded", "partial"} and mcp_video_count > 0:
                try:
                    db = verify_db(args.db, job_id)
                except RuntimeError as exc:
                    reason = str(exc)
                else:
                    accepted = (db, start, status, mcp_video_count)
                    break
            else:
                run = last_status.get("run", {})
                reason = str(
                    job.get("error")
                    or run.get("error")
                    or f"status={status}, videos={mcp_video_count}"
                )
            failures.append(
                {
                    "attempt": attempt_number,
                    "job_id": job_id,
                    "status": status,
                    "video_count": mcp_video_count,
                    "reason": reason[:1000],
                }
            )
            if attempt_number < 2:
                time.sleep(2)

        if accepted is None:
            raise RuntimeError(
                f"bounded live MCP attempts found no browser-backed videos for {args.query!r}: {failures}"
            )
        db, start, status, mcp_video_count = accepted
        db["mcp_start_execution"] = start["execution"]
        db["mcp_start_source"] = start["source"]
        db["mcp_status"] = status
        db["mcp_results_video_count"] = mcp_video_count
        db["mcp_attempts"] = len(failures) + 1
        db["mcp_prior_failures"] = failures
        print(json.dumps(db, indent=2, ensure_ascii=False))
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"LIVE MCP SMOKE FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
