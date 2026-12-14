"""Bounded, resumable page-at-a-time collection for large public reads.

The adapter stores only one source page in memory. ``run_job`` commits that page
before persisting the next cursor, so a crash can at worst cause one page to be
retried; repository upserts make that replay idempotent. The source protocol is
injected to keep scale/restart tests offline and deterministic.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import queue
import re
import threading
import time
from collections.abc import AsyncIterator, Callable
from typing import Any, Protocol

from .models import CollectionBatch, VideoRecord, VideoWithComments
from .sources import SEARCH_PROFILES, _comment_record

CHECKPOINT_VERSION = 1
_END = object()


class ScalePageSource(Protocol):
    async def search_page(
        self, query: str, cursor: int, search_id: str | None, count: int
    ) -> dict[str, Any]: ...

    async def comment_page(self, video_id: str, cursor: int, count: int) -> dict[str, Any]: ...

    async def close(self) -> None: ...


class ScaleCollectionAdapter:
    """Stream a capped video search and top-level comment pages.

    The asynchronous source is driven on a private event-loop thread and a
    one-item queue provides backpressure to the synchronous job worker. A page
    is never prefetched while the previous page is waiting for SQLite commit.
    """

    name = "tiktok"

    def __init__(
        self,
        source_factory: Callable[[], ScalePageSource],
        *,
        min_request_interval: float = 1.0,
        max_retries: int = 2,
        retry_base_seconds: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Any] = asyncio.sleep,
        video_cap: int | None = None,
        comment_cap_per_video: int | None = None,
    ) -> None:
        if min_request_interval < 0 or max_retries < 0 or retry_base_seconds < 0:
            raise ValueError("request interval and retry settings cannot be negative")
        if video_cap is not None and video_cap < 1:
            raise ValueError("video_cap must be at least 1")
        if comment_cap_per_video is not None and comment_cap_per_video < 0:
            raise ValueError("comment_cap_per_video cannot be negative")
        self._source_factory = source_factory
        self.min_request_interval = min_request_interval
        self.max_retries = max_retries
        self.retry_base_seconds = retry_base_seconds
        self._clock = clock
        self._sleep = sleep
        self.video_cap = video_cap
        self.comment_cap_per_video = comment_cap_per_video

    def search(self, query: str, profile: str) -> list[CollectionBatch]:
        """Compatibility method; the large-job path uses ``iter_batches`` directly."""
        return list(self.iter_batches(query, profile))

    def iter_batches(
        self,
        query: str,
        profile: str,
        *,
        checkpoint: dict[str, Any] | None = None,
        progress_callback: Callable[
            [dict[str, Any], dict[str, Any], dict[str, int | float]], None
        ] | None = None,
    ):
        if profile not in SEARCH_PROFILES:
            raise ValueError(f"unknown profile: {profile}")
        if not query.strip():
            raise ValueError("query must be a non-empty string")
        limits = _scale_limits(profile)
        limits["min_request_interval_seconds"] = self.min_request_interval
        limits["max_retries_per_page"] = self.max_retries
        limits["retry_base_seconds"] = self.retry_base_seconds
        limits["max_request_attempts"] = int(limits["max_request_pages"]) * (self.max_retries + 1)
        if self.video_cap is not None:
            limits["max_videos"] = min(int(limits["max_videos"]), self.video_cap)
        if self.comment_cap_per_video is not None:
            limits["max_comments_per_video"] = min(
                int(limits["max_comments_per_video"]), self.comment_cap_per_video
            )
            limits["max_total_comments"] = min(
                int(limits["max_total_comments"]),
                int(limits["max_videos"]) * self.comment_cap_per_video,
            )
        if int(limits["max_total_comments"]) == 0:
            limits["max_total_comments"] = 0
        state = _load_checkpoint(checkpoint, query, profile, limits)
        state["_resume_start"] = checkpoint is not None
        channel: queue.Queue[Any] = queue.Queue(maxsize=1)
        stopped = threading.Event()

        def put(value: Any) -> bool:
            while not stopped.is_set():
                try:
                    channel.put(value, timeout=0.1)
                    return True
                except queue.Full:
                    continue
            return False

        async def produce() -> None:
            source = self._source_factory()
            try:
                async for batch in self._iterate(
                    source, query, profile, limits, state, progress_callback
                ):
                    message = _QueuedBatch(batch)
                    if not await asyncio.to_thread(put, message):
                        return
                    await asyncio.to_thread(message.acknowledged.wait)
                    if stopped.is_set():
                        return
            except BaseException as exc:  # transferred to the owning job thread
                await asyncio.to_thread(put, _ProducerFailure(exc))
            finally:
                try:
                    await source.close()
                except Exception:
                    pass

        def worker() -> None:
            try:
                asyncio.run(produce())
            except BaseException as exc:  # pragma: no cover - defensive loop setup path
                put(_ProducerFailure(exc))
            finally:
                put(_END)

        thread = threading.Thread(target=worker, name="tiktok-scale-pages", daemon=True)
        thread.start()
        try:
            while True:
                item = channel.get()
                if item is _END:
                    break
                if isinstance(item, _ProducerFailure):
                    raise item.error
                if isinstance(item, _QueuedBatch):
                    try:
                        yield item.batch
                    finally:
                        item.acknowledged.set()
                else:
                    raise RuntimeError("scale page worker sent an unknown message")
        finally:
            stopped.set()
            thread.join(timeout=5)

    async def _iterate(
        self,
        source: ScalePageSource,
        query: str,
        profile: str,
        limits: dict[str, int | float],
        state: dict[str, Any],
        progress_callback: Callable[
            [dict[str, Any], dict[str, Any], dict[str, int | float]], None
        ] | None,
    ) -> AsyncIterator[CollectionBatch]:
        segment_started = self._clock()
        last_request = self._clock() if state.pop("_resume_start", False) else 0.0

        async def request(method: Callable[..., Any], *args: Any) -> dict[str, Any]:
            nonlocal last_request, segment_started
            for attempt in range(self.max_retries + 1):
                remaining = float(limits["max_elapsed_seconds"]) - float(state["elapsed_seconds"])
                remaining -= self._clock() - segment_started
                if remaining <= 0:
                    raise _ScaleBudgetReached("elapsed_time")
                if int(state["api_attempts"]) >= int(limits["max_request_attempts"]):
                    raise _ScaleBudgetReached("request_attempt_budget")
                wait = self.min_request_interval - (self._clock() - last_request) if last_request else 0
                if wait > 0:
                    await self._sleep(min(wait, remaining))
                kind = "search" if method == source.search_page else "comments"
                request_info = {
                    "kind": kind,
                    "video_id": None if kind == "search" else str(args[0]),
                    "cursor_in": int(args[1]),
                    "attempt": int(state["api_attempts"]) + 1,
                }
                state["api_attempts"] += 1
                attempt_checkpoint = checkpoint()
                if progress_callback is not None:
                    try:
                        progress_callback(attempt_checkpoint, request_info, dict(limits))
                    except Exception as exc:  # noqa: BLE001 - never fetch without a durable budget checkpoint
                        raise _ScalePageFailure(
                            f"failed to persist API request budget checkpoint: {type(exc).__name__}",
                            checkpoint=attempt_checkpoint,
                            limits=dict(limits),
                            failed_page=request_info,
                        ) from None
                try:
                    payload = await method(*args)
                    last_request = self._clock()
                    if not isinstance(payload, dict):
                        raise ValueError("source page must be a JSON object")
                    status = payload.get("status_code", payload.get("statusCode"))
                    if status not in (None, 0, "0"):
                        raise RuntimeError(f"TikTok API status_code={status}")
                    if method == source.search_page and not isinstance(payload.get("data"), list):
                        raise RuntimeError("TikTok search response data field was not a list")
                    if method == source.comment_page and not isinstance(payload.get("comments"), list):
                        raise RuntimeError("TikTok comments response comments field was not a list")
                    return payload
                except Exception as exc:
                    last_request = self._clock()
                    if attempt >= self.max_retries or not _retryable(exc):
                        state["elapsed_seconds"] = round(
                            float(state["elapsed_seconds"])
                            + max(0.0, self._clock() - segment_started),
                            3,
                        )
                        segment_started = self._clock()
                        raise _ScalePageFailure(
                            _safe_error(exc),
                            checkpoint=json.loads(json.dumps(state)),
                            limits=dict(limits),
                            failed_page={
                                "kind": "search" if method == source.search_page else "comments",
                                "video_id": None if method == source.search_page else str(args[0]),
                                "cursor_in": int(args[1]) if method == source.comment_page else int(args[1]),
                            },
                        ) from None
                    delay = min(self.retry_base_seconds * (2**attempt), 8.0, max(0, remaining))
                    if remaining <= 0:
                        raise _ScaleBudgetReached("elapsed_time") from None
                    await self._sleep(delay)
            raise AssertionError("unreachable")

        def checkpoint(reason: str | None = None) -> dict[str, Any]:
            nonlocal segment_started
            state["elapsed_seconds"] = round(
                float(state["elapsed_seconds"]) + max(0.0, self._clock() - segment_started), 3
            )
            # Start a new accounting segment after each durable checkpoint. If a
            # process dies mid-page, only that page's duration can be omitted.
            segment_started = self._clock()
            result = json.loads(json.dumps(state))
            if reason:
                result["stop_reason"] = reason
            return result

        while state["phase"] != "done":
            elapsed = float(state["elapsed_seconds"]) + max(0.0, self._clock() - segment_started)
            if elapsed >= float(limits["max_elapsed_seconds"]):
                state["phase"] = "done"
                state["stop_reason"] = "elapsed_time"
                yield _limit_batch(state, checkpoint("elapsed_time"), profile, limits)
                return
            if int(state["api_pages"]) >= int(limits["max_request_pages"]):
                state["phase"] = "done"
                state["stop_reason"] = "request_page_budget"
                yield _limit_batch(state, checkpoint("request_page_budget"), profile, limits)
                return

            if state["phase"] == "search":
                if int(state["search_pages"]) >= int(limits["max_search_pages"]):
                    state["phase"] = "done"
                    state["stop_reason"] = "search_page_budget"
                    yield _limit_batch(state, checkpoint("search_page_budget"), profile, limits)
                    return
                cursor_in = int(state["search_cursor"])
                state["search_cursor_in"] = cursor_in
                try:
                    payload = await request(
                        source.search_page,
                        query,
                        cursor_in,
                        state.get("search_id"),
                        int(limits["search_page_size"]),
                    )
                except _ScaleBudgetReached as exc:
                    state["phase"] = "done"
                    state["stop_reason"] = str(exc)
                    yield _limit_batch(state, checkpoint(str(exc)), profile, limits)
                    return
                state["api_pages"] += 1
                state["search_pages"] += 1
                api_status = payload.get("status_code", payload.get("statusCode"))
                if api_status not in (None, 0, "0"):
                    raise RuntimeError(f"TikTok API status_code={api_status}")
                if "data" not in payload:
                    raise RuntimeError("TikTok search response is missing the data list")
                raw_entries = payload.get("data")
                if not isinstance(raw_entries, list):
                    raise RuntimeError("TikTok search response data field was not a list")
                videos = []
                queued = []
                for entry in raw_entries:
                    item = entry.get("item") if isinstance(entry, dict) else None
                    if not isinstance(item, dict) or item.get("id") in (None, ""):
                        continue
                    source_id = str(item["id"])
                    if source_id in state["seen_video_ids"]:
                        continue
                    if int(state["total_videos"]) + len(queued) >= int(limits["max_videos"]):
                        break
                    video = _video_from_api(item)
                    queued.append(_video_checkpoint(video))
                    videos.append(VideoWithComments(video=video))
                next_cursor = _safe_cursor(payload.get("cursor"), cursor_in)
                has_more = bool(payload.get("has_more"))
                search_id = None
                log_pb = payload.get("log_pb")
                if isinstance(log_pb, dict) and log_pb.get("impr_id"):
                    search_id = str(log_pb["impr_id"])
                if not state.get("search_id") and search_id:
                    state["search_id"] = str(search_id)
                state["search_cursor"] = next_cursor
                state["video_queue"] = queued
                state["video_index"] = 0
                state["comment_cursor"] = 0
                state["comment_ids"] = []
                state["seen_video_ids"].extend(v["source_id"] for v in queued)
                state["total_videos"] += len(queued)
                search_errors: tuple[str, ...] = ()
                stalled = has_more and next_cursor <= cursor_in
                if not has_more or not raw_entries or stalled:
                    state["search_done"] = True
                else:
                    state["search_done"] = False
                if stalled:
                    state["stop_reason"] = "search_cursor_stalled"
                    search_errors = ("search cursor did not advance while has_more=true",)
                commenting_enabled = int(limits["max_total_comments"]) > 0
                if not commenting_enabled:
                    state["video_queue"] = []
                    state["video_index"] = 0
                    state["phase"] = (
                        "done"
                        if state["search_done"] or int(state["total_videos"]) >= int(limits["max_videos"])
                        else "search"
                    )
                    state["stop_reason"] = "comments_disabled"
                elif state["search_done"] or int(state["total_videos"]) >= int(limits["max_videos"]):
                    state["phase"] = "comments" if queued else "done"
                    if int(state["total_videos"]) >= int(limits["max_videos"]):
                        state["stop_reason"] = state.get("stop_reason") or "max_videos"
                elif not queued:
                    # Pages containing only non-video search entries may still
                    # advance. A non-advancing cursor is terminal to avoid loops.
                    if next_cursor <= int(state.get("last_search_cursor", -1)):
                        state["phase"] = "done"
                        state["stop_reason"] = "search_cursor_stalled"
                    else:
                        state["phase"] = "search"
                else:
                    state["phase"] = "comments"
                state["last_search_cursor"] = next_cursor
                meta = _batch_meta(state, profile, limits, "search", int(state["search_pages"]))
                yield CollectionBatch(
                    videos=tuple(videos),
                    pages_fetched=1,
                    errors=search_errors,
                    meta={
                        **meta,
                        "scale_page": {
                            "cursor_in": cursor_in,
                            "cursor_out": next_cursor,
                            "returned": len(raw_entries),
                            "has_more": has_more,
                            "search_id": state.get("search_id"),
                        },
                        "scale_checkpoint": checkpoint(),
                    },
                )
                continue

            queue_videos = state["video_queue"]
            video_index = int(state["video_index"])
            if video_index >= len(queue_videos):
                state["video_queue"] = []
                state["video_index"] = 0
                state["comment_cursor"] = 0
                state["comment_ids"] = []
                if state.get("search_done") or int(state["total_videos"]) >= int(limits["max_videos"]):
                    state["phase"] = "done"
                    state.setdefault("stop_reason", "search_exhausted")
                    yield _limit_batch(state, checkpoint(), profile, limits)
                    return
                state["phase"] = "search"
                continue

            raw_video = queue_videos[video_index]
            source_id = str(raw_video["source_id"])
            cursor_in = int(state["comment_cursor"])
            try:
                payload = await request(
                    source.comment_page,
                    source_id,
                    cursor_in,
                    int(limits["comment_page_size"]),
                )
            except _ScaleBudgetReached as exc:
                state["phase"] = "done"
                state["stop_reason"] = str(exc)
                yield _limit_batch(state, checkpoint(str(exc)), profile, limits)
                return
            state["api_pages"] += 1
            raw_comments = payload.get("comments", [])
            if not isinstance(raw_comments, list):
                raise RuntimeError("TikTok comments response comments field was not a list")
            has_more = bool(payload.get("has_more"))
            next_cursor = _safe_cursor(payload.get("cursor"), int(state["comment_cursor"]))
            video_seen = set(state["comment_ids"])
            comments = []
            unique_ids = []
            for raw in raw_comments:
                if not isinstance(raw, dict):
                    continue
                comment = _comment_record(raw)
                if comment.source_id in video_seen:
                    continue
                video_seen.add(comment.source_id)
                unique_ids.append(comment.source_id)
                comments.append(comment)
            per_video_count = int(state["video_comment_counts"].get(source_id, 0))
            video_room = max(0, int(limits["max_comments_per_video"]) - per_video_count)
            total_room = max(0, int(limits["max_total_comments"]) - int(state["total_comments"]))
            comments = comments[: min(video_room, total_room)]
            accepted_ids = [comment.source_id for comment in comments]
            state["comment_ids"] = list(video_seen)
            state["video_comment_counts"][source_id] = per_video_count + len(comments)
            state["total_comments"] += len(comments)
            next_comment_cursor = _safe_cursor(payload.get("cursor"), int(state["comment_cursor"]))
            exhausted = not has_more or not raw_comments or next_comment_cursor <= cursor_in
            page_errors: tuple[str, ...] = ()
            if has_more and not raw_comments:
                state["stop_reason"] = state.get("stop_reason") or "empty_comment_page_with_more"
                page_errors = (f"empty comment page for video {source_id} while has_more=true",)
            elif has_more and next_comment_cursor <= cursor_in:
                state["stop_reason"] = state.get("stop_reason") or "comment_cursor_stalled"
                page_errors = (f"comment cursor did not advance for video {source_id}",)
            hit_video_cap = int(state["video_comment_counts"][source_id]) >= int(
                limits["max_comments_per_video"]
            )
            hit_total_cap = int(state["total_comments"]) >= int(limits["max_total_comments"])
            hit_page_cap = int(state["video_pages"].get(source_id, 0)) + 1 >= int(
                limits["max_comment_pages_per_video"]
            )
            state["video_pages"][source_id] = int(state["video_pages"].get(source_id, 0)) + 1
            if exhausted or hit_video_cap or hit_total_cap or hit_page_cap:
                state["video_index"] += 1
                state["comment_cursor"] = 0
                state["comment_ids"] = []
                if hit_total_cap:
                    state["phase"] = "done"
                    state["stop_reason"] = "max_total_comments"
                elif hit_video_cap:
                    state["stop_reason"] = state.get("stop_reason") or "max_comments_per_video"
                elif hit_page_cap and has_more:
                    state["stop_reason"] = state.get("stop_reason") or "max_comment_pages_per_video"
            else:
                state["comment_cursor"] = next_comment_cursor
            video = _video_from_checkpoint(raw_video)
            meta = _batch_meta(state, profile, limits, "comments", int(state["api_pages"]))
            yield CollectionBatch(
                videos=(VideoWithComments(video=video, comments=tuple(comments)),),
                pages_fetched=1,
                errors=page_errors,
                meta={
                    **meta,
                    "scale_page": {
                        "video_id": source_id,
                        "cursor_in": cursor_in,
                        "returned": len(raw_comments),
                        "unique_added": len(accepted_ids),
                        "has_more": has_more,
                        "cursor_out": next_comment_cursor,
                    },
                    "scale_checkpoint": checkpoint(),
                },
            )

        if state.get("stop_reason"):
            yield _limit_batch(state, checkpoint(state["stop_reason"]), profile, limits)


class _QueuedBatch:
    def __init__(self, batch: CollectionBatch) -> None:
        self.batch = batch
        self.acknowledged = threading.Event()


class _ProducerFailure:
    def __init__(self, error: BaseException) -> None:
        self.error = error


def _scale_limits(profile: str) -> dict[str, int | float]:
    cfg = SEARCH_PROFILES[profile]
    if profile != "very_deep":
        raise ValueError("resumable scale collection is available only for profile very_deep")
    return {
        "max_videos": int(cfg["scale_max_videos"]),
        "search_page_size": int(cfg["scale_search_page_size"]),
        "max_search_pages": int(cfg["scale_max_search_pages"]),
        "comment_page_size": int(cfg["scale_comment_page_size"]),
        "max_comments_per_video": int(cfg["scale_max_comments_per_video"]),
        "max_comment_pages_per_video": int(cfg["scale_max_comment_pages_per_video"]),
        "max_total_comments": int(cfg["scale_max_total_comments"]),
        "max_request_pages": int(cfg["scale_max_request_pages"]),
        "max_elapsed_seconds": float(cfg["scale_max_elapsed_seconds"]),
    }


def _load_checkpoint(
    checkpoint: dict[str, Any] | None,
    query: str,
    profile: str,
    limits: dict[str, int | float],
) -> dict[str, Any]:
    fingerprint = hashlib.sha256(
        json.dumps([query, profile, limits], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    if checkpoint is None:
        return {
            "version": CHECKPOINT_VERSION,
            "fingerprint": fingerprint,
            "phase": "search",
            "search_cursor": 0,
            "search_cursor_in": 0,
            "search_id": None,
            "search_pages": 0,
            "last_search_cursor": -1,
            "search_done": False,
            "video_queue": [],
            "video_index": 0,
            "comment_cursor": 0,
            "comment_ids": [],
            "seen_video_ids": [],
            "video_comment_counts": {},
            "video_pages": {},
            "total_videos": 0,
            "total_comments": 0,
            "api_pages": 0,
            "api_attempts": 0,
            "elapsed_seconds": 0.0,
        }
    if checkpoint.get("version") != CHECKPOINT_VERSION or checkpoint.get("fingerprint") != fingerprint:
        raise ValueError("scale checkpoint does not match this query, profile, or cap configuration")
    if checkpoint.get("phase") not in {"search", "comments", "done"}:
        raise ValueError("scale checkpoint has an invalid phase")
    state = json.loads(json.dumps(checkpoint))
    for key in ("seen_video_ids", "comment_ids", "video_queue"):
        if not isinstance(state.get(key), list):
            raise ValueError(f"scale checkpoint field {key} must be a list")
    return state


def _video_from_api(raw: dict[str, Any]) -> VideoRecord:
    source_id = str(raw["id"])
    author = raw.get("author") if isinstance(raw.get("author"), dict) else {}
    username = str(author.get("uniqueId") or "_")
    timestamp = raw.get("createTime")
    published_at = None
    if timestamp not in (None, ""):
        try:
            from datetime import UTC, datetime

            published_at = datetime.fromtimestamp(float(timestamp), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (TypeError, ValueError, OverflowError, OSError):
            published_at = str(timestamp)
    return VideoRecord(
        source="tiktok",
        source_id=source_id,
        url=f"https://www.tiktok.com/@{username}/video/{source_id}",
        author=username if username != "_" else None,
        description=str(raw.get("desc") or ""),
        published_at=published_at,
        raw={"video": raw, "collector": "tokscrape-scale"},
    )


def _video_checkpoint(video: VideoRecord) -> dict[str, Any]:
    return {
        "source_id": video.source_id,
        "url": video.url,
        "author": video.author,
        "description": video.description,
        "published_at": video.published_at,
        "raw": video.raw,
    }


def _video_from_checkpoint(raw: dict[str, Any]) -> VideoRecord:
    return VideoRecord(
        source="tiktok",
        source_id=str(raw["source_id"]),
        url=str(raw["url"]),
        author=raw.get("author"),
        description=raw.get("description"),
        published_at=raw.get("published_at"),
        raw=dict(raw.get("raw") or {}),
    )


def _safe_cursor(value: Any, previous: int) -> int:
    try:
        cursor = int(value)
    except (TypeError, ValueError):
        return previous
    return max(0, cursor)


def _batch_meta(
    state: dict[str, Any], profile: str, limits: dict[str, int | float], page_kind: str, page_number: int
) -> dict[str, Any]:
    return {
        "scale": True,
        "profile": profile,
        "page_kind": page_kind,
        "api_page": page_number,
        "limits": limits,
        "progress": {
            "videos_discovered": int(state["total_videos"]),
            "comments_collected": int(state["total_comments"]),
            "api_pages": int(state["api_pages"]),
            "api_attempts": int(state["api_attempts"]),
            "search_pages": int(state["search_pages"]),
        },
    }


def _limit_batch(
    state: dict[str, Any], checkpoint: dict[str, Any], profile: str, limits: dict[str, int | float]
) -> CollectionBatch:
    return CollectionBatch(
        pages_fetched=0,
        meta={
            **_batch_meta(state, profile, limits, "checkpoint", int(state["api_pages"])),
            "stop_reason": state.get("stop_reason"),
            "scale_checkpoint": checkpoint,
        },
    )


def _retryable(exc: Exception) -> bool:
    text = str(exc).lower()
    non_retryable = ("captcha", "challenge", "forbidden", "http 400", "http 401", "http 403")
    if any(token in text for token in non_retryable):
        return False
    if re.search(r"(?i)(?:http|status(?:_code)?)\s*[:=]?\s*(?:408|425|429|500|502|503|504)\b", text):
        return True
    transient = (
        "timeout",
        "timed out",
        "empty response",
        "connection reset",
        "temporarily unavailable",
    )
    if any(token in text for token in transient):
        return True
    return False


def _safe_error(exc: Exception) -> str:
    text = re.sub(r"(?i)(https?://)[^/@\s]+@", r"\1[redacted]@", str(exc))
    text = re.sub(r"(?i)([?&](?:msToken|cookie|token|X-Bogus)=)[^&\s]+", r"\1[redacted]", text)
    return f"{type(exc).__name__}: {text[:400]}"


class _ScalePageFailure(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        checkpoint: dict[str, Any],
        limits: dict[str, int | float],
        failed_page: dict[str, Any],
    ) -> None:
        super().__init__(message)
        self.scale_checkpoint = checkpoint
        self.scale_limits = limits
        self.scale_failed_page = failed_page


class _ScaleBudgetReached(RuntimeError):
    pass
