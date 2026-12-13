"""MCP stdio integration tests using only the bundled local fixture."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from agents_tiktok.db import connect, init_db
from agents_tiktok.repository import Repository


def _request(request_id: int, method: str, params: dict | None = None) -> dict:
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def _call(request_id: int, name: str, arguments: dict) -> dict:
    return _request(request_id, "tools/call", {"name": name, "arguments": arguments})


def test_mcp_stdio_end_to_end(tmp_path: Path, fixture_path: Path):
    db_path = tmp_path / "mcp.sqlite3"
    messages = [
        _request(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "integration-test", "version": "1"}}),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        _request(2, "tools/list"),
        _call(3, "start_search", {"query": "delivery app", "profile": "wide"}),
        _call(4, "get_job_status", {"job_id": 1}),
        _call(5, "get_job_results", {"job_id": 1}),
        _call(6, "get_corpus", {"query": "Kazan", "limit": 10}),
        _call(7, "get_evidence", {"object_type": "video", "object_id": 1}),
        _call(8, "get_job_status", {"job_id": 999}),
    ]
    payload = "".join(json.dumps(message, ensure_ascii=False) + "\n" for message in messages)
    env = os.environ.copy()
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost"
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    completed = subprocess.run(
        [sys.executable, "-m", "agents_tiktok", "--db", str(db_path), "mcp", "--fixture", str(fixture_path)],
        input=payload,
        capture_output=True,
        text=True,
        timeout=15,
        env=env,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == ""
    replies = [json.loads(line) for line in completed.stdout.splitlines()]
    assert [reply["id"] for reply in replies] == list(range(1, 9))
    by_id = {reply["id"]: reply["result"] for reply in replies if "result" in reply}

    initialization = by_id[1]
    assert initialization["protocolVersion"] == "2025-06-18"
    assert initialization["capabilities"] == {"tools": {}}

    tools = by_id[2]["tools"]
    assert {tool["name"] for tool in tools} == {
        "start_search", "get_job_status", "get_job_results", "get_corpus", "get_evidence"
    }
    assert "synchronous" in next(tool["description"] for tool in tools if tool["name"] == "start_search")

    started = by_id[3]["structuredContent"]
    assert started["run"]["status"] == "succeeded"
    assert started["execution"] == "synchronous"
    assert "not from live TikTok" in started["note"]

    status = by_id[4]["structuredContent"]
    assert status["run"]["query"] == "delivery app"
    assert status["run"]["pages_fetched"] == 2
    assert "not a claim of complete" in status["coverage_note"]

    results = by_id[5]["structuredContent"]
    assert results["run_id"] == 1
    assert len(results["videos"]) == 3
    assert results["videos"][0]["evidence_ids"]
    assert len(results["videos"][0]["comments"]) == 2

    corpus = by_id[6]["structuredContent"]
    assert corpus["counts"]["video"] == 3
    assert corpus["matching_comments"][0]["text"] == "Works fine in Kazan"
    assert corpus["coverage_note"]

    evidence = by_id[7]["structuredContent"]
    assert evidence["object_type"] == "video"
    assert evidence["evidence"][0]["source_url"].startswith("https://www.tiktok.com/")

    assert by_id[8]["isError"] is True
    assert "job 999 not found" in by_id[8]["structuredContent"]["error"]

    # Verify the subprocess persisted real records, beyond its in-protocol reply.
    conn = connect(db_path)
    try:
        init_db(conn)
        assert Repository(conn).counts()["video"] == 3
        assert Repository(conn).counts()["evidence"] == 6
    finally:
        conn.close()


def test_mcp_requires_explicit_fixture(tmp_path: Path):
    db_path = tmp_path / "no-fixture.sqlite3"
    completed = subprocess.run(
        [sys.executable, "-m", "agents_tiktok", "--db", str(db_path), "mcp"],
        input="",
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert completed.returncode == 2
    assert "no live TikTok collector" in completed.stderr
    assert completed.stdout == ""
