"""MCP stdio protocol checks; collection itself is covered in async lifecycle tests."""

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


def test_mcp_stdio_enqueues_background_fixture_job(tmp_path: Path, fixture_path: Path):
    db_path = tmp_path / "mcp.sqlite3"
    messages = [
        _request(
            1,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "integration-test", "version": "1"},
            },
        ),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        _request(2, "tools/list"),
        _call(3, "start_search", {"query": "delivery app", "profile": "wide"}),
        _call(4, "get_job_status", {"job_id": 999}),
    ]
    payload = "".join(json.dumps(message, ensure_ascii=False) + "\n" for message in messages)
    env = os.environ.copy()
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost"
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "agents_tiktok",
            "--db",
            str(db_path),
            "mcp",
            "--fixture",
            str(fixture_path),
        ],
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
    assert [reply["id"] for reply in replies] == [1, 2, 3, 4]
    by_id = {reply["id"]: reply["result"] for reply in replies if "result" in reply}

    initialization = by_id[1]
    assert initialization["protocolVersion"] == "2025-06-18"
    assert initialization["capabilities"] == {"tools": {}}
    assert "background" in initialization["instructions"]

    tools = by_id[2]["tools"]
    assert {tool["name"] for tool in tools} == {
        "start_search",
        "get_job_status",
        "cancel_job",
        "get_job_results",
        "get_corpus",
        "get_evidence",
    }
    assert "return immediately" in next(
        tool["description"] for tool in tools if tool["name"] == "start_search"
    )

    started = by_id[3]["structuredContent"]
    assert started["job_id"] == 1
    assert started["status"] == "queued"
    assert started["execution"] == "background"
    assert "not from live TikTok" in started["note"]
    assert "run" not in started

    assert by_id[4]["isError"] is True
    assert "job 999 not found" in by_id[4]["structuredContent"]["error"]

    conn = connect(db_path)
    try:
        init_db(conn)
        run = Repository(conn).get_run(1)
        assert run is not None
        assert run["query"] == "delivery app"
        assert run["meta"]["execution"] == "background"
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
