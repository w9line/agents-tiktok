"""Plain data records exchanged between collectors, storage and the API.

These are deliberately dataclasses rather than ORM models: collectors produce
them, the repository persists them, and the API serialises them. No live
network behaviour lives here.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Literal

ClaimType = Literal["confirmed", "personal_report", "hearsay", "unknown"]
CLAIM_TYPES: tuple[str, ...] = ("confirmed", "personal_report", "hearsay", "unknown")


def content_hash(*parts: Any) -> str:
    """Stable hash over the meaningful (non-volatile) fields of a record.

    Used to decide whether a re-observed record actually changed, without
    being fooled by counters such as like counts or fetch timestamps.
    """
    payload = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class VideoRecord:
    source: str
    source_id: str
    url: str
    author: str | None = None
    description: str | None = None
    published_at: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def hash(self) -> str:
        return content_hash(self.source, self.source_id, self.author, self.description, self.published_at)


@dataclass(frozen=True)
class CommentRecord:
    source_id: str
    text: str
    author: str | None = None
    parent_source_id: str | None = None
    like_count: int | None = None
    published_at: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def hash(self) -> str:
        return content_hash(self.source_id, self.author, self.text, self.parent_source_id)


@dataclass(frozen=True)
class VideoWithComments:
    video: VideoRecord
    comments: tuple[CommentRecord, ...] = ()


@dataclass(frozen=True)
class CollectionBatch:
    """Everything one page/response of a collector produced."""

    videos: tuple[VideoWithComments, ...] = ()
    pages_fetched: int = 0
    errors: tuple[str, ...] = ()
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FindingRecord:
    topic: str
    statement: str
    claim_type: ClaimType
    evidence_ids: tuple[int, ...] = ()
    confidence: float | None = None
    meta: dict[str, Any] = field(default_factory=dict)
