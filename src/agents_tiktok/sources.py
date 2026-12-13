"""Source adapters for normalized collection batches.

An adapter turns a query into :class:`CollectionBatch` objects. Native
TikTok-shaped payload adapters receive a ``transport`` callable so tests and
offline runs can supply fixtures while a future native collector supplies a
real HTTP client. This module has no network transport; search-index video
URL discovery lives separately in :mod:`agents_tiktok.discovery`.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from .models import CollectionBatch, CommentRecord, VideoRecord, VideoWithComments

# transport(query, cursor, limit) -> (payload dict, next_cursor or None)
Transport = Callable[[str, str | None, int], tuple[dict[str, Any], str | None]]

SEARCH_PROFILES: dict[str, dict[str, int]] = {
    "quick": {"max_pages": 1, "page_size": 10, "max_comments_per_video": 20},
    "wide": {"max_pages": 5, "page_size": 20, "max_comments_per_video": 100},
    "very_deep": {"max_pages": 20, "page_size": 30, "max_comments_per_video": 300},
}


class SourceAdapter(Protocol):
    name: str

    def search(self, query: str, profile: str) -> list[CollectionBatch]: ...


class TikTokAdapter:
    """Maps a normalised payload shape onto domain records.

    Expected payload shape (documented, not asserted to match any live API)::

        {"videos": [{"id": "...", "url": "...", "author": "...",
                     "description": "...", "published_at": "...",
                     "comments": [{"id": "...", "text": "...",
                                   "author": "...", "parent_id": "...",
                                   "like_count": 0, "published_at": "..."}]}]}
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
        errors: list[str] = []
        pages = 0
        while pages < cfg["max_pages"]:
            payload, cursor = self._transport(query, cursor, cfg["page_size"])
            pages += 1
            videos = []
            for raw in payload.get("videos", []):
                videos.append(self._to_video(raw, cfg["max_comments_per_video"]))
            batches.append(
                CollectionBatch(
                    videos=tuple(videos),
                    pages_fetched=1,
                    errors=tuple(errors),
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
        comments = tuple(
            CommentRecord(
                source_id=str(c["id"]),
                text=str(c.get("text", "")),
                author=c.get("author"),
                parent_source_id=(str(c["parent_id"]) if c.get("parent_id") else None),
                like_count=c.get("like_count"),
                published_at=c.get("published_at"),
                raw=c,
            )
            for c in raw.get("comments", [])[:max_comments]
        )
        return VideoWithComments(video=video, comments=comments)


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
