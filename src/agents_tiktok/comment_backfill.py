"""Internal, bounded, resumable TikTok comment backfill for stored video IDs.

This path enriches already-stored TikTok videos with public comment pages when
keyword search is unavailable (e.g. HTTP 403). It is deliberately not exposed
through the HTTP API, MCP or the public read-only UI: it is an operator-only
CLI surface that requires explicit ``--live`` opt-in.

Guarantees
----------
* **TikTok-only and stored-only**: candidates are existing ``video`` rows with
  ``source = 'tiktok'`` whose ``source_id`` is a numeric public TikTok aweme ID.
  Anything else is rejected before a request is made.
* **One active backfill per database**: the single-active file lock is bound to
  the SQLite database file (a sidecar next to the DB), never to the operator's
  checkpoint path, so a different ``--checkpoint`` cannot start a second run.
* **Hard limits**: 620 API pages (top-level and reply pages combined), 30,000
  accepted comments (top-level and replies combined), 30 minutes of wall-clock
  time including in-flight requests and inter-request pacing, at most 1,000
  comments per video, at most 20 top-level pages and 20 replies per video.
  Defaults can be lowered, never raised above these caps.
* **Paced**: at least ``min_request_interval`` (>= 1.0s) between any two API
  requests, including retries, warmup and across resume; the time of the last
  finished request is stored in the checkpoint.
* **Time-bounded**: each request's socket timeout is shrunk to the remaining
  wall-clock budget and the budget is re-checked before every request, every
  retry and after every page.
* **Resumable and idempotent**: a JSON checkpoint is written atomically after
  every page (and before every request attempt). It stores the top-level
  cursor, the reply queue (root comment ID, reply cursor, pages used) and the
  last request timestamp. Re-running with the same checkpoint resumes at the
  last durable cursor; a crash can at worst replay one page, and repository
  upserts plus the per-video seen-comment set make that replay idempotent.
* **Replies**: after a top-level page, root comments that report replies
  (``reply_comment_total > 0``) are queued and fetched through
  ``/api/comment/list/reply/`` with ``item_id``, ``comment_id``, ``count`` and
  ``cursor``. The root comment ID is stored as the reply's parent, and reply
  pages/comments count under the same global page, comment and time budgets.
* **Provenance and evidence preserved**: every accepted page is ingested via
  :meth:`Repository.ingest_batch`, so comments/evidence keep the run link,
  source URL, raw payload and reply parent link. Existing ``video.raw_json``
  is never rewritten (the unchanged video hash makes the upsert a no-op).
* **Per-page coverage metadata**: a bounded trace (last 64 pages) with
  kind/video/parent/cursor_in/cursor_out/has_more/returned/unique_added/
  error is stored in the checkpoint and the run metadata.
* **403/challenge handling**: an HTTP 403 status (regardless of reason text), a
  CAPTCHA or challenge response is a non-retryable stop for the whole backfill,
  recorded with a bounded error and the durable checkpoint; transient errors
  (including truncated reads such as ``IncompleteRead`` and dropped connections
  such as ``RemoteDisconnected``/connection reset) retry with bounded backoff.
* **Malformed payloads are isolated**: a page whose ``comments`` field is not a
  list is a recorded failure for that page only. Nothing from it is inserted;
  the reply thread or video is skipped and the run continues with remaining
  queued work. The run finishes as ``partial`` with failures in its report and
  provenance instead of aborting the job.

The API client is injectable (:class:`CommentPageFetcher` / ``client=``) so all
tests run fully offline.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .db import transaction
from .models import CommentRecord, VideoRecord
from .repository import Repository, utcnow
from .sources import TikTokCommentClient, _comment_record

BACKFILL_PROFILE = "very_deep"
BACKFILL_SOURCE = "tiktok"
BACKFILL_CHECKPOINT_VERSION = 2
BACKFILL_RUN_MODE = "tiktok_comment_backfill"

# Hard ceilings. Operator options may reduce these, never exceed them.
MAX_API_PAGES = 620
MAX_TOTAL_COMMENTS = 30_000
MAX_ELAPSED_SECONDS = 1800.0
MAX_COMMENTS_PER_VIDEO = 1_000
MAX_PAGES_PER_VIDEO = 20
MAX_REPLY_PAGES_PER_VIDEO = 20
MIN_REQUEST_INTERVAL = 1.0
MAX_REQUEST_INTERVAL = 60.0
MAX_RETRIES = 2
MAX_TIMEOUT_SECONDS = 60.0
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_TRACE = 64
MAX_TRACE_ERROR_CHARS = 160

TRANSIENT_HTTP_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
BLOCK_TOKENS = ("captcha", "challenge", "forbidden", "http 403", "status 403", "status_code=403")
# Transport-level read/connection faults that leave no valid page behind and
# are safe to retry within the existing bounded retry/pacing/deadline budget.
TRANSIENT_TRANSPORT_ERRORS = (
    http.client.IncompleteRead,
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
)


class BackfillError(RuntimeError):
    """A bounded, non-retryable backfill failure (e.g. 403/challenge)."""


class ActiveBackfillExists(RuntimeError):
    """Another backfill process holds the single-active lock."""


class CommentPageFetcher(Protocol):
    """Injected page source: fetch one top-level or reply comment page."""

    def fetch_page(self, video_id: str, cursor: int, count: int) -> dict[str, Any]: ...

    def fetch_reply_page(
        self, video_id: str, parent_id: str, cursor: int, count: int
    ) -> dict[str, Any]: ...


class _FetcherError(RuntimeError):
    """Wraps a client exception (keeping its class) so timeouts stay bounded."""


@dataclass(frozen=True)
class BackfillLimits:
    max_api_pages: int = MAX_API_PAGES
    max_total_comments: int = MAX_TOTAL_COMMENTS
    max_elapsed_seconds: float = MAX_ELAPSED_SECONDS
    max_comments_per_video: int = MAX_COMMENTS_PER_VIDEO
    max_pages_per_video: int = MAX_PAGES_PER_VIDEO
    max_replies_per_video: int = MAX_REPLY_PAGES_PER_VIDEO
    page_size: int = DEFAULT_PAGE_SIZE
    min_request_interval: float = MIN_REQUEST_INTERVAL
    max_retries: int = MAX_RETRIES
    retry_base_seconds: float = 1.0
    request_timeout: float = 15.0

    def validated(self) -> BackfillLimits:
        """Clamp/reject so no caller can exceed the hard ceilings."""
        if not 1 <= self.max_api_pages <= MAX_API_PAGES:
            raise ValueError(f"max_api_pages must be between 1 and {MAX_API_PAGES}")
        if not 0 <= self.max_total_comments <= MAX_TOTAL_COMMENTS:
            raise ValueError(f"max_total_comments must be between 0 and {MAX_TOTAL_COMMENTS}")
        if not 0 < self.max_elapsed_seconds <= MAX_ELAPSED_SECONDS:
            raise ValueError(f"max_elapsed_seconds must be positive and <= {MAX_ELAPSED_SECONDS:g}")
        if not 1 <= self.max_comments_per_video <= MAX_COMMENTS_PER_VIDEO:
            raise ValueError(f"max_comments_per_video must be between 1 and {MAX_COMMENTS_PER_VIDEO}")
        if not 1 <= self.max_pages_per_video <= MAX_PAGES_PER_VIDEO:
            raise ValueError(f"max_pages_per_video must be between 1 and {MAX_PAGES_PER_VIDEO}")
        if not 0 <= self.max_replies_per_video <= MAX_REPLY_PAGES_PER_VIDEO:
            raise ValueError(f"max_replies_per_video must be between 0 and {MAX_REPLY_PAGES_PER_VIDEO}")
        if not 1 <= self.page_size <= DEFAULT_PAGE_SIZE:
            raise ValueError(f"page_size must be between 1 and {DEFAULT_PAGE_SIZE}")
        if not MIN_REQUEST_INTERVAL <= self.min_request_interval <= MAX_REQUEST_INTERVAL:
            raise ValueError(
                f"min_request_interval must be between {MIN_REQUEST_INTERVAL:g} and {MAX_REQUEST_INTERVAL:g}"
            )
        if not 0 <= self.max_retries <= MAX_RETRIES:
            raise ValueError(f"max_retries must be between 0 and {MAX_RETRIES}")
        if self.retry_base_seconds < 0:
            raise ValueError("retry_base_seconds cannot be negative")
        if not 0 < self.request_timeout <= MAX_TIMEOUT_SECONDS:
            raise ValueError(f"request_timeout must be positive and <= {MAX_TIMEOUT_SECONDS:g}")
        return self

    def as_dict(self) -> dict[str, Any]:
        return {
            "max_api_pages": self.max_api_pages,
            "max_total_comments": self.max_total_comments,
            "max_elapsed_seconds": self.max_elapsed_seconds,
            "max_comments_per_video": self.max_comments_per_video,
            "max_pages_per_video": self.max_pages_per_video,
            "max_replies_per_video": self.max_replies_per_video,
            "page_size": self.page_size,
            "min_request_interval": self.min_request_interval,
            "max_retries": self.max_retries,
            "request_timeout": self.request_timeout,
        }


def is_public_tiktok_video_id(value: Any) -> bool:
    """True only for a plausible numeric TikTok aweme ID (5-25 digits)."""
    text = str(value)
    return text.isdigit() and 5 <= len(text) <= 25


def _is_public_comment_id(value: Any) -> bool:
    text = str(value)
    return text.isdigit() and 1 <= len(text) <= 30


def _parse_comments_response(body: bytes) -> dict[str, Any]:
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
    if "comments" not in payload:
        raise RuntimeError("TikTok comments JSON is missing the comments list")
    return payload


class _HttpCommentPageClient:
    """Default live client: public TikTok comment endpoints, one page per call.

    The proxy is read only from ``TIKTOK_PROXY_URL`` (never from argv) and the
    warmup cookie seed is done once through the shared :class:`TikTokCommentClient`
    so all requests share its opener and proxy configuration.
    """

    BASE_URL = TikTokCommentClient.BASE_URL
    USER_AGENT = TikTokCommentClient.USER_AGENT
    MAX_BYTES = 2_000_000

    def __init__(self, *, proxy_url: str | None = None, timeout: float = 15.0) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.timeout = min(float(timeout), MAX_TIMEOUT_SECONDS)
        self._cookie_jar_client = TikTokCommentClient(proxy_url=proxy_url, timeout=self.timeout, retries=0)

    def _warmup(self) -> None:
        # Best-effort cookie seed; never blocks the comment request.
        self._cookie_jar_client._warmup()

    def _get_json(self, url: str, video_id: str, timeout: float | None = None) -> dict[str, Any]:
        effective_timeout = min(timeout if timeout is not None else self.timeout, self.timeout)
        if effective_timeout <= 0:
            raise TimeoutError("remaining wall-clock budget exhausted before request")
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": self.USER_AGENT,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": f"{self.BASE_URL}/@tiktok/video/{video_id}",
            },
        )
        with self._cookie_jar_client._opener.open(req, timeout=effective_timeout) as response:
            body = response.read(self.MAX_BYTES + 1)
            if len(body) > self.MAX_BYTES:
                raise RuntimeError("TikTok response exceeded configured byte limit")
        return _parse_comments_response(body)

    def fetch_page(
        self, video_id: str, cursor: int, count: int, *, timeout: float | None = None
    ) -> dict[str, Any]:
        if not is_public_tiktok_video_id(video_id):
            raise ValueError("video ID must be a numeric public TikTok ID")
        params = {
            "aweme_id": video_id,
            "count": count,
            "cursor": cursor,
            "aid": 1988,
            "msToken": "",
        }
        url = f"{self.BASE_URL}/api/comment/list/?{urllib.parse.urlencode(params)}"
        return self._get_json(url, video_id, timeout=timeout)

    def fetch_reply_page(
        self,
        video_id: str,
        parent_id: str,
        cursor: int,
        count: int,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if not is_public_tiktok_video_id(video_id):
            raise ValueError("video ID must be a numeric public TikTok ID")
        if not _is_public_comment_id(parent_id):
            raise ValueError("reply parent ID must be a numeric TikTok comment ID")
        params = {
            "item_id": video_id,
            "comment_id": parent_id,
            "count": count,
            "cursor": cursor,
            "aid": 1988,
            "msToken": "",
        }
        url = f"{self.BASE_URL}/api/comment/list/reply/?{urllib.parse.urlencode(params)}"
        return self._get_json(url, video_id, timeout=timeout)


@dataclass
class BackfillReport:
    run_id: int
    status: str
    stop_reason: str | None
    api_pages: int
    api_attempts: int
    top_level_pages: int
    reply_pages: int
    videos_total: int
    videos_processed: int
    comments_accepted: int
    replies_accepted: int
    comments_inserted: int
    comments_updated: int
    comments_unchanged: int
    evidence_created: int
    elapsed_seconds: float
    checkpoint_path: str
    errors: list[str]
    invalid_pages: int = 0
    failed_videos: list[str] | None = None
    failed_replies: list[dict[str, Any]] | None = None
    payload_failures: list[dict[str, Any]] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "stop_reason": self.stop_reason,
            "profile": BACKFILL_PROFILE,
            "run_mode": BACKFILL_RUN_MODE,
            "api_pages": self.api_pages,
            "api_attempts": self.api_attempts,
            "top_level_pages": self.top_level_pages,
            "reply_pages": self.reply_pages,
            "videos_total": self.videos_total,
            "videos_processed": self.videos_processed,
            "comments_accepted": self.comments_accepted,
            "replies_accepted": self.replies_accepted,
            "comments_inserted": self.comments_inserted,
            "comments_updated": self.comments_updated,
            "comments_unchanged": self.comments_unchanged,
            "evidence_created": self.evidence_created,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "checkpoint_path": self.checkpoint_path,
            "errors": self.errors,
            "invalid_pages": self.invalid_pages,
            "failed_videos": list(self.failed_videos or []),
            "failed_replies": list(self.failed_replies or []),
            "payload_failures": list(self.payload_failures or []),
            "coverage_note": (
                "Bounded public comment backfill (top-level comments plus queued reply "
                "threads); skipped malformed pages are reported in errors/failed_videos; "
                "not a claim of complete TikTok coverage."
            ),
        }


class TikTokCommentBackfill:
    """Bounded, resumable backfill over stored TikTok video rows."""

    name = BACKFILL_SOURCE

    def __init__(
        self,
        conn: sqlite3.Connection,
        client: CommentPageFetcher | None = None,
        *,
        limits: BackfillLimits | None = None,
        checkpoint_path: str | Path | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Any] = time.sleep,
        timeout: float = 15.0,
    ) -> None:
        self.conn = conn
        self.limits = (limits or BackfillLimits()).validated()
        self._clock = clock
        self._sleep = sleep
        self._client = client
        if client is None:
            # Proxy configuration is intentionally env-only; never accept a
            # credential-bearing proxy URL through the CLI/argv.
            self._client = _HttpCommentPageClient(
                proxy_url=os.environ.get("TIKTOK_PROXY_URL") or None,
                timeout=min(timeout, self.limits.request_timeout, MAX_TIMEOUT_SECONDS),
            )
        self._checkpoint_path = (
            Path(checkpoint_path) if checkpoint_path is not None else _default_checkpoint_path(conn)
        )
        # The single-active lock is bound to the SQLite database, not to the
        # operator-supplied checkpoint path, so a different --checkpoint can
        # never bypass the one-active-process guarantee for the same DB.
        self._lock_path = _db_lock_path(conn, self._checkpoint_path)

    # ------------------------------------------------------------ discovery
    def candidate_video_ids(self) -> list[str]:
        """Existing stored TikTok video IDs eligible for comment backfill."""
        rows = self.conn.execute(
            "SELECT source_id FROM video WHERE source = ? ORDER BY id",
            (BACKFILL_SOURCE,),
        ).fetchall()
        seen: set[str] = set()
        candidates: list[str] = []
        for row in rows:
            source_id = str(row["source_id"])
            if source_id in seen or not is_public_tiktok_video_id(source_id):
                continue
            seen.add(source_id)
            candidates.append(source_id)
        return candidates

    # ---------------------------------------------------------------- lock
    def _acquire_lock(self) -> Any:
        import fcntl

        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self._lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            raise ActiveBackfillExists(f"another TikTok comment backfill holds {self._lock_path}") from None
        return handle

    # ---------------------------------------------------------- checkpoint
    def _load_checkpoint(self, signature: str) -> dict[str, Any] | None:
        path = self._checkpoint_path
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"cannot read backfill checkpoint {path}: {type(exc).__name__}") from None
        if not isinstance(data, dict) or data.get("version") != BACKFILL_CHECKPOINT_VERSION:
            raise ValueError("backfill checkpoint has an unsupported version")
        if data.get("signature") != signature:
            raise ValueError("backfill checkpoint does not match the stored corpus/limits signature")
        if data.get("status") == "complete":
            return data
        if not isinstance(data.get("video_index"), int):
            raise ValueError("backfill checkpoint is missing its video index")
        return data

    def _write_checkpoint(self, checkpoint: dict[str, Any]) -> None:
        path = self._checkpoint_path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(checkpoint, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)

    # ------------------------------------------------------------- run loop
    def run(self, *, run_id: int | None = None) -> BackfillReport:
        lock = self._acquire_lock()
        try:
            return self._run_locked(run_id=run_id)
        finally:
            try:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            finally:
                lock.close()

    def _run_locked(self, *, run_id: int | None) -> BackfillReport:
        repo = Repository(self.conn)
        candidates = self.candidate_video_ids()
        signature = _backfill_signature(candidates, self.limits, self._client_signature())
        signature_changed = False
        try:
            state = self._load_checkpoint(signature)
        except ValueError:
            # Corpus/limits changed since the last checkpoint: start a new
            # checkpoint file identity rather than reusing stale cursors.
            signature_changed = True
            state = None
        if state is None:
            state = _new_state(signature, candidates, run_id)
        _normalize_state(state)
        self._write_checkpoint(_durable(state))
        started = self._clock()
        state["_segment_started"] = started
        last_request_unix = state.get("last_request_unix")
        if isinstance(last_request_unix, (int, float)):
            wall_age = time.time() - float(last_request_unix)
            # Reconstruct a process-local monotonic timestamp from the durable
            # wall-clock completion time. If the wall clock moved backwards,
            # conservatively wait the full interval.
            state["_last_request"] = self._clock() - max(0.0, wall_age)

        def elapsed_now() -> float:
            return (
                float(state["elapsed_seconds"])
                + max(0.0, self._clock() - float(state["_segment_started"]))
            )

        def remaining_time() -> float:
            return self.limits.max_elapsed_seconds - elapsed_now()

        def checkpoint(reason: str | None = None) -> dict[str, Any]:
            now = self._clock()
            state["elapsed_seconds"] = float(state["elapsed_seconds"]) + max(
                0.0, now - float(state["_segment_started"])
            )
            state["_segment_started"] = now
            if reason:
                state["stop_reason"] = reason
            snapshot = _durable(state)
            self._write_checkpoint(snapshot)
            return snapshot

        if run_id is None:
            run_id = state.get("run_id")
        if run_id is None:
            run_id = repo.start_run(
                BACKFILL_SOURCE,
                query="tiktok-stored-videos",
                profile=BACKFILL_PROFILE,
                meta={
                    "run_mode": BACKFILL_RUN_MODE,
                    "backfill": {
                        "limits": self.limits.as_dict(),
                        "videos_total": len(candidates),
                        "resumed": not signature_changed
                        and not bool(
                            state["api_pages"] == 0
                            and state["video_index"] == 0
                            and not state.get("reply_queue")
                        ),
                        "checkpoint_path": str(self._checkpoint_path),
                    },
                    "provenance": {
                        "kind": "live",
                        "strategy": "public_comment_list_api+reply_api",
                        "adapter": "tiktok_comment_backfill",
                    },
                },
            )
        state["run_id"] = run_id
        existing_run = repo.get_run(run_id)
        if existing_run is not None and existing_run["status"] in {"partial", "failed", "cancelled"}:
            with transaction(self.conn):
                self.conn.execute(
                    "UPDATE collection_run SET status = 'running', finished_at = NULL, error = NULL "
                    "WHERE id = ? AND status IN ('partial','failed','cancelled')",
                    (run_id,),
                )
        self._write_checkpoint(_durable(state))

        status = "succeeded"
        error_text: str | None = None

        def stop(reason: str, new_status: str, message: str | None = None) -> None:
            nonlocal status, error_text
            error_text = message
            status, error_text = self._finish(state, checkpoint, reason, new_status, message)

        try:
            while True:
                if int(state["video_index"]) >= len(state["video_ids"]):
                    stop("videos_exhausted", status)
                    break
                if int(state["api_pages"]) >= self.limits.max_api_pages:
                    stop("max_api_pages", status)
                    break
                if remaining_time() <= 0:
                    stop("max_elapsed_seconds", status)
                    break
                if int(state["accepted_total"]) >= self.limits.max_total_comments:
                    stop("max_total_comments", status)
                    break
                if int(state["video_pages"]) >= self.limits.max_pages_per_video:
                    if state.get("reply_queue"):
                        state["errors"].append(
                            f"video {state['video_ids'][int(state['video_index'])]} "
                            f"hit the {self.limits.max_pages_per_video}-page per-video cap "
                            "with reply work queued"
                        )
                        state["reply_queue"] = []
                    self._advance_video(state)
                    checkpoint()
                    continue
                if self._video_done(state):
                    self._advance_video(state)
                    checkpoint()
                    continue

                video_id = str(state["video_ids"][int(state["video_index"])])
                is_reply = False
                parent_id: str | None = None
                if state.get("reply_queue"):
                    head = state["reply_queue"][0]
                    parent_id = str(head.get("parent_id", ""))
                    if not _is_public_comment_id(parent_id) or int(head.get("pages", 0)) >= min(
                        self.limits.max_pages_per_video, self.limits.max_replies_per_video
                    ):
                        # Invalid or exhausted reply thread; move on without a request.
                        state["reply_queue"].pop(0)
                        checkpoint()
                        continue
                    is_reply = True
                    cursor = int(head.get("cursor", 0))
                elif int(state["top_pages"]) >= self.limits.max_pages_per_video:
                    self._advance_video(state)
                    checkpoint()
                    continue
                else:
                    cursor = int(state["cursor"])

                remaining_total = self.limits.max_total_comments - int(state["accepted_total"])
                remaining_video = self.limits.max_comments_per_video - int(
                    state.get("video_accepted", {}).get(video_id, 0)
                )
                count = min(self.limits.page_size, remaining_total, remaining_video)
                if count <= 0:
                    stop("max_total_comments", status)
                    break

                try:
                    if is_reply:
                        payload = self._request_page(
                            state,
                            "reply",
                            video_id,
                            cursor,
                            count,
                            parent_id=parent_id,
                        )
                    else:
                        payload = self._request_page(
                            state, "top", video_id, cursor, count
                        )
                except BackfillError as exc:
                    if "wall-clock budget" in str(exc):
                        stop("max_elapsed_seconds", "partial")
                        break
                    error_text = str(exc)
                    state["errors"].append(error_text)
                    self._append_trace(
                        state,
                        {
                            "kind": "reply" if is_reply else "top",
                            "video_id": video_id,
                            "parent_id": parent_id,
                            "cursor_in": cursor,
                            "error": error_text[:MAX_TRACE_ERROR_CHARS],
                        },
                    )
                    self._finish(state, checkpoint, "blocked", "failed", error_text)
                    status = "failed"
                    break
                except Exception as exc:  # noqa: BLE001 - bounded retries already applied
                    error_text = f"{type(exc).__name__}: {str(exc)[:300]}"
                    state["errors"].append(error_text)
                    self._append_trace(
                        state,
                        {
                            "kind": "reply" if is_reply else "top",
                            "video_id": video_id,
                            "parent_id": parent_id,
                            "cursor_in": cursor,
                            "error": error_text[:MAX_TRACE_ERROR_CHARS],
                        },
                    )
                    self._finish(state, checkpoint, "request_failed", "failed", error_text)
                    status = "failed"
                    break

                state["api_pages"] += 1
                raw_comments = payload.get("comments")
                trace: dict[str, Any] = {
                    "kind": "reply" if is_reply else "top",
                    "video_id": video_id,
                    "parent_id": parent_id,
                    "cursor_in": cursor,
                    "returned": len(raw_comments) if isinstance(raw_comments, list) else None,
                    "has_more": bool(payload.get("has_more")),
                    "cursor_out": _safe_cursor(payload.get("cursor"), cursor),
                    "unique_added": 0,
                }
                if not isinstance(raw_comments, list):
                    reason = "comments field was not a list"
                    error_text = (
                        f"video {video_id} reply parent {parent_id} cursor {cursor}: {reason}"
                        if is_reply
                        else f"video {video_id} cursor {cursor}: {reason}"
                    )
                    state["errors"].append(error_text)
                    state["invalid_pages"] += 1
                    failure = {
                        "kind": "reply" if is_reply else "top",
                        "video_id": video_id,
                        "parent_id": parent_id,
                        "cursor": cursor,
                        "reason": reason,
                    }
                    state["payload_failures"].append(failure)
                    trace["error"] = reason
                    if raw_comments is not None:
                        trace["returned"] = "invalid"
                    self._append_trace(state, trace)
                    if is_reply:
                        state["failed_replies"].append(
                            {"video_id": video_id, "parent_id": parent_id, "cursor": cursor}
                        )
                        state["reply_queue"].pop(0)
                    else:
                        if video_id not in state["failed_videos"]:
                            state["failed_videos"].append(video_id)
                        self._advance_video(state)
                    checkpoint()
                    continue
                has_more = bool(payload.get("has_more"))
                next_cursor = _safe_cursor(payload.get("cursor"), cursor)

                seen_in_state = set(state.get("seen_comment_ids", []))
                comments: list[CommentRecord] = []
                new_seen: list[str] = []
                video_accepted = state.setdefault("video_accepted", {})
                video_remaining = self.limits.max_comments_per_video - int(video_accepted.get(video_id, 0))
                total_remaining = self.limits.max_total_comments - int(state["accepted_total"])
                page_accept_limit = max(0, min(video_remaining, total_remaining, count))
                for raw in raw_comments:
                    if not isinstance(raw, dict):
                        continue
                    if len(comments) >= page_accept_limit:
                        break
                    # TikTok's cid permits skipping repeated rows before record conversion. Rows without one
                    # still use _comment_record's canonical fallback ID and the ordinary seen-ID check.
                    raw_cid = raw.get("cid")
                    if raw_cid not in (None, "") and seen_in_state and str(raw_cid) in seen_in_state:
                        continue
                    comment = (
                        _comment_record(raw, fallback_parent_id=parent_id)
                        if is_reply
                        else _comment_record(raw)
                    )
                    if comment.source_id in seen_in_state:
                        continue
                    seen_in_state.add(comment.source_id)
                    new_seen.append(comment.source_id)
                    comments.append(comment)
                accepted = len(comments)
                trace["unique_added"] = accepted
                if new_seen:
                    state["seen_comment_ids"] = sorted(seen_in_state)
                video_accepted[video_id] = int(video_accepted.get(video_id, 0)) + accepted
                video_room_after = self.limits.max_comments_per_video - video_accepted[video_id]

                if comments:
                    inserted, updated, unchanged, evidence = self._ingest_page(
                        repo, run_id, video_id, comments
                    )
                    state["comments_accepted"] += accepted
                    state["accepted_total"] += accepted
                    state["comments_inserted"] += inserted
                    state["comments_updated"] += updated
                    state["comments_unchanged"] += unchanged
                    state["evidence_created"] += evidence
                    if is_reply:
                        state["replies_accepted"] = int(state.get("replies_accepted", 0)) + accepted

                exhausted = not has_more or not raw_comments or next_cursor <= cursor
                hit_video_cap = video_room_after <= 0
                if is_reply:
                    state["reply_pages"] += 1
                    state["video_pages"] += 1
                    head = state["reply_queue"][0]
                    if exhausted or hit_video_cap:
                        state["reply_queue"].pop(0)
                    else:
                        head["cursor"] = next_cursor
                        head["pages"] = int(head.get("pages", 0)) + 1
                else:
                    state["top_pages"] += 1
                    state["top_level_pages"] += 1
                    state["video_pages"] += 1
                    # A reply root must have been accepted on this page. In
                    # particular, do not persist orphan work for raw rows that
                    # fell beyond the per-video/global comment cap or were
                    # duplicates already seen on an earlier page.
                    accepted_ids = {comment.source_id for comment in comments}
                    for raw in raw_comments:
                        if not isinstance(raw, dict):
                            continue
                        if _as_int(raw.get("reply_comment_total")) <= 0:
                            continue
                        root_id = _comment_source_id(raw)
                        if root_id not in accepted_ids or not _is_public_comment_id(root_id):
                            continue
                        if any(item.get("parent_id") == root_id for item in state["reply_queue"]):
                            continue
                        state["reply_queue"].append({"parent_id": root_id, "cursor": 0, "pages": 0})
                    if (
                        exhausted
                        or hit_video_cap
                        or int(state["top_pages"]) >= self.limits.max_pages_per_video
                    ):
                        if not state["reply_queue"]:
                            self._advance_video(state)
                        else:
                            # Top-level pages for this video are finished; reply work
                            # still uses the same current video. Mark it with a flag.
                            state["top_done"] = True
                    else:
                        state["cursor"] = next_cursor
                self._append_trace(state, trace)
                checkpoint()
                if remaining_time() <= 0:
                    stop("max_elapsed_seconds", status)
                    break

            repo.update_progress(
                run_id,
                pages_fetched=int(state["api_pages"]),
                meta={
                    "backfill_progress": _public_progress(state, self.limits),
                    "backfill_checkpoint": _durable(state),
                },
            )
            repo.finish_run(
                run_id,
                status,
                pages_fetched=int(state["api_pages"]),
                error=error_text,
                meta={"backfill_summary": _public_progress(state, self.limits)},
            )
        except BaseException:
            checkpoint("interrupted")
            repo.finish_run(
                run_id,
                "partial" if int(state["api_pages"]) else "failed",
                pages_fetched=int(state["api_pages"]),
                error="interrupted",
            )
            raise

        return BackfillReport(
            run_id=run_id,
            status=status,
            stop_reason=state.get("stop_reason"),
            api_pages=int(state["api_pages"]),
            api_attempts=int(state["api_attempts"]),
            top_level_pages=int(state["top_level_pages"]),
            reply_pages=int(state["reply_pages"]),
            videos_total=len(state["video_ids"]),
            videos_processed=min(int(state["video_index"]), len(state["video_ids"])),
            comments_accepted=int(state["comments_accepted"]),
            replies_accepted=int(state.get("replies_accepted", 0)),
            comments_inserted=int(state["comments_inserted"]),
            comments_updated=int(state["comments_updated"]),
            comments_unchanged=int(state["comments_unchanged"]),
            evidence_created=int(state["evidence_created"]),
            elapsed_seconds=round(
                float(state["elapsed_seconds"]) + max(0.0, self._clock() - float(state["_segment_started"])),
                3,
            ),
            checkpoint_path=str(self._checkpoint_path),
            errors=list(state.get("errors", [])),
            invalid_pages=int(state.get("invalid_pages", 0)),
            failed_videos=list(state.get("failed_videos", [])),
            failed_replies=list(state.get("failed_replies", [])),
            payload_failures=list(state.get("payload_failures", [])),
        )

    def _video_done(self, state: dict[str, Any]) -> bool:
        """True when the current video has no more top-level or reply pages to fetch."""
        video_id = str(state["video_ids"][int(state["video_index"])])
        video_accepted = state.get("video_accepted", {}).get(video_id, 0)
        if int(video_accepted) >= self.limits.max_comments_per_video:
            return True
        if state.get("top_done"):
            return not state.get("reply_queue")
        return not state.get("reply_queue") and int(state["top_pages"]) >= self.limits.max_pages_per_video

    def _finish(
        self,
        state: dict[str, Any],
        checkpoint: Callable[[str | None], dict[str, Any]],
        reason: str,
        status: str,
        error_text: str | None,
    ) -> tuple[str, str | None]:
        if reason == "videos_exhausted":
            # A completed traversal is still partial if malformed pages were
            # skipped; their durable provenance remains in the checkpoint.
            status = "partial" if int(state.get("invalid_pages", 0)) else "succeeded"
        elif status == "succeeded":
            status = "partial"  # hit a hard limit before processing everything
        state["status"] = "complete"
        checkpoint(reason)
        return status, error_text

    def _advance_video(self, state: dict[str, Any]) -> None:
        state["video_index"] = int(state["video_index"]) + 1
        state["cursor"] = 0
        state["top_pages"] = 0
        state["video_pages"] = 0
        state["top_done"] = False
        state["reply_queue"] = []
        state["seen_comment_ids"] = []

    def _append_trace(self, state: dict[str, Any], entry: dict[str, Any]) -> None:
        trace = state.setdefault("page_trace", [])
        trace.append(entry)
        if len(trace) > MAX_PAGE_TRACE:
            del trace[: len(trace) - MAX_PAGE_TRACE]

    def _client_signature(self) -> str:
        # The injectable client identity is not part of the resume signature;
        # only corpus/limits decide compatibility.
        return "injectable"

    def _request_page(
        self,
        state: dict[str, Any],
        kind: str,
        video_id: str,
        cursor: int,
        count: int,
        *,
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(self.limits.max_retries + 1):
            budget_left = self.limits.max_elapsed_seconds - (
                float(state["elapsed_seconds"])
                + max(0.0, self._clock() - float(state["_segment_started"]))
            )
            if budget_left <= 0:
                raise BackfillError("wall-clock budget exhausted before request")
            # Reconstruct the prior request's local monotonic time from the
            # durable wall-clock timestamp loaded by run().
            last_request: float | None = state.get("_last_request")
            if last_request is None and isinstance(state.get("last_request_unix"), (int, float)):
                age = max(0.0, time.time() - float(state["last_request_unix"]))
                last_request = self._clock() - age
            if last_request is not None:
                wait = self.limits.min_request_interval - max(0.0, self._clock() - last_request)
                if wait > 0:
                    if wait >= budget_left:
                        raise BackfillError("wall-clock budget too small for pacing wait")
                    self._sleep(wait)
                    budget_left = self.limits.max_elapsed_seconds - (
                        float(state["elapsed_seconds"])
                        + max(0.0, self._clock() - float(state["_segment_started"]))
                    )
                    if budget_left <= 0:
                        raise BackfillError("wall-clock budget exhausted during pacing wait")
            state["api_attempts"] = int(state["api_attempts"]) + 1
            now = self._clock()
            state["elapsed_seconds"] = float(state["elapsed_seconds"]) + max(
                0.0, now - float(state["_segment_started"])
            )
            state["_segment_started"] = now
            # Persist the attempt before sending it, then compute the timeout
            # from the real budget at the transport boundary. Checkpoint I/O
            # itself may consume time and must not extend the wall-clock cap.
            self._write_checkpoint(_durable(state))
            budget_left = self.limits.max_elapsed_seconds - (
                float(state["elapsed_seconds"])
                + max(0.0, self._clock() - float(state["_segment_started"]))
            )
            if budget_left <= 0:
                raise BackfillError("wall-clock budget exhausted before request")
            request_timeout = min(self.limits.request_timeout, budget_left)
            try:
                if kind == "reply":
                    assert parent_id is not None
                    payload = self._fetch_reply_page(video_id, parent_id, cursor, count, request_timeout)
                else:
                    payload = self._fetch_page(video_id, cursor, count, request_timeout)
                self._mark_request_finished(state)
                if not isinstance(payload, dict):
                    raise BackfillError("source page must be a JSON object")
                status = payload.get("status_code", payload.get("statusCode"))
                if status not in (None, 0, "0"):
                    raise BackfillError(f"TikTok API status_code={status}")
                return payload
            except Exception as exc:  # noqa: BLE001
                self._mark_request_finished(state)
                last_exc = exc
                if _is_block_error(exc):
                    raise BackfillError(_safe_error(exc)) from None
                if attempt >= self.limits.max_retries or not _is_retryable(exc):
                    raise
                delay = min(self.limits.retry_base_seconds * (2**attempt), 8.0)
                budget_left = self.limits.max_elapsed_seconds - (
                    float(state["elapsed_seconds"])
                    + max(0.0, self._clock() - float(state["_segment_started"]))
                )
                if delay >= budget_left:
                    raise BackfillError("wall-clock budget exhausted during retry backoff") from None
                if delay > 0:
                    self._sleep(delay)
        assert last_exc is not None
        raise last_exc

    def _mark_request_finished(self, state: dict[str, Any]) -> None:
        now = self._clock()
        state["elapsed_seconds"] = float(state["elapsed_seconds"]) + max(
            0.0, now - float(state["_segment_started"])
        )
        state["_segment_started"] = now
        state["_last_request"] = now
        state["last_request_unix"] = time.time()
        # Persist completion/pacing immediately: a crash during page parsing
        # must not erase the request interval or wall-clock time already spent.
        self._write_checkpoint(_durable(state))

    # The default HTTP client accepts an explicit per-request timeout so the
    # socket cannot outlive the remaining wall-clock budget. Injected clients
    # keep the simple 3/4-argument protocol used by offline tests.
    def _fetch_page(self, video_id: str, cursor: int, count: int, timeout: float) -> dict[str, Any]:
        fetch = self._client.fetch_page
        try:
            return fetch(video_id, cursor, count, timeout=timeout)  # type: ignore[call-arg]
        except TypeError as exc:
            if "timeout" not in str(exc):
                raise
            return fetch(video_id, cursor, count)

    def _fetch_reply_page(
        self, video_id: str, parent_id: str, cursor: int, count: int, timeout: float
    ) -> dict[str, Any]:
        fetch = self._client.fetch_reply_page
        try:
            return fetch(video_id, parent_id, cursor, count, timeout=timeout)  # type: ignore[call-arg]
        except TypeError as exc:
            if "timeout" not in str(exc):
                raise
            return fetch(video_id, parent_id, cursor, count)

    def _ingest_page(
        self,
        repo: Repository,
        run_id: int,
        video_id: str,
        comments: list[CommentRecord],
    ) -> tuple[int, int, int, int]:
        video_row = self.conn.execute(
            "SELECT url, author, description, published_at, raw_json FROM video "
            "WHERE source = ? AND source_id = ?",
            (BACKFILL_SOURCE, video_id),
        ).fetchone()
        url = video_row["url"] if video_row else f"https://www.tiktok.com/@_/video/{video_id}"
        video = VideoRecord(
            source=BACKFILL_SOURCE,
            source_id=video_id,
            url=str(url),
            author=video_row["author"] if video_row else None,
            description=video_row["description"] if video_row else None,
            published_at=video_row["published_at"] if video_row else None,
            raw={"id": video_id, "collection_method": "public_comment_list_api"},
        )
        inserted = updated = unchanged = evidence_created = 0
        with transaction(self.conn):
            video_result = repo.upsert_video(video)
            if (
                repo.add_evidence(
                    run_id=run_id,
                    object_type="video",
                    object_id=video_result.object_id,
                    source=video.source,
                    source_url=video.url,
                    quote=video.description,
                    locator=f"video:{video.source_id}",
                )
                is not None
            ):
                evidence_created += 1

            if comments:
                comment_ids = [comment.source_id for comment in comments]
                placeholders = ",".join("?" for _ in comment_ids)
                existing_rows = self.conn.execute(
                    f"SELECT source_id FROM comment WHERE video_id = ? AND source_id IN ({placeholders})",
                    (video_result.object_id, *comment_ids),
                ).fetchall()
                existing_ids = {str(row["source_id"]) for row in existing_rows}
                new_comments = [comment for comment in comments if comment.source_id not in existing_ids]

                # Existing rows retain Repository's precise update/hash/volatile-like
                # count semantics. New rows are known absent under this IMMEDIATE
                # transaction, so persist them and their evidence in bounded batches
                # rather than issuing two lookups/writes per comment from Python.
                for comment in comments:
                    if comment.source_id not in existing_ids:
                        continue
                    result = repo.upsert_comment(video_result.object_id, comment)
                    if result.action == "inserted":
                        inserted += 1
                    elif result.action == "updated":
                        updated += 1
                    else:
                        unchanged += 1
                    if (
                        repo.add_evidence(
                            run_id=run_id,
                            object_type="comment",
                            object_id=result.object_id,
                            source=video.source,
                            source_url=video.url,
                            quote=comment.text,
                            locator=f"comment:{comment.source_id}",
                        )
                        is not None
                    ):
                        evidence_created += 1

                if new_comments:
                    insert_rows = [
                        (
                            video_result.object_id,
                            comment.source_id,
                            comment.parent_source_id,
                            comment.author,
                            comment.text,
                            comment.like_count,
                            comment.published_at,
                            utcnow(),
                            json.dumps(comment.raw, ensure_ascii=False, sort_keys=True, default=str),
                            comment.hash(),
                        )
                        for comment in new_comments
                    ]
                    self.conn.executemany(
                        "INSERT INTO comment(video_id, source_id, parent_source_id, "
                        "author, text, like_count, "
                        "published_at, first_seen_at, raw_json, content_hash) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        insert_rows,
                    )
                    new_ids = [comment.source_id for comment in new_comments]
                    new_placeholders = ",".join("?" for _ in new_ids)
                    id_query = (
                        "SELECT id, source_id FROM comment WHERE video_id = ? AND source_id IN "
                        f"({new_placeholders})"
                    )
                    id_rows = self.conn.execute(id_query, (video_result.object_id, *new_ids)).fetchall()
                    object_ids = {str(row["source_id"]): int(row["id"]) for row in id_rows}
                    if len(object_ids) != len(new_comments):
                        raise sqlite3.IntegrityError("bulk-inserted comments could not be read back")
                    evidence_rows = [
                        (
                            run_id,
                            "comment",
                            object_ids[comment.source_id],
                            video.source,
                            video.url,
                            comment.text,
                            f"comment:{comment.source_id}",
                            utcnow(),
                        )
                        for comment in new_comments
                    ]
                    cursor = self.conn.executemany(
                        "INSERT INTO evidence(run_id, object_type, object_id, source, source_url, "
                        "quote, locator, "
                        "captured_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(object_type, object_id, run_id) DO NOTHING",
                        evidence_rows,
                    )
                    inserted += len(new_comments)
                    evidence_created += cursor.rowcount

        return inserted, updated, unchanged, evidence_created


def _new_state(signature: str, candidates: list[str], run_id: int | None) -> dict[str, Any]:
    return {
        "version": BACKFILL_CHECKPOINT_VERSION,
        "signature": signature,
        "status": "running",
        "video_ids": candidates,
        "video_index": 0,
        "cursor": 0,
        "top_pages": 0,
        "top_level_pages": 0,
        "reply_pages": 0,
        "top_done": False,
        "video_pages": 0,
        "reply_queue": [],
        "api_pages": 0,
        "api_attempts": 0,
        "elapsed_seconds": 0.0,
        "accepted_total": 0,
        "comments_accepted": 0,
        "replies_accepted": 0,
        "comments_inserted": 0,
        "comments_updated": 0,
        "comments_unchanged": 0,
        "evidence_created": 0,
        "video_accepted": {},
        "seen_comment_ids": [],
        "page_trace": [],
        "last_request_unix": None,
        "errors": [],
        "invalid_pages": 0,
        "failed_videos": [],
        "failed_replies": [],
        "payload_failures": [],
        "stop_reason": None,
        "run_id": run_id,
    }


def _normalize_state(state: dict[str, Any]) -> None:
    defaults = _new_state("", [], None)
    for key, value in defaults.items():
        if key not in state:
            state[key] = value
    if not isinstance(state.get("reply_queue"), list):
        state["reply_queue"] = []
    if not isinstance(state.get("page_trace"), list):
        state["page_trace"] = []
    if not isinstance(state.get("video_accepted"), dict):
        state["video_accepted"] = {}
    if not isinstance(state.get("seen_comment_ids"), list):
        state["seen_comment_ids"] = []
    if not isinstance(state.get("invalid_pages"), int):
        state["invalid_pages"] = 0
    for key in ("errors", "failed_videos", "failed_replies", "payload_failures"):
        if not isinstance(state.get(key), list):
            state[key] = []


def _durable(state: dict[str, Any]) -> dict[str, Any]:
    """Checkpoint view: private keys are dropped; schema fields are explicit."""
    return {k: v for k, v in state.items() if not k.startswith("_")}


def _backfill_signature(video_ids: list[str], limits: BackfillLimits, client_sig: str) -> str:
    import hashlib

    payload = json.dumps(
        {"video_ids": video_ids, "limits": limits.as_dict(), "client": client_sig},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _db_file_path(conn: sqlite3.Connection) -> str:
    row = conn.execute("PRAGMA database_list").fetchone()
    return str(row[2]) if row is not None else ""


def _default_checkpoint_path(conn: sqlite3.Connection) -> Path:
    row = conn.execute("PRAGMA database_list").fetchone()
    path = str(row[2]) if row is not None else ""
    if not path or path == ":memory:":
        return Path(".tiktok-comment-backfill.checkpoint.json")
    db = Path(path)
    return db.with_name(db.name + ".tiktok-comment-backfill.json")


def _db_lock_path(conn: sqlite3.Connection, checkpoint_path: Path) -> Path:
    """Single-active lock bound to the SQLite database file, not the checkpoint.

    Two processes sharing a database must contend on the same lock even when
    they are given different ``--checkpoint`` paths.
    """
    db_path = _db_file_path(conn)
    if not db_path or db_path == ":memory:":
        # In-memory databases cannot be shared across processes; keep the lock
        # next to the checkpoint so a test with a custom checkpoint stays isolated.
        return checkpoint_path.with_name(checkpoint_path.name + ".lock")
    db = Path(db_path).resolve()
    return db.with_name(db.name + ".tiktok-comment-backfill.lock")


def _safe_cursor(value: Any, previous: int) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return previous


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _comment_source_id(raw: dict[str, Any]) -> str:
    value = raw.get("cid", raw.get("id", raw.get("source_id")))
    return "" if value in (None, "") else str(value)


def _is_block_error(exc: BaseException) -> bool:
    # HTTP 403 is always treated as blocked based on the status code alone,
    # regardless of the reason phrase or error text.
    if isinstance(exc, urllib.error.HTTPError) and exc.code == 403:
        return True
    code = getattr(exc, "code", None)
    if isinstance(code, int) and code == 403:
        return True
    status = getattr(exc, "status", None)
    if isinstance(status, int) and status == 403:
        return True
    text = str(exc).lower()
    if re.search(r"(?:http|status(?:_code)?)\s*[:=]?\s*403\b", text):
        return True
    return any(token in text for token in BLOCK_TOKENS)


def _is_retryable(exc: Exception) -> bool:
    if _is_block_error(exc):
        return False
    if isinstance(exc, urllib.error.HTTPError) and exc.code in TRANSIENT_HTTP_STATUSES:
        return True
    text = str(exc).lower()
    if re.search(r"(?:http|status(?:_code)?)\s*[:=]?\s*(?:408|425|429|500|502|503|504)\b", text):
        return True
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib.error.URLError):
        return True
    if isinstance(exc, TRANSIENT_TRANSPORT_ERRORS):
        return True
    return any(
        token in text
        for token in (
            "timeout",
            "timed out",
            "connection reset",
            "temporarily unavailable",
            "incompleteread",
            "remote end closed connection",
        )
    )


def _safe_error(exc: Exception) -> str:
    text = re.sub(r"(https?://)[^/@\s]+@", r"\1[redacted]@", str(exc))
    text = re.sub(r"([?&](?:msToken|cookie|token|X-Bogus)=)[^&\s]+", r"\1[redacted]", text)
    return f"{type(exc).__name__}: {text[:300]}"


def _public_progress(state: dict[str, Any], limits: BackfillLimits) -> dict[str, Any]:
    return {
        "video_index": int(state["video_index"]),
        "videos_total": len(state["video_ids"]),
        "completed_videos": int(state["video_index"]),
        "comments_accepted": int(state["comments_accepted"]),
        "replies_accepted": int(state.get("replies_accepted", 0)),
        "summary": {
            "comments_accepted": int(state["comments_accepted"]),
            "replies_accepted": int(state.get("replies_accepted", 0)),
            "comments_inserted": int(state["comments_inserted"]),
            "comments_updated": int(state["comments_updated"]),
            "comments_unchanged": int(state["comments_unchanged"]),
            "evidence_created": int(state["evidence_created"]),
            "api_pages": int(state["api_pages"]),
            "top_level_pages": int(state["top_level_pages"]),
            "reply_pages": int(state["reply_pages"]),
            "api_attempts": int(state["api_attempts"]),
            "elapsed_seconds": float(state["elapsed_seconds"]),
            "errors": list(state.get("errors", [])),
            "invalid_pages": int(state.get("invalid_pages", 0)),
            "failed_videos": list(state.get("failed_videos", [])),
            "failed_replies": list(state.get("failed_replies", [])),
            "payload_failures": list(state.get("payload_failures", [])),
        },
        "limits": limits.as_dict(),
        "stop_reason": state.get("stop_reason"),
        "page_trace": list(state.get("page_trace", [])),
        "reply_queue_remaining": len(state.get("reply_queue", [])),
    }


def build_backfill_report_from_run(run: dict[str, Any]) -> dict[str, Any]:
    meta = run.get("meta", {})
    return {
        "run_id": run.get("id"),
        "status": run.get("status"),
        "pages_fetched": run.get("pages_fetched"),
        "backfill": meta.get("backfill", {}),
        "backfill_checkpoint": meta.get("backfill_checkpoint", {}),
        "backfill_progress": meta.get("backfill_progress", {}),
        "backfill_summary": meta.get("backfill_summary", {}),
        "error": run.get("error"),
    }
