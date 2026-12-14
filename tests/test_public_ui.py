from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import HTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener, urlopen

import pytest

from agents_tiktok.__main__ import main
from agents_tiktok.db import connect, init_db
from agents_tiktok.models import CommentRecord, VideoRecord
from agents_tiktok.public_ui import (
    MAX_COMMENT_SNIPPETS,
    MAX_QUERY_CHARS,
    MAX_RESULTS,
    READ_RATE_LIMIT,
    READ_RATE_WINDOW_SECONDS,
    BoundedThreadingHTTPServer,
    make_handler,
    open_readonly,
    search_corpus,
)
from agents_tiktok.repository import Repository


def start(server: HTTPServer):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


def call(base: str, path: str, *, method: str = "GET"):
    request = Request(f"{base}{path}", method=method)
    try:
        with urlopen(request, timeout=3) as response:
            raw = response.read()
            payload = (
                json.loads(raw) if raw and response.headers.get_content_type() == "application/json" else raw
            )
            return response.status, payload, response.headers
    except HTTPError as error:
        raw = error.read()
        payload = json.loads(raw) if raw and error.headers.get_content_type() == "application/json" else raw
        return error.code, payload, error.headers


def make_corpus(path, count: int = 25):
    conn = connect(path)
    init_db(conn)
    repo = Repository(conn)
    for number in range(count):
        url = (
            "https://evil.example/private"
            if number == 0
            else "https://www.tiktok.com/video/1"
            if number == 1
            else f"https://www.tiktok.com/@private-handle/video/{number}"
        )
        video = repo.upsert_video(
            VideoRecord(
                source="tiktok",
                source_id=f"public-video-{number}",
                url=url,
                author="@PRIVATE_VIDEO_AUTHOR",
                description=(
                    f"Urban bikes study {number} matching corpus term "
                    f"{'singleresult ' if number == 1 else ''}"
                    "@DESCSECRET https://secret.example/video"
                ),
                published_at="2025-01-02T03:04:05Z",
                raw={"private_meta": "RAW_PRIVATE_VIDEO_META"},
            )
        )
        repo.upsert_comment(
            video.object_id,
            CommentRecord(
                source_id=f"comment-{number}",
                text=f"A public bikes comment {number} @COMMENTSECRET https://secret.example/comment",
                author="@PRIVATE_COMMENT_AUTHOR",
                raw={"private_meta": "RAW_PRIVATE_COMMENT_META"},
            ),
        )
    repo.upsert_video(
        VideoRecord(
            source="other-platform",
            source_id="not-tiktok",
            url="https://example.org/",
            author="private",
            description="Urban bikes study should not be public",
        )
    )
    conn.execute(
        "INSERT INTO collection_run(source, query, profile, status, started_at, meta_json) "
        "VALUES ('live', 'operator query', 'quick', 'succeeded', '2025-01-02T00:00:00Z', ?)",
        (json.dumps({"private_meta": "RAW_OPERATOR_META"}),),
    )
    conn.close()


def make_multiterm_corpus(path):
    conn = connect(path)
    init_db(conn)
    repo = Repository(conn)
    records = (
        (
            "openrouter-free-ru",
            "A practical OpenRouter guide for new users.",
            "БЕСПЛАТНО можно пользоваться тестовыми моделями; contact alice@example.com.",
            "@PRIVATE_OPENROUTER_AUTHOR",
            {"private_marker": "PRIVATE_RAW_ONLY"},
        ),
        (
            "openrouter-only",
            "OpenRouter offers access to several models.",
            "A separate note without search terms.",
            "private",
            {},
        ),
        (
            "free-only-ru",
            "Бесплатно можно пользоваться без подписки.",
            "Ещё один публичный комментарий.",
            "OpenRouter PRIVATE_AUTHOR_ONLY",
            {"private_marker": "PRIVATE_RAW_ONLY"},
        ),
        (
            "free-ai-api-en",
            "FREE models for an AI tool via a public API.",
            "Other public text.",
            "private",
            {},
        ),
    )
    for number, (source_id, description, comment, author, raw) in enumerate(records, start=1):
        video = repo.upsert_video(
            VideoRecord(
                source="tiktok",
                source_id=source_id,
                url=f"https://www.tiktok.com/video/{number}",
                author=author,
                description=description,
                published_at="2025-01-02T03:04:05Z",
                raw=raw,
            )
        )
        repo.upsert_comment(
            video.object_id,
            CommentRecord(
                source_id=f"public-comment-{number}",
                text=comment,
                author="@PRIVATE_COMMENT_AUTHOR",
                raw={"private_marker": "PRIVATE_RAW_ONLY"},
            ),
        )
    conn.execute(
        "INSERT INTO collection_run(source, query, profile, status, started_at) "
        "VALUES ('live', 'operatoronlyphrase', 'quick', 'succeeded', '2025-01-02T00:00:00Z')"
    )
    conn.close()


def start_ui(path):
    conn = open_readonly(path)
    server = BoundedThreadingHTTPServer(("127.0.0.1", 0), make_handler(conn))
    thread = start(server)
    return conn, server, thread, f"http://127.0.0.1:{server.server_port}"


def stop_ui(conn, server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)
    conn.close()


def test_multiterm_search_handles_russian_english_and_private_fields(tmp_path):
    db_path = tmp_path / "multiterm.sqlite3"
    make_multiterm_corpus(db_path)
    conn = open_readonly(db_path)
    try:
        russian = search_corpus(conn, "OpenRouter бесплатно")
        assert russian["count"] == 3
        assert russian["results"][0]["url"] == "https://www.tiktok.com/video/1"
        assert russian["results"][0]["matched_in"] == ["description", "comments"]
        assert "[email скрыт]" in russian["results"][0]["comment_snippets"][0]
        assert "alice@example.com" not in json.dumps(russian)
        assert all(
            set(item["matched_in"]) <= {"description", "comments"}
            for item in russian["results"]
        )

        english = search_corpus(conn, "free AI API")
        assert english["count"] == 1
        assert english["results"][0]["url"] == "https://www.tiktok.com/video/4"
        assert english["results"][0]["matched_in"] == ["description"]

        ordinary = search_corpus(conn, "OpenRouter")
        assert ordinary["count"] == 2
        assert all(item["matched_in"] == ["description"] for item in ordinary["results"])

        # Operator query, author, and raw metadata are not public search fields.
        for private_only in ("operatoronlyphrase", "PRIVATE_AUTHOR_ONLY", "PRIVATE_RAW_ONLY"):
            assert search_corpus(conn, private_only)["count"] == 0
        response_text = json.dumps(russian, ensure_ascii=False)
        for secret in ("PRIVATE_OPENROUTER_AUTHOR", "PRIVATE_COMMENT_AUTHOR", "PRIVATE_RAW_ONLY"):
            assert secret not in response_text
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
    finally:
        conn.close()


def test_read_only_search_returns_sanitized_dtos_and_caps_results(tmp_path):
    db_path = tmp_path / "corpus.sqlite3"
    make_corpus(db_path)
    conn, server, thread, base = start_ui(db_path)
    try:
        status, page, headers = call(base, "/")
        assert status == 200 and "БЕЗ ВХОДА".encode() in page
        assert headers.get("Content-Security-Policy")
        assert call(base, "/api/public/health")[1] == {"status": "ok"}

        query = urlencode({"q": "bikes", "limit": str(MAX_RESULTS)})
        status, payload, _ = call(base, f"/api/public/search?{query}")
        assert status == 200
        assert payload["count"] == MAX_RESULTS == len(payload["results"])
        assert payload["limit"] == MAX_RESULTS
        assert set(payload) == {"query", "count", "limit", "results"}
        item = payload["results"][0]
        assert set(item) == {"url", "description", "published_at", "matched_in", "comment_snippets"}
        assert item["url"] is None  # canonical @handle URLs do not leak author handles
        assert item["comment_snippets"] and len(item["comment_snippets"]) <= MAX_COMMENT_SNIPPETS
        assert "comments" in item["matched_in"]
        assert all(
            "@PRIVATE" not in text for result in payload["results"] for text in result["comment_snippets"]
        )
        response_text = json.dumps(payload)
        for secret in (
            "@PRIVATE_VIDEO_AUTHOR",
            "@PRIVATE_COMMENT_AUTHOR",
            "DESCSECRET",
            "COMMENTSECRET",
            "secret.example",
            "RAW_PRIVATE",
            "RAW_OPERATOR_META",
            "meta_json",
            "author",
        ):
            assert secret not in response_text
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(Exception, match="readonly"):
            conn.execute("CREATE TABLE should_not_exist(id INTEGER)")

        status, one, _ = call(base, f"/api/public/search?{urlencode({'q': 'bikes', 'limit': '1'})}")
        assert status == 200 and one["count"] == 1
        assert one["results"][0]["url"] is None  # unsafe source URL is not rendered as a link
        status, userless, _ = call(base, f"/api/public/search?{urlencode({'q': 'singleresult'})}")
        assert status == 200 and userless["count"] == 1
        assert userless["results"][0]["url"] == "https://www.tiktok.com/video/1"
        assert call(base, "/api/public/search?q=%25_%26")[1]["count"] == 0
        assert b"textContent" in call(base, "/public.js")[1]
        assert b"innerHTML" not in call(base, "/public.js")[1]
    finally:
        stop_ui(conn, server, thread)


def test_public_text_redacts_emails_and_formatted_phones_preserving_numeric_facts(tmp_path):
    db_path = tmp_path / "contact-text.sqlite3"
    conn = connect(db_path)
    init_db(conn)
    repo = Repository(conn)
    video = repo.upsert_video(
        VideoRecord(
            source="tiktok",
            source_id="contact-text",
            url="https://www.tiktok.com/video/1",
            author="private",
            description=(
                "Contact alice@example.com or jane.doe+tips@example.co.uk; "
                "phone +1 (415) 555-2671, +44 20 7946 0958, +33 6 12 34 56 78, "
                "0049 30 1234 5678, (020) 7946-0958, or 415-555-2671. "
                "Facts: 2025, 2023-2026, 10,000 users, 3.14 average, and 42 reports."
            ),
        )
    )
    repo.upsert_comment(
        video.object_id,
        CommentRecord(
            source_id="contact-comment",
            text="Contact +61 2 1234 5678 or person@example.au; 2026 reports, 7 devices.",
            author="private",
        ),
    )
    conn.close()

    readonly = open_readonly(db_path)
    try:
        result = search_corpus(readonly, "Contact")
        assert result["count"] == 1
        description = result["results"][0]["description"]
        assert description.count("[email скрыт]") == 2
        assert description.count("[телефон скрыт]") == 6
        assert "alice@example.com" not in description
        assert "jane.doe+tips@example.co.uk" not in description
        assert "+44 20 7946 0958" not in description
        assert "Facts: 2025, 2023-2026, 10,000 users, 3.14 average, and 42 reports." in description

        comment = result["results"][0]["comment_snippets"][0]
        assert "[email скрыт]" in comment and "person@example.au" not in comment
        assert "[телефон скрыт]" in comment and "+61 2 1234 5678" not in comment
        assert "2026 reports, 7 devices." in comment
    finally:
        readonly.close()


def test_public_path_has_no_mutations_admin_routes_or_generic_proxy(tmp_path):
    db_path = tmp_path / "corpus.sqlite3"
    make_corpus(db_path, count=1)
    conn, server, thread, base = start_ui(db_path)
    try:
        # Only the public search and health API exist. Operator routes are absent.
        for path in (
            "/api/jobs",
            "/api/schedules",
            "/api/jobs/1/cancel",
            "/api/evidence/video/1",
            "/api/public/meta",
            "/api/public/proxy?url=https://example.org",
            "/api/http://example.org",
        ):
            assert call(base, path)[0] == 404
        for path in ("/api/public/search?q=bikes", "/api/jobs", "/api/schedules", "/api/jobs/1/cancel"):
            for method in ("POST", "DELETE", "PUT", "PATCH", "OPTIONS", "HEAD"):
                assert call(base, path, method=method)[0] == 405
    finally:
        stop_ui(conn, server, thread)


def test_search_rejects_unsafe_length_parameters_and_bad_limits(tmp_path):
    db_path = tmp_path / "corpus.sqlite3"
    make_corpus(db_path, count=1)
    conn, server, thread, base = start_ui(db_path)
    try:
        bad_queries = (
            "/api/public/search",
            "/api/public/search?q=x",
            "/api/public/search?q=" + "a" * (MAX_QUERY_CHARS + 1),
            "/api/public/search?q=ab%00cd",
            "/api/public/search?q=ab&limit=21",
            "/api/public/search?q=ab&limit=01",
            "/api/public/search?q=ab&limit=2&extra=1",
            "/api/public/search?q=ab&q=cd",
            "/api/public/search?q=ab&limit=not-a-number",
        )
        for path in bad_queries:
            status, body, _ = call(base, path)
            assert status == 400, (path, body)
        assert call(base, "/api/public/search?" + "x" * 513)[0] == 400
    finally:
        stop_ui(conn, server, thread)


def test_read_query_rate_limit_is_exact_and_per_peer_ip(tmp_path):
    db_path = tmp_path / "corpus.sqlite3"
    make_corpus(db_path, count=1)
    conn, server, thread, base = start_ui(db_path)
    try:
        path = "/api/public/search?q=bikes"
        for _ in range(READ_RATE_LIMIT):
            assert call(base, path)[0] == 200
        status, payload, headers = call(base, path)
        assert status == 429
        assert payload == {"error": "read query limit reached: 60 per minute per IP"}
        assert 1 <= int(headers["Retry-After"]) <= READ_RATE_WINDOW_SECONDS
    finally:
        stop_ui(conn, server, thread)


def test_public_ui_cli_serves_corpus_read_only(tmp_path):
    db_path = tmp_path / "corpus.sqlite3"
    make_corpus(db_path, count=1)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": f"{root / 'src'}:{root}"}
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "agents_tiktok",
            "--db",
            str(db_path),
            "public-ui",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    opener = build_opener(ProxyHandler({}))
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 5
        response = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                stdout, stderr = process.communicate()
                raise AssertionError(f"public-ui exited: {stdout} {stderr}")
            try:
                response = opener.open(f"{base}/api/public/search?q=bikes", timeout=1)
                break
            except OSError:
                time.sleep(0.05)
        assert response is not None and response.status == 200
        body = json.loads(response.read())
        assert body["count"] == 1
    finally:
        process.terminate()
        process.communicate(timeout=5)


def test_public_ui_does_not_create_missing_database_parent(tmp_path, capsys):
    db_path = tmp_path / "must-not-be-created" / "corpus.sqlite3"
    assert main(["--db", str(db_path), "public-ui", "--port", "0"]) == 2
    assert not db_path.parent.exists()
    assert "cannot open corpus read-only" in capsys.readouterr().err


def test_search_scans_only_bounded_prefix_of_large_text(tmp_path):
    db_path = tmp_path / "large-text.sqlite3"
    conn = connect(db_path)
    init_db(conn)
    Repository(conn).upsert_video(
        VideoRecord(
            source="tiktok",
            source_id="large-text",
            url="https://www.tiktok.com/video/1",
            author="private",
            description=("safe prefix " + "x" * 10_000 + " hidden_marker"),
        )
    )
    conn.close()

    readonly = open_readonly(db_path)
    try:
        assert search_corpus(readonly, "hidden_marker")["count"] == 0
        assert search_corpus(readonly, "safe prefix")["count"] == 1
    finally:
        readonly.close()
