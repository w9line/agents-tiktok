"""Read-only anonymous UI for searching the collected public-video corpus.

The handler owns no write path and never proxies the internal jobs/admin API.
"""

from __future__ import annotations

import ipaddress
import json
import mimetypes
import re
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

PUBLIC_ROOT = Path(__file__).resolve().parent / "public_ui_assets"
PUBLIC_FILES = {"public.html", "public.js", "public.css"}
MAX_QUERY_CHARS = 120
MIN_QUERY_CHARS = 2
MAX_RESULTS = 20
MAX_COMMENT_SNIPPETS = 3
MAX_TEXT_CHARS = 500
MAX_COMMENT_CHARS = 280
MAX_SEARCH_FIELD_CHARS = 10_000
DB_BUSY_TIMEOUT_SECONDS = 0.1
READ_RATE_LIMIT = 60
READ_RATE_WINDOW_SECONDS = 60
MAX_QUERY_SECONDS = 2.0
MAX_TRACKED_IPS = 10_000
HANDLE_PATTERN = re.compile("@[A-Za-z0-9._]{2,24}")
URL_PATTERN = re.compile("https?://[^ ]+", re.IGNORECASE)
EMAIL_PATTERN = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}(?![A-Za-z0-9_-])"
)
INTERNATIONAL_PHONE_PATTERN = re.compile(
    r"(?<!\w)(?:\+\d{1,3}|00\d{1,3})(?:[ .()-]*\d){7,12}(?!\w)"
)
FORMATTED_PHONE_PATTERN = re.compile(
    r"(?<!\w)(?:\(\d{2,5}\)[ .-]?\d{3,4}[ .-]?\d{3,4}"
    r"|\d{3}[ .-]\d{3}[ .-]\d{4}"
    r"|\d{2}[ .-]\d{4}[ .-]\d{4}"
    r"|\d{3}[ .-]\d{4}[ .-]\d{4})(?!\w)"
)
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
    ),
}
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


TOKEN_PATTERN = re.compile(r"[^\W_]+", re.UNICODE)


def _query_tokens(query: str) -> list[str]:
    """Return unique Unicode-aware search terms from the already bounded query."""
    return list(dict.fromkeys(match.casefold() for match in TOKEN_PATTERN.findall(query)))


def _unicode_casefold(value: Any) -> str:
    """SQLite's built-in LIKE/lower are ASCII-only; public search also covers Cyrillic."""
    return "" if value is None else str(value).casefold()


def open_readonly(path: str | Path) -> sqlite3.Connection:
    """Open an existing SQLite corpus without any write capability."""
    resolved = Path(path).expanduser().resolve(strict=True)
    uri = f"file:{quote(str(resolved), safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=DB_BUSY_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    # Fail readiness early if this is not the expected corpus database.
    conn.execute("SELECT id FROM video LIMIT 0").fetchall()
    return conn


def _clean_text(value: Any, limit: int) -> str:
    text = "" if value is None else str(value)
    text = text[:MAX_SEARCH_FIELD_CHARS]
    text = CONTROL_CHARS.sub(" ", text)
    text = URL_PATTERN.sub("[ссылка скрыта]", text)
    text = EMAIL_PATTERN.sub("[email скрыт]", text)
    text = INTERNATIONAL_PHONE_PATTERN.sub("[телефон скрыт]", text)
    text = FORMATTED_PHONE_PATTERN.sub("[телефон скрыт]", text)
    text = HANDLE_PATTERN.sub("@[скрыто]", text)
    return text[:limit]


def _safe_video_url(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parsed = urlsplit(value)
        hostname = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or not (hostname == "tiktok.com" or hostname.endswith(".tiktok.com"))
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or not re.fullmatch("/video/[0-9]+/?", parsed.path)
        ):
            return None
    except ValueError:
        return None
    return f"https://{hostname}{parsed.path}"[:2048]


def _contains_sql(field_expression: str) -> str:
    return f"instr(public_casefold(substr({field_expression}, 1, ?)), ?) > 0"


def _contains_params(tokens: list[str]) -> list[Any]:
    return [value for token in tokens for value in (MAX_SEARCH_FIELD_CHARS, token)]


def search_corpus(conn: sqlite3.Connection, query: str, limit: int = MAX_RESULTS) -> dict[str, Any]:
    """Return a small sanitized DTO list; never serialize a database row."""
    if not isinstance(query, str) or not MIN_QUERY_CHARS <= len(query) <= MAX_QUERY_CHARS:
        raise ValueError(f"query must be {MIN_QUERY_CHARS}–{MAX_QUERY_CHARS} characters")
    if any(ord(char) < 32 or ord(char) == 127 for char in query):
        raise ValueError("query must not contain control characters")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_RESULTS:
        raise ValueError(f"limit must be an integer from 1 to {MAX_RESULTS}")

    tokens = _query_tokens(query)
    if not tokens:
        return {"query": query, "count": 0, "limit": limit, "results": []}

    # SQLite's default LIKE/lower only case-fold ASCII. This deterministic
    # function keeps Russian and other Unicode text searchable on the same
    # bounded public description/comment prefixes.
    conn.create_function("public_casefold", 1, _unicode_casefold, deterministic=True)
    description_conditions = [
        _contains_sql("v.description") for _token in tokens
    ]
    comment_conditions = [
        "EXISTS(SELECT 1 FROM comment AS c WHERE c.video_id = v.id AND "
        + _contains_sql("c.text")
        + ")"
        for _token in tokens
    ]
    score_terms = [
        f"(CASE WHEN ({description_condition} OR {comment_condition}) THEN 1 ELSE 0 END)"
        for description_condition, comment_condition in zip(
            description_conditions, comment_conditions, strict=True
        )
    ]
    description_match = " OR ".join(description_conditions)
    comment_match = " OR ".join(comment_conditions)
    any_match = " OR ".join(
        f"({description_condition} OR {comment_condition})"
        for description_condition, comment_condition in zip(
            description_conditions, comment_conditions, strict=True
        )
    )
    score_params = [
        value
        for token in tokens
        for value in (MAX_SEARCH_FIELD_CHARS, token, MAX_SEARCH_FIELD_CHARS, token)
    ]
    description_params = _contains_params(tokens)
    comment_params = _contains_params(tokens)
    candidate_params = score_params
    sql = (
        "WITH scored AS ("
        "SELECT v.id, substr(v.url, 1, 2049) AS url, "
        "substr(v.description, 1, ?) AS description, "
        "substr(v.published_at, 1, 40) AS published_at, "
        f"({ ' + '.join(score_terms) }) AS matched_token_count, "
        f"CASE WHEN ({description_match}) THEN 1 ELSE 0 END AS description_match, "
        f"CASE WHEN ({comment_match}) THEN 1 ELSE 0 END AS comment_match "
        "FROM video AS v WHERE v.source = 'tiktok' AND ("
        f"{any_match})) "
        "SELECT id, url, description, published_at, matched_token_count, "
        "description_match, comment_match FROM scored "
        "WHERE matched_token_count > 0 "
        "ORDER BY matched_token_count DESC, comment_match DESC, id DESC LIMIT ?"
    )
    rows = conn.execute(
        sql,
        [
            MAX_SEARCH_FIELD_CHARS,
            *score_params,
            *description_params,
            *comment_params,
            *candidate_params,
            limit,
        ],
    ).fetchall()

    comment_match_sql = " OR ".join(
        _contains_sql("text") for _token in tokens
    )
    comment_params = _contains_params(tokens)
    results: list[dict[str, Any]] = []
    for row in rows:
        matched_in = []
        if row["description_match"]:
            matched_in.append("description")
        if row["comment_match"]:
            matched_in.append("comments")
        snippets: list[str] = []
        if row["comment_match"]:
            comments = conn.execute(
                "SELECT substr(text, 1, ?) AS text FROM comment "
                f"WHERE video_id = ? AND ({comment_match_sql}) "
                "ORDER BY id DESC LIMIT ?",
                [MAX_SEARCH_FIELD_CHARS, row["id"], *comment_params, MAX_COMMENT_SNIPPETS],
            ).fetchall()
            snippets = [_clean_text(comment["text"], MAX_COMMENT_CHARS) for comment in comments]
        results.append(
            {
                "url": _safe_video_url(row["url"]),
                "description": _clean_text(row["description"], MAX_TEXT_CHARS),
                "published_at": _clean_text(row["published_at"], 40) or None,
                "matched_in": matched_in,
                "comment_snippets": snippets,
            }
        )
    return {"query": query, "count": len(results), "limit": limit, "results": results}

def make_handler(conn: sqlite3.Connection) -> type[BaseHTTPRequestHandler]:
    """Build the read-only public HTTP handler; no generic API proxy exists."""
    lock = threading.RLock()
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    requests_by_ip: OrderedDict[str, deque[float]] = OrderedDict()

    class Handler(BaseHTTPRequestHandler):
        server_version = "agents-tiktok-public/1.0"
        timeout = 10

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Avoid logging source queries, client addresses, and request paths.
            return

        def _send(self, status: int, payload: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            for name, value in SECURITY_HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(payload)

        def _json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._send(status, body, "application/json; charset=utf-8")

        def _page(self) -> None:
            path = urlsplit(self.path).path
            requested = "public.html" if path in ("/", "/index.html") else path.lstrip("/")
            if requested not in PUBLIC_FILES:
                self._send(404, b"Not found", "text/plain; charset=utf-8")
                return
            target = PUBLIC_ROOT / requested
            content_type = mimetypes.guess_type(requested)[0] or "application/octet-stream"
            if content_type.startswith("text/") or content_type == "application/javascript":
                content_type += "; charset=utf-8"
            self._send(200, target.read_bytes(), content_type)

        def _allow_query(self, peer: str) -> int | None:
            now = time.monotonic()
            cutoff = now - READ_RATE_WINDOW_SECONDS
            with lock:
                history = requests_by_ip.setdefault(peer, deque())
                while history and history[0] <= cutoff:
                    history.popleft()
                if len(history) >= READ_RATE_LIMIT:
                    return max(1, int(READ_RATE_WINDOW_SECONDS - (now - history[0])))
                history.append(now)
                requests_by_ip.move_to_end(peer)
                while len(requests_by_ip) > MAX_TRACKED_IPS:
                    requests_by_ip.popitem(last=False)
            return None

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            if parsed.path == "/api/public/health":
                return self._json(200, {"status": "ok"})
            if parsed.path != "/api/public/search":
                return self._page()
            if len(parsed.query) > 512:
                return self._json(400, {"error": "search request is too long"})
            try:
                params = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=2)
            except ValueError:
                return self._json(400, {"error": "invalid search parameters"})
            if set(params) - {"q", "limit"} or any(len(values) != 1 for values in params.values()):
                return self._json(400, {"error": "only one q and one limit parameter are allowed"})
            query = params.get("q", [""])[0].strip()
            if not query:
                return self._json(400, {"error": "q is required"})
            limit_text = params.get("limit", [str(MAX_RESULTS)])[0]
            try:
                limit = int(limit_text)
            except ValueError:
                return self._json(400, {"error": f"limit must be from 1 to {MAX_RESULTS}"})
            if str(limit) != limit_text or not 1 <= limit <= MAX_RESULTS:
                return self._json(400, {"error": f"limit must be from 1 to {MAX_RESULTS}"})
            if not MIN_QUERY_CHARS <= len(query) <= MAX_QUERY_CHARS:
                return self._json(400, {"error": f"q must be {MIN_QUERY_CHARS}–{MAX_QUERY_CHARS} characters"})
            if any(ord(char) < 32 or ord(char) == 127 for char in query):
                return self._json(400, {"error": "q must not contain control characters"})
            try:
                peer = str(ipaddress.ip_address(self.client_address[0]))
            except ValueError:
                return self._json(400, {"error": "invalid client address"})
            retry_after = self._allow_query(peer)
            if retry_after is not None:
                self.send_response(429)
                self.send_header("Retry-After", str(retry_after))
                self.send_header("Content-Type", "application/json; charset=utf-8")
                body = json.dumps({"error": "read query limit reached: 60 per minute per IP"}).encode()
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                for name, value in SECURITY_HEADERS.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)
                return
            deadline = time.monotonic() + MAX_QUERY_SECONDS
            if not lock.acquire(timeout=MAX_QUERY_SECONDS):
                return self._json(503, {"error": "search service temporarily unavailable"})
            try:
                conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                try:
                    data = search_corpus(conn, query, limit)
                finally:
                    conn.set_progress_handler(None, 0)
            except sqlite3.Error:
                return self._json(503, {"error": "search service temporarily unavailable"})
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            finally:
                lock.release()
            return self._json(200, data)

        def _method_not_allowed(self) -> None:
            self._json(405, {"error": "read-only: GET requests only"})

        do_HEAD = _method_not_allowed  # noqa: N815
        do_POST = _method_not_allowed  # noqa: N815
        do_PUT = _method_not_allowed  # noqa: N815
        do_PATCH = _method_not_allowed  # noqa: N815
        do_DELETE = _method_not_allowed  # noqa: N815
        do_OPTIONS = _method_not_allowed  # noqa: N815

    return Handler


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """Bound unauthenticated connection/thread fan-out."""

    daemon_threads = True
    request_queue_size = 16
    max_handlers = 32

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._handler_slots = threading.BoundedSemaphore(self.max_handlers)
        super().__init__(*args, **kwargs)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._handler_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._handler_slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._handler_slots.release()
