"""MCP stdio protocol checks; collection itself is covered in async lifecycle tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from agents_tiktok.async_runner import JobRunner
from agents_tiktok.db import connect, init_db
from agents_tiktok.mcp_server import MCPServer
from agents_tiktok.models import CollectionBatch, VideoRecord, VideoWithComments
from agents_tiktok.provenance import FIXTURE, LIVE, CollectionAdapter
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
        "create_scheduled_search",
        "list_scheduled_searches",
        "toggle_scheduled_search",
        "run_scheduled_search",
        "get_scheduled_search_history",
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
    assert started["source"] == "fixture"
    assert started["provenance"]["kind"] == "fixture"
    assert "not from live TikTok" in started["note"]
    assert "live provenance" not in started["note"].lower()
    assert "run" not in started

    assert by_id[4]["isError"] is True
    assert "job 999 not found" in by_id[4]["structuredContent"]["error"]

    conn = connect(db_path)
    try:
        init_db(conn)
        run = Repository(conn).get_run(1)
        assert run is not None
        assert run["query"] == "delivery app"
        assert run["source"] == "fixture"
        assert run["meta"]["execution"] == "background"
        assert run["meta"]["provenance"]["kind"] == "fixture"
        assert "not from live TikTok" in run["meta"]["adapter_note"]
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
    assert "choose --live or --fixture" in completed.stderr
    assert "no live TikTok collector" not in completed.stderr
    assert completed.stdout == ""


class FakeLiveAdapter:
    """Test adapter declares the live provenance contract; it makes no network calls."""

    name = "fake-live-backend"
    provenance_kind = LIVE
    provenance_strategy = "test-fake-backend"

    def __init__(self):
        self.queries: list[str] = []

    def search(self, query: str, profile: str):
        self.queries.append(query)
        video = VideoWithComments(
            video=VideoRecord(
                source="tiktok",
                source_id="fake-1",
                url="https://www.tiktok.com/@fake/video/1",
                description="Test-only record; no TikTok request was made.",
            ),
            comments=(),
        )
        return [CollectionBatch(videos=(video,), pages_fetched=1, meta={"backend": "fake"})]


def test_mcp_live_provenance_with_fake_backend_is_not_live_verification(tmp_path: Path):
    """Fake adapter checks label flow only; it does not verify live TikTok access."""
    db_path = tmp_path / "mcp-fake-live.sqlite3"
    conn = connect(db_path)
    init_db(conn)
    created: list[FakeLiveAdapter] = []

    def factory():
        adapter = FakeLiveAdapter()
        created.append(adapter)
        return adapter

    collection_adapter = CollectionAdapter(
        kind=LIVE,
        factory=factory,
        description="test-only fake adapter",
    )
    runner = JobRunner(
        str(db_path),
        factory,
        adapter=collection_adapter,
        max_concurrency=1,
        job_timeout=3,
    )
    server = MCPServer(conn, collection_adapter, runner)
    try:
        initialized = server.handle(_request(1, "initialize", {"protocolVersion": "2025-06-18"}))
        instructions = initialized["result"]["instructions"]
        assert "live" in instructions.lower()
        assert "fixture-backed work" not in instructions
        assert "not a completeness claim" in instructions

        tools = server.handle(_request(2, "tools/list"))["result"]["tools"]
        start_description = next(tool["description"] for tool in tools if tool["name"] == "start_search")
        assert "live TikTok collection" in start_description
        assert "local JSON fixture" not in start_description

        accepted = server.handle(_call(3, "start_search", {"query": "fake live flow"}))
        started = accepted["result"]["structuredContent"]
        assert started["source"] == LIVE
        assert started["provenance"]["kind"] == LIVE
        assert started["provenance"]["strategy"] == "test-fake-backend"
        assert "fixture-backed" not in started["note"]
        assert "not from live TikTok" not in started["note"]

        job_id = started["job_id"]
        assert runner.wait_idle(timeout=3)
        status = server.handle(_call(4, "get_job_status", {"job_id": job_id}))
        report = status["result"]["structuredContent"]
        assert report["run"]["source"] == LIVE
        assert report["run"]["meta"]["provenance"]["kind"] == LIVE
        assert report["job"]["source"] == LIVE
        assert "not from live TikTok" not in report["job"]["note"]
        assert "not a completeness claim" in report["job"]["note"]

        results = server.handle(_call(5, "get_job_results", {"job_id": job_id}))
        assert results["result"]["structuredContent"]["videos"][0]["source_id"] == "fake-1"
        assert any(adapter.queries == ["fake live flow"] for adapter in created)
    finally:
        server.close()
        conn.close()


def test_mcp_live_factory_rejects_fixture_source_override(tmp_path: Path):
    """A live adapter cannot be queued under fixture provenance."""
    db_path = tmp_path / "mcp-conflict.sqlite3"
    conn = connect(db_path)
    init_db(conn)
    adapter = FakeLiveAdapter()
    entry = CollectionAdapter(kind=LIVE, factory=lambda: adapter, description="fake for test")
    runner = JobRunner(str(db_path), lambda: adapter, adapter=entry, max_concurrency=1)
    try:
        import pytest

        with pytest.raises(ValueError, match="contradicts"):
            runner.enqueue(query="should reject", source=FIXTURE)
    finally:
        runner.shutdown()
        conn.close()


def test_mcp_cli_live_flags_and_browser_configuration(tmp_path: Path, monkeypatch):
    """CLI option wiring only; patched backend does not verify live TikTok access."""
    from agents_tiktok import __main__ as cli
    from agents_tiktok import discovery

    captured: dict = {}
    fake = FakeLiveAdapter()

    def fake_builder(**kwargs):
        captured["builder"] = kwargs
        return fake

    def fake_serve(conn, adapter):
        captured["adapter"] = adapter

    monkeypatch.setattr(discovery, "build_discovery_router", fake_builder)
    monkeypatch.setattr(cli, "serve_stdio", fake_serve)
    args = cli.build_parser().parse_args(
        [
            "--db",
            str(tmp_path / "mcp-live-cli.sqlite3"),
            "mcp",
            "--live",
            "--proxy",
            "http://proxy.test:3128",
            "--chromium",
            "/opt/chromium",
            "--profile-dir",
            "/tmp/anonymous-profile",
            "--videos",
            "7",
            "--comments",
            "11",
        ]
    )
    assert cli.cmd_mcp(args) == 0
    assert captured["builder"] == {
        "browser": True,
        "index": True,
        "proxy": "http://proxy.test:3128",
        "chromium_path": "/opt/chromium",
        "profile_dir": "/tmp/anonymous-profile",
        "max_videos": 7,
        "max_comments_per_video": 11,
    }
    assert captured["adapter"].kind == LIVE


def test_mcp_research_results_are_cited_and_privacy_minimized(tmp_path: Path, fixture_path: Path):
    from agents_tiktok.provenance import fixture_adapter

    db_path = tmp_path / "mcp-citations.sqlite3"
    conn = connect(db_path)
    init_db(conn)
    adapter = fixture_adapter(str(fixture_path))
    runner = JobRunner(str(db_path), adapter.factory, adapter=adapter, max_concurrency=1, job_timeout=3)
    server = MCPServer(conn, adapter, runner)
    try:
        accepted = server.handle(_call(1, "start_search", {"query": "delivery evidence"}))
        job_id = accepted["result"]["structuredContent"]["job_id"]
        assert runner.wait_idle(timeout=3)

        response = server.handle(_call(2, "get_job_results", {"job_id": job_id}))
        result = response["result"]["structuredContent"]
        assert result["collection"]["status"] == "succeeded"
        assert result["collection"]["provenance"]["kind"] == FIXTURE
        video = result["videos"][0]
        comment = video["comments"][0]
        assert video["id"] and video["source_id"] and video["url"]
        assert comment["id"] and comment["source_id"] and comment["quote"]
        assert comment["text"] == comment["quote"]
        citation = comment["citations"][0]
        assert citation["evidence_id"] == comment["evidence_ids"][0]
        assert citation["quote"] == comment["quote"]
        assert citation["source_url"].startswith("https://www.tiktok.com/")
        assert citation["collection_status"] == "succeeded"
        assert citation["provenance"]["kind"] == FIXTURE
        assert citation["verification_status"] == "observed_comment_text_not_claim_verified"
        encoded = json.dumps(result, ensure_ascii=False)
        assert '"author"' not in encoded and '"raw_json"' not in encoded
        assert '"raw_input"' not in encoded and '"raw_response"' not in encoded

        corpus = server.handle(_call(3, "get_corpus", {"query": "Works fine in Kazan"}))
        match = corpus["result"]["structuredContent"]["matching_comments"][0]
        assert match["quote"] == "Works fine in Kazan"
        assert match["text"] == match["quote"]
        assert match["citations"][0]["source_url"].startswith("https://www.tiktok.com/")
        assert "author" not in match and "raw_json" not in match

        evidence = server.handle(
            _call(4, "get_evidence", {"object_type": "comment", "object_id": comment["id"]})
        )["result"]["structuredContent"]
        assert evidence["object"]["video_id"] == video["id"]
        assert evidence["evidence"][0]["evidence_id"] == comment["evidence_ids"][0]
        assert evidence["evidence"][0]["collection_status"] == "succeeded"
    finally:
        server.close()
        conn.close()


def test_undeclared_mcp_adapter_is_not_silently_marked_fixture(tmp_path: Path):
    """Legacy injected factories keep working but unknown provenance stays explicit."""

    class UndeclaredAdapter:
        name = "custom-collector"

        def search(self, query: str, profile: str):
            return []

    db_path = tmp_path / "mcp-unknown.sqlite3"
    conn = connect(db_path)
    init_db(conn)
    runner = JobRunner(str(db_path), UndeclaredAdapter, max_concurrency=1, job_timeout=3)
    server = MCPServer(conn, UndeclaredAdapter, runner)
    try:
        accepted = server.handle(_call(1, "start_search", {"query": "unknown source"}))
        started = accepted["result"]["structuredContent"]
        assert started["source"] == "unknown"
        assert started["provenance"]["kind"] == "unknown"
        assert "Provenance not declared" in started["note"]
        assert "Fixture-backed" not in started["note"]
        assert runner.wait_idle(timeout=3)
        status = server.handle(_call(2, "get_job_status", {"job_id": started["job_id"]}))
        report = status["result"]["structuredContent"]
        assert report["run"]["source"] == "unknown"
        assert report["run"]["meta"]["provenance"]["kind"] == "unknown"
        assert "not from live TikTok" not in report["job"]["note"]
    finally:
        server.close()
        conn.close()


def test_index_candidate_results_suppress_citations_and_reject_malformed_metadata(
    tmp_path: Path, fixture_path: Path
):
    from agents_tiktok.provenance import fixture_adapter

    db_path = tmp_path / "mcp-index-candidate.sqlite3"
    conn = connect(db_path)
    init_db(conn)
    adapter = fixture_adapter(str(fixture_path))
    runner = JobRunner(str(db_path), adapter.factory, adapter=adapter, max_concurrency=1, job_timeout=3)
    server = MCPServer(conn, adapter, runner)
    try:
        started = server.handle(_call(1, "start_search", {"query": "index candidate fixture"}))
        job_id = started["result"]["structuredContent"]["job_id"]
        assert runner.wait_idle(timeout=3)
        video = conn.execute(
            "SELECT id, raw_json FROM video WHERE id IN (SELECT object_id FROM evidence "
            "WHERE run_id = ? AND object_type = 'video') LIMIT 1",
            (job_id,),
        ).fetchone()
        assert video is not None
        raw = json.loads(video["raw_json"])
        raw["index_candidate_import"] = {
            "source_video_url": "https://www.tiktok.com/@fixture/video/1234567890123456789?token=INDEX_VIDEO_QUERY_SECRET#INDEX_VIDEO_FRAGMENT_SECRET",
            "index_observations": [
                {
                    "verified": False,
                    "title_unverified": "Safe indexed title",
                    "snippet_unverified": "Safe indexed snippet",
                    "query": "safe query",
                    "retrieval_source": "web_search_index",
                    "result_url": "https://search.example/results?q=safe&api_key=INDEX_RESULT_QUERY_SECRET#INDEX_RESULT_FRAGMENT_SECRET",
                },
                {
                    "verified": False,
                    "title_unverified": "oversized-title-secret" + "T" * 500,
                    "snippet_unverified": "oversized-snippet-secret" + "X" * 1200,
                    "query": "safe query",
                    "retrieval_source": {"api_key": "nested-source-secret"},
                },
                {
                    "verified": False,
                    "snippet_unverified": "invalid-scheme-secret",
                    "query": "oversized-query-secret" + "q" * 500,
                    "result_url": "javascript:alert(1)",
                },
                {
                    "verified": False,
                    "snippet_unverified": "http-url-secret",
                    "query": "safe query",
                    "result_url": "http://search.example/one",
                },
                {
                    "verified": False,
                    "title_unverified": "Safe title",
                    "snippet_unverified": "credential-url-secret",
                    "query": "safe query",
                    "retrieval_source": "web_search_index",
                    "result_url": "https://user:pass@search.example/one",
                },
            ],
        }
        conn.execute(
            "UPDATE video SET raw_json = ?, description = ? WHERE id = ?",
            (json.dumps(raw), "LEAKED_INDEX_DESCRIPTION_SECRET", video["id"]),
        )
        conn.execute(
            "UPDATE evidence SET source = 'web_search_index', quote = ?, "
            "source_url = 'https://www.tiktok.com/@fixture/video/1234567890123456789"
            "?token=INDEX_EVIDENCE_QUERY_SECRET#INDEX_EVIDENCE_FRAGMENT_SECRET' "
            "WHERE run_id = ? AND object_type = 'video' AND object_id = ?",
            ("LEAKED_INDEX_CITATION_SECRET", job_id, video["id"]),
        )
        conn.commit()

        response = server.handle(_call(2, "get_job_results", {"job_id": job_id}))
        assert response is not None
        result = response["result"]["structuredContent"]
        result_video = next(item for item in result["videos"] if item["id"] == video["id"])
        assert result_video["description"] is None
        assert result_video["verification_status"] == "unverified_search_index_candidate"
        assert result_video["provenance"]["kind"] == "index"
        assert len(result_video["unverified_index_observations"]) == 1
        observation = result_video["unverified_index_observations"][0]
        assert observation["quote"] == "Safe indexed snippet"
        assert observation["source_url"] == "https://search.example/results"
        assert observation["video_url"] == "https://www.tiktok.com/@fixture/video/1234567890123456789"
        assert len(result_video["citations"]) == 1
        citation = result_video["citations"][0]
        assert citation["verification_status"] == "unverified_index_observation"
        assert citation["quote"] is None
        assert citation["interpretation"].startswith("Search-index candidate only")
        evidence_response = server.handle(
            _call(3, "get_evidence", {"object_type": "video", "object_id": video["id"]})
        )
        assert evidence_response is not None
        evidence_citation = evidence_response["result"]["structuredContent"]["evidence"][0]
        assert evidence_citation["verification_status"] == "unverified_index_observation"
        assert evidence_citation["quote"] is None
        encoded = json.dumps(result, ensure_ascii=False)
        for secret in (
            "LEAKED_INDEX_DESCRIPTION_SECRET",
            "LEAKED_INDEX_CITATION_SECRET",
            "INDEX_VIDEO_QUERY_SECRET",
            "INDEX_VIDEO_FRAGMENT_SECRET",
            "INDEX_RESULT_QUERY_SECRET",
            "INDEX_RESULT_FRAGMENT_SECRET",
            "INDEX_EVIDENCE_QUERY_SECRET",
            "INDEX_EVIDENCE_FRAGMENT_SECRET",
            "nested-title-secret",
            "oversized-snippet-secret",
            "oversized-query-secret",
            "invalid-scheme-secret",
            "http-url-secret",
            "credential-url-secret",
            "nested-source-secret",
        ):
            assert secret not in encoded
    finally:
        server.close()
        conn.close()


def test_mcp_strips_query_and_fragment_secrets_from_every_url_output(tmp_path: Path, fixture_path: Path):
    from agents_tiktok.provenance import fixture_adapter

    db_path = tmp_path / "mcp-url-secrets.sqlite3"
    conn = connect(db_path)
    init_db(conn)
    adapter = fixture_adapter(str(fixture_path))
    runner = JobRunner(str(db_path), adapter.factory, adapter=adapter, max_concurrency=1, job_timeout=3)
    server = MCPServer(conn, adapter, runner)
    safe_url = "https://www.tiktok.com/@fixture/video/1234567890123456789"
    video_secret_url = safe_url + "?token=VIDEO_QUERY_SECRET#VIDEO_FRAGMENT_SECRET"
    evidence_secret_url = safe_url + "?api_key=EVIDENCE_QUERY_SECRET#EVIDENCE_FRAGMENT_SECRET"
    try:
        def structured(request_id: int, name: str, arguments: dict) -> dict:
            response = server.handle(_call(request_id, name, arguments))
            assert response is not None
            return response["result"]["structuredContent"]

        started = server.handle(_call(1, "start_search", {"query": "delivery evidence"}))
        job_id = started["result"]["structuredContent"]["job_id"]
        assert runner.wait_idle(timeout=3)
        initial = structured(2, "get_job_results", {"job_id": job_id})
        video = initial["videos"][0]
        comment = video["comments"][0]
        conn.execute("UPDATE video SET url = ? WHERE id = ?", (video_secret_url, video["id"]))
        conn.execute(
            "UPDATE evidence SET source_url = ? WHERE object_type = 'video' AND object_id = ?",
            (evidence_secret_url, video["id"]),
        )
        conn.execute(
            "UPDATE evidence SET source_url = ? WHERE object_type = 'comment' AND object_id = ?",
            (evidence_secret_url, comment["id"]),
        )
        conn.commit()

        job_results = structured(3, "get_job_results", {"job_id": job_id})
        result_video = job_results["videos"][0]
        result_comment = result_video["comments"][0]
        assert result_video["url"] == safe_url
        assert result_comment["citations"][0]["source_url"] == safe_url

        corpus = structured(4, "get_corpus", {"query": "Works fine in Kazan"})
        match = corpus["matching_comments"][0]
        assert match["video_url"] == safe_url
        assert match["citations"][0]["source_url"] == safe_url

        video_evidence = structured(5, "get_evidence", {"object_type": "video", "object_id": video["id"]})
        assert video_evidence["object"]["url"] == safe_url
        assert video_evidence["evidence"][0]["source_url"] == safe_url
        comment_evidence = structured(
            6,
            "get_evidence",
            {"object_type": "comment", "object_id": comment["id"]},
        )
        assert comment_evidence["object"]["video_url"] == safe_url
        assert comment_evidence["evidence"][0]["source_url"] == safe_url

        encoded = json.dumps(
            {
                "job_results": job_results,
                "corpus": corpus,
                "video_evidence": video_evidence,
                "comment_evidence": comment_evidence,
            },
            ensure_ascii=False,
        )
        for secret in (
            "VIDEO_QUERY_SECRET",
            "VIDEO_FRAGMENT_SECRET",
            "EVIDENCE_QUERY_SECRET",
            "EVIDENCE_FRAGMENT_SECRET",
        ):
            assert secret not in encoded
    finally:
        server.close()
        conn.close()


def test_mcp_job_status_drops_arbitrary_nested_persisted_provenance(
    tmp_path: Path, fixture_path: Path
):
    from agents_tiktok.provenance import fixture_adapter

    db_path = tmp_path / "mcp-status-provenance.sqlite3"
    conn = connect(db_path)
    init_db(conn)
    adapter = fixture_adapter(str(fixture_path))
    runner = JobRunner(str(db_path), adapter.factory, adapter=adapter, max_concurrency=1, job_timeout=3)
    server = MCPServer(conn, adapter, runner)
    try:
        started = server.handle(_call(1, "start_search", {"query": "status provenance fixture"}))
        job_id = started["result"]["structuredContent"]["job_id"]
        assert runner.wait_idle(timeout=3)
        run = Repository(conn).get_run(job_id)
        assert run is not None
        run["meta"]["provenance"].update(
            {
                "api_key": "TOP_LEVEL_PROVENANCE_SECRET",
                "nested": {"api_key": "NESTED_PROVENANCE_SECRET"},
                "strategy": {"api_key": "STRATEGY_PROVENANCE_SECRET"},
                "adapter": ["ADAPTER_PROVENANCE_SECRET"],
            }
        )
        conn.execute(
            "UPDATE collection_run SET meta_json = ? WHERE id = ?",
            (json.dumps(run["meta"]), job_id),
        )
        conn.commit()

        response = server.handle(_call(2, "get_job_status", {"job_id": job_id}))
        assert response is not None
        status = response["result"]["structuredContent"]
        assert status["job"]["provenance"]["kind"] == "fixture"
        assert "api_key" not in status["job"]["provenance"]
        encoded = json.dumps(status, ensure_ascii=False)
        for secret in (
            "TOP_LEVEL_PROVENANCE_SECRET",
            "NESTED_PROVENANCE_SECRET",
            "STRATEGY_PROVENANCE_SECRET",
            "ADAPTER_PROVENANCE_SECRET",
        ):
            assert secret not in encoded
    finally:
        server.close()
        conn.close()
