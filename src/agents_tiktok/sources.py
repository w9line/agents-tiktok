"""Source adapters for normalized batches, bounded comments, and search discovery.

An adapter turns a query into :class:`CollectionBatch` objects. TikTok's public
comment-list endpoints are used here only for a supplied video ID (plus reply
threads). Native TikTok-shaped payload adapters receive an injected transport
for deterministic offline tests. Search-index URL discovery lives separately
in :mod:`agents_tiktok.discovery`; optional live browser collection is provided
by :mod:`agents_tiktok.browser`.
"""

from __future__ import annotations

import hashlib
import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any, Protocol

from .models import CollectionBatch, CommentRecord, VideoRecord, VideoWithComments

# transport(query, cursor, limit) -> (payload dict, next_cursor or None)
Transport = Callable[[str, str | None, int], tuple[dict[str, Any], str | None]]
JsonFetcher = Callable[[str, str, float], dict[str, Any]]

SEARCH_PROFILES: dict[str, dict[str, int]] = {
    "quick": {
        "max_pages": 1,
        "max_query_terms": 14,
        "page_size": 10,
        "max_comments_per_video": 20,
        "max_comment_pages": 1,
        "max_reply_threads": 5,
        "max_reply_pages_per_thread": 1,
        "max_replies_per_video": 20,
    },
    "wide": {
        "max_pages": 5,
        "max_query_terms": 24,
        "page_size": 20,
        "max_comments_per_video": 100,
        "max_comment_pages": 5,
        "max_reply_threads": 20,
        "max_reply_pages_per_thread": 2,
        "max_replies_per_video": 100,
    },
    "very_deep": {
        "max_pages": 20,
        "max_query_terms": 32,
        "page_size": 30,
        "max_comments_per_video": 300,
        "max_comment_pages": 15,
        "max_reply_threads": 50,
        "max_reply_pages_per_thread": 5,
        "max_replies_per_video": 300,
        # Tokscrape 0.5.1 uses 12 search entries and 50 comments per API page.
        # The scale path applies a separate global comment budget and checkpoints
        # each successful page before requesting the next one.
        "scale_max_videos": 240,
        "scale_search_page_size": 12,
        "scale_max_search_pages": 20,
        "scale_comment_page_size": 50,
        "scale_max_comments_per_video": 1000,
        "scale_max_comment_pages_per_video": 20,
        "scale_max_total_comments": 30000,
        "scale_max_request_pages": 620,
        "scale_max_elapsed_seconds": 1800,
    },
}


class SourceAdapter(Protocol):
    name: str

    def search(self, query: str, profile: str) -> list[CollectionBatch]: ...


class TikTokAdapter:
    """Maps a normalized search payload onto domain records.

    This is still used for fixture-backed/search-provider payloads. Its
    transport is deliberately injected; no working TikTok search route is
    implied by the live comments adapter below.
    """

    name = "tiktok"

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def search(self, query: str, profile: str) -> list[CollectionBatch]:
        if profile not in SEARCH_PROFILES:
            raise ValueError(f"unknown profile: {profile}")
        cfg = SEARCH_PROFILES[profile]
        batches: list[CollectionBatch] = []
        cursor: str | None = None
        pages = 0
        while pages < cfg["max_pages"]:
            payload, cursor = self._transport(query, cursor, cfg["page_size"])
            if not isinstance(payload, dict):
                raise ValueError("search response must be an object")
            if "videos" not in payload or not isinstance(payload["videos"], list):
                raise ValueError("search response must include a videos list")
            pages += 1
            videos = []
            for raw in payload["videos"]:
                if not isinstance(raw, dict) or raw.get("id") in (None, ""):
                    raise ValueError("search response contains a video without an ID")
                videos.append(self._to_video(raw, cfg["max_comments_per_video"]))
            batches.append(
                CollectionBatch(
                    videos=tuple(videos),
                    pages_fetched=1,
                    meta={"cursor": cursor, "profile": profile},
                )
            )
            if not cursor:
                break
        return batches

    @staticmethod
    def _to_video(raw: dict[str, Any], max_comments: int) -> VideoWithComments:
        video = VideoRecord(
            source="tiktok",
            source_id=str(raw["id"]),
            url=str(raw.get("url") or f"https://www.tiktok.com/@_/video/{raw['id']}"),
            author=raw.get("author"),
            description=raw.get("description"),
            published_at=raw.get("published_at"),
            raw=raw,
        )
        comments = tuple(_comment_record(c) for c in raw.get("comments", [])[:max_comments])
        return VideoWithComments(video=video, comments=comments)


class TikTokCommentClient:
    """Read paginated public comments and reply threads for a supplied video.

    The client keeps cookies in memory, uses the explicitly configured proxy
    or the process's standard proxy environment, retries only bounded transient
    failures, and never logs request URLs, headers, cookies, or response text.
    """

    BASE_URL = "https://www.tiktok.com"
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    MAX_PAGE_SIZE = 20
    TRANSIENT_HTTP_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
    # Fall back to these CA bundles when Python cannot find a usable trust
    # store itself (e.g. a build without certifi). Never disable verification.
    CA_BUNDLE_CANDIDATES = ("/etc/ssl/certs/ca-bundle.crt", "/etc/ssl/cert.pem", "/etc/ssl/certs")

    def __init__(
        self,
        *,
        proxy_url: str | None = None,
        timeout: float = 15.0,
        retries: int = 2,
        retry_delay: float = 0.25,
        max_response_bytes: int = 2_000_000,
        json_fetcher: JsonFetcher | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        if timeout <= 0 or retries < 0 or retry_delay < 0 or max_response_bytes <= 0:
            raise ValueError("timeout/response limit must be positive; retries and delay cannot be negative")
        self.timeout = timeout
        self.retries = retries
        self.retry_delay = retry_delay
        self.max_response_bytes = max_response_bytes
        self._fetch_override = json_fetcher
        self._warmed = json_fetcher is not None
        self._warmup_error: str | None = None
        self._cookies = CookieJar()
        handlers: list[Any] = [urllib.request.HTTPCookieProcessor(self._cookies)]
        if proxy_url:
            handlers.insert(0, urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
        if ssl_context is not None:
            handlers.append(urllib.request.HTTPSHandler(context=ssl_context))
        else:
            context = _tls_context()
            if context is not None:
                handlers.append(urllib.request.HTTPSHandler(context=context))
        self._opener = urllib.request.build_opener(*handlers)

    def _warmup(self) -> str | None:
        """Best-effort cookie seed; returns a bounded error string on failure.

        The warmup only fills a cookie jar. A non-200 or unreachable home page
        must not skip the API call: the comment endpoint can still answer, so
        the outcome is recorded and collection proceeds.
        """
        if self._warmed:
            return self._warmup_error
        self._warmed = True
        req = urllib.request.Request(
            self.BASE_URL + "/",
            headers={"User-Agent": self.USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as response:
                response.read(64_000)
                if not 200 <= response.status < 300:
                    self._warmup_error = f"warmup returned HTTP {response.status}"
        except urllib.error.HTTPError as exc:
            self._warmup_error = f"warmup returned HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            self._warmup_error = f"warmup failed: {type(exc).__name__}"
        return self._warmup_error

    def _fetch_json(self, url: str, referer: str) -> dict[str, Any]:
        if self._fetch_override is not None:
            return self._fetch_override(url, referer, self.timeout)
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": self.USER_AGENT,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": referer,
            },
        )
        with self._opener.open(req, timeout=self.timeout) as response:
            body = response.read(self.max_response_bytes + 1)
            if len(body) > self.max_response_bytes:
                raise RuntimeError("TikTok response exceeded configured byte limit")
        if not body.strip():
            raise RuntimeError("TikTok returned an empty response body")
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise RuntimeError("TikTok returned a non-JSON response") from None
        if not isinstance(payload, dict):
            raise RuntimeError("TikTok returned an unexpected JSON shape")
        status = payload.get("status_code", 0)
        if status not in (0, "0", None):
            raise RuntimeError(f"TikTok API status_code={status}")
        return payload

    def _request_json(self, url: str, referer: str) -> tuple[dict[str, Any] | None, str | None]:
        last_error = "request failed"
        for attempt in range(self.retries + 1):
            try:
                return self._fetch_json(url, referer), None
            except urllib.error.HTTPError as exc:
                last_error = f"HTTP {exc.code}"
                if exc.code not in self.TRANSIENT_HTTP_STATUSES:
                    break
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = type(exc).__name__
            except RuntimeError as exc:
                # RuntimeError messages above contain only bounded status/shape
                # descriptions, never response bodies or request credentials.
                last_error = str(exc)
                if "empty response" not in last_error and "non-JSON" not in last_error:
                    break
            if attempt < self.retries:
                time.sleep(min(self.retry_delay * (2**attempt), 2.0))
        return None, last_error

    def fetch_video_comments(
        self,
        aweme_id: str,
        *,
        max_comment_pages: int,
        max_comments: int,
        max_reply_threads: int,
        max_reply_pages_per_thread: int,
        max_replies: int,
        page_size: int = 20,
    ) -> dict[str, Any]:
        """Fetch bounded top-level comments and replies, retaining raw payloads.

        The return value contains ``comments``, ``replies``, sanitized page
        traces, errors and total API page count. Every accepted source comment
        is kept as its complete raw JSON object in those comment lists.
        """
        if not aweme_id.isdigit():
            raise ValueError("video ID must contain only digits")
        for name, value in (
            ("max_comment_pages", max_comment_pages),
            ("max_comments", max_comments),
            ("max_reply_threads", max_reply_threads),
            ("max_reply_pages_per_thread", max_reply_pages_per_thread),
            ("max_replies", max_replies),
            ("page_size", page_size),
        ):
            if value < 0 or (name in {"max_comment_pages", "page_size"} and value == 0):
                raise ValueError(
                    f"{name} must be positive"
                    if name in {"max_comment_pages", "page_size"}
                    else f"{name} cannot be negative"
                )
        page_size = min(page_size, self.MAX_PAGE_SIZE)
        result: dict[str, Any] = {
            "comments": [],
            "replies": [],
            "reply_parent_ids": {},
            "comment_pages": [],
            "reply_pages": [],
            "errors": [],
            "pages_fetched": 0,
        }
        if max_comments == 0:
            return result
        warmup_error = self._warmup()
        result["warmup"] = "ok" if warmup_error is None else warmup_error
        referer = f"{self.BASE_URL}/@tiktok/video/{aweme_id}"
        seen: set[str] = set()
        cursor: int | str = 0
        for page_index in range(max_comment_pages):
            params = {"aweme_id": aweme_id, "count": page_size, "cursor": cursor, "aid": 1988, "msToken": ""}
            url = f"{self.BASE_URL}/api/comment/list/?{urllib.parse.urlencode(params)}"
            payload, error = self._request_json(url, referer)
            trace: dict[str, Any] = {"page": page_index, "cursor_in": cursor}
            result["pages_fetched"] += 1
            if error or payload is None:
                trace["error"] = error or "response unavailable"
                result["comment_pages"].append(trace)
                result["errors"].append(f"comment page {page_index}: {trace['error']}")
                break
            raw_comments = payload.get("comments")
            if not isinstance(raw_comments, list):
                trace["error"] = "comments field was not a list"
                if raw_comments is not None:
                    trace["returned"] = "invalid"
                result["errors"].append(f"comment page {page_index}: comments field was not a list")
                result["comment_pages"].append(trace)
                break
            next_cursor = payload.get("cursor")
            has_more = bool(payload.get("has_more"))
            trace.update({"cursor_out": next_cursor, "has_more": has_more, "returned": len(raw_comments)})
            result["comment_pages"].append(trace)
            added = 0
            for raw in raw_comments:
                if not isinstance(raw, dict):
                    result["errors"].append(f"comment page {page_index}: ignored non-object comment")
                    continue
                source_id = _source_comment_id(raw)
                if source_id in seen:
                    continue
                seen.add(source_id)
                result["comments"].append(raw)
                added += 1
                if len(result["comments"]) >= max_comments:
                    break
            trace["unique_added"] = added
            if not raw_comments and has_more:
                result["errors"].append(f"comment page {page_index}: empty page while has_more=true")
                break
            if len(result["comments"]) >= max_comments:
                if has_more:
                    result["errors"].append(f"comment collection capped at {max_comments} comments")
                break
            if not has_more or not raw_comments:
                break
            if next_cursor is None or str(next_cursor) == str(cursor):
                result["errors"].append(f"comment page {page_index}: cursor did not advance")
                break
            if page_index + 1 >= max_comment_pages:
                result["errors"].append(f"comment collection capped at {max_comment_pages} pages")
                break
            cursor = next_cursor

        roots = result["comments"]
        reply_roots = [c for c in roots if _as_int(c.get("reply_comment_total")) > 0]
        for root_index, root in enumerate(reply_roots[:max_reply_threads]):
            if len(result["replies"]) >= max_replies:
                break
            parent_id = _source_comment_id(root)
            reply_cursor: int | str = 0
            for reply_index in range(max_reply_pages_per_thread):
                remaining = max_replies - len(result["replies"])
                params = {
                    "item_id": aweme_id,
                    "comment_id": parent_id,
                    "count": min(page_size, remaining),
                    "cursor": reply_cursor,
                    "aid": 1988,
                    "msToken": "",
                }
                url = f"{self.BASE_URL}/api/comment/list/reply/?{urllib.parse.urlencode(params)}"
                payload, error = self._request_json(url, referer)
                trace = {"root_comment_id": parent_id, "page": reply_index, "cursor_in": reply_cursor}
                result["pages_fetched"] += 1
                if error or payload is None:
                    trace["error"] = error or "response unavailable"
                    result["reply_pages"].append(trace)
                    result["errors"].append(f"reply thread {root_index} page {reply_index}: {trace['error']}")
                    break
                raw_replies = payload.get("comments")
                if not isinstance(raw_replies, list):
                    trace["error"] = "comments field was not a list"
                    if raw_replies is not None:
                        trace["returned"] = "invalid"
                    result["errors"].append(
                        f"reply thread {root_index} page {reply_index}: comments field was not a list"
                    )
                    result["reply_pages"].append(trace)
                    break
                next_cursor = payload.get("cursor")
                has_more = bool(payload.get("has_more"))
                trace.update({"cursor_out": next_cursor, "has_more": has_more, "returned": len(raw_replies)})
                result["reply_pages"].append(trace)
                added = 0
                for raw in raw_replies:
                    if not isinstance(raw, dict):
                        result["errors"].append(
                            f"reply thread {root_index} page {reply_index}: ignored non-object reply"
                        )
                        continue
                    source_id = _source_comment_id(raw)
                    if source_id in seen:
                        continue
                    seen.add(source_id)
                    result["replies"].append(raw)
                    result["reply_parent_ids"][source_id] = parent_id
                    added += 1
                    if len(result["replies"]) >= max_replies:
                        break
                trace["unique_added"] = added
                if not raw_replies and has_more:
                    result["errors"].append(
                        f"reply thread {root_index} page {reply_index}: empty page while has_more=true"
                    )
                    break
                if len(result["replies"]) >= max_replies:
                    if has_more:
                        result["errors"].append(f"reply collection capped at {max_replies} replies")
                    break
                if not has_more or not raw_replies:
                    break
                if next_cursor is None or str(next_cursor) == str(reply_cursor):
                    result["errors"].append(
                        f"reply thread {root_index} page {reply_index}: cursor did not advance"
                    )
                    break
                if reply_index + 1 >= max_reply_pages_per_thread:
                    result["errors"].append(
                        f"reply thread {root_index} capped at {max_reply_pages_per_thread} pages"
                    )
                    break
                reply_cursor = next_cursor
        result["reply_threads_seen"] = min(len(reply_roots), max_reply_threads)
        if len(reply_roots) > max_reply_threads:
            result["errors"].append(
                f"reply collection capped at {max_reply_threads} threads ({len(reply_roots)} eligible)"
            )
        return result


class TikTokCommentsAdapter:
    """Collect comments/replies for one known video ID through TikTok's API."""

    name = "tiktok"

    def __init__(
        self,
        client: TikTokCommentClient | None = None,
        *,
        max_comment_pages: int | None = None,
        max_reply_threads: int | None = None,
        max_reply_pages_per_thread: int | None = None,
    ) -> None:
        for name, value in (
            ("max_comment_pages", max_comment_pages),
            ("max_reply_threads", max_reply_threads),
            ("max_reply_pages_per_thread", max_reply_pages_per_thread),
        ):
            if value is not None and value <= 0:
                raise ValueError(f"{name} must be positive")
        self._client = client or TikTokCommentClient(
            proxy_url=os.environ.get("TIKTOK_PROXY_URL") or None,
        )
        self._max_comment_pages = max_comment_pages
        self._max_reply_threads = max_reply_threads
        self._max_reply_pages_per_thread = max_reply_pages_per_thread

    def search(self, query: str, profile: str) -> list[CollectionBatch]:
        if profile not in SEARCH_PROFILES:
            raise ValueError(f"unknown profile: {profile}")
        aweme_id = query.strip()
        if not aweme_id.isdigit():
            raise ValueError("query must be a numeric TikTok video ID for comment collection")
        cfg = SEARCH_PROFILES[profile]
        page_limit = min(self._max_comment_pages or cfg["max_comment_pages"], cfg["max_comment_pages"])
        collected = self._client.fetch_video_comments(
            aweme_id,
            max_comment_pages=page_limit,
            max_comments=cfg["max_comments_per_video"],
            max_reply_threads=min(
                self._max_reply_threads or cfg["max_reply_threads"], cfg["max_reply_threads"]
            ),
            max_reply_pages_per_thread=min(
                self._max_reply_pages_per_thread or cfg["max_reply_pages_per_thread"],
                cfg["max_reply_pages_per_thread"],
            ),
            max_replies=cfg["max_replies_per_video"],
        )
        video = VideoRecord(
            source="tiktok",
            source_id=aweme_id,
            url=f"https://www.tiktok.com/@_/video/{aweme_id}",
            raw={"id": aweme_id, "collection_method": "public_comment_list_api"},
        )
        comments = tuple(_comment_record(c) for c in collected["comments"])
        replies = tuple(
            _comment_record(c, fallback_parent_id=collected["reply_parent_ids"].get(_source_comment_id(c)))
            for c in collected["replies"]
        )
        trace = {
            key: value
            for key, value in collected.items()
            if key not in {"comments", "replies", "reply_parent_ids", "errors"}
        }
        return [
            CollectionBatch(
                videos=(VideoWithComments(video=video, comments=comments + replies),),
                pages_fetched=collected["pages_fetched"],
                errors=tuple(collected["errors"]),
                meta={"profile": profile, "video_id": aweme_id, "comment_collection": trace},
            )
        ]


class FixtureTransport:
    """Replays a JSON fixture file. Local only; never performs network I/O."""

    def __init__(self, path: str | Path) -> None:
        self._data = json.loads(Path(path).read_text(encoding="utf-8"))

    def __call__(self, query: str, cursor: str | None, limit: int) -> tuple[dict[str, Any], str | None]:
        pages = self._data.get("pages", [])
        index = 0 if cursor is None else int(cursor)
        if index >= len(pages):
            return {"videos": []}, None
        next_cursor = str(index + 1) if index + 1 < len(pages) else None
        return pages[index], next_cursor


def _tls_context() -> ssl.SSLContext | None:
    """Use a discovered system CA bundle without disabling certificate checks."""
    try:
        context = ssl.create_default_context()
        if context.get_ca_certs():
            return context
    except (OSError, ssl.SSLError):
        pass
    for candidate in TikTokCommentClient.CA_BUNDLE_CANDIDATES:
        try:
            context = ssl.create_default_context(cafile=candidate)
            if context.get_ca_certs():
                return context
        except (OSError, ssl.SSLError):
            continue
    return None


def _comment_record(raw: dict[str, Any], fallback_parent_id: str | None = None) -> CommentRecord:
    user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
    parent = (
        _nonzero_id(raw.get("reply_to_reply_id")) or _nonzero_id(raw.get("reply_id")) or fallback_parent_id
    )
    return CommentRecord(
        source_id=_source_comment_id(raw),
        text=str(raw.get("text") or ""),
        author=user.get("unique_id") or user.get("nickname") or raw.get("author"),
        parent_source_id=parent,
        like_count=_optional_int(raw.get("digg_count", raw.get("like_count"))),
        published_at=_timestamp(raw.get("create_time", raw.get("published_at"))),
        raw=raw,
    )


def _source_comment_id(raw: dict[str, Any]) -> str:
    value = raw.get("cid", raw.get("id", raw.get("source_id")))
    if value not in (None, ""):
        return str(value)
    stable = json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str)
    return "missing-cid:" + hashlib.sha256(stable.encode("utf-8")).hexdigest()[:20]


def _nonzero_id(value: Any) -> str | None:
    if value in (None, "", 0, "0"):
        return None
    return str(value)


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _optional_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _timestamp(value: Any) -> str | None:
    if value in (None, ""):
        return None
    try:
        timestamp = float(value)
        if timestamp > 10_000_000_000:
            timestamp /= 1000
        return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return str(value)
