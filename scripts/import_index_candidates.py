#!/usr/bin/env python3
"""Offline operator-only import of explicitly unverified TikTok web-index candidates.

This script reads a JSONL export and writes to the explicitly supplied SQLite
DB. It makes no network requests and never fetches comments or TikTok pages.
Run it with the project environment, for example:

    python scripts/import_index_candidates.py --input candidates.jsonl --db /path/to/corpus.sqlite3
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# Permit direct execution from a source checkout without requiring an editable
# install. Installed use still resolves the same package normally.
_SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src"
if _SOURCE_ROOT.is_dir() and str(_SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(_SOURCE_ROOT))

from agents_tiktok.db import connect, init_db, transaction  # noqa: E402
from agents_tiktok.models import CollectionBatch, VideoRecord, VideoWithComments  # noqa: E402
from agents_tiktok.repository import IngestStats, Repository  # noqa: E402

PROVENANCE_KIND = "index"
PROVENANCE_STRATEGY = "web_search_index"
RETRIEVAL_SOURCE = "web_search_index"
VIDEO_ID_PATTERN = re.compile(r"[0-9]{5,25}\Z")
HANDLE_PATTERN = re.compile(r"[A-Za-z0-9._]{1,64}\Z")
VIDEO_PATH_PATTERN = re.compile(r"/@([A-Za-z0-9._]{1,64})/video/([0-9]{5,25})\Z")
ALLOWED_VIDEO_HOSTS = {"tiktok.com", "www.tiktok.com"}
MAX_INVALID_DETAILS = 50
MAX_INDEX_DESCRIPTION_CHARS = 1200
INDEX_DESCRIPTION_LABEL = "[Unverified web-search-index snippet]"


def _index_description(observations: tuple[dict[str, Any], ...]) -> str:
    """Return the best bounded index snippet, labeled as unverified."""
    choices = []
    for observation in observations:
        text = " — ".join(
            part.strip()
            for part in (observation["title"], observation["snippet"])
            if part.strip()
        )
        if text:
            choices.append(text)
    best = max(choices, key=len, default="")
    prefix = f"{INDEX_DESCRIPTION_LABEL} "
    return (prefix + best)[:MAX_INDEX_DESCRIPTION_CHARS]


@dataclass(frozen=True)
class Candidate:
    video_id: str
    handle: str
    url: str
    observations: tuple[dict[str, Any], ...]
    scope_note: str | None = None

    def as_video(self) -> VideoWithComments:
        """Build a TikTok video record with index observations, never comments."""
        raw_observations = [
            {
                "query": observation["query"],
                "lang": observation["lang"],
                "title_unverified": observation["title"],
                "snippet_unverified": observation["snippet"],
                "result_url": observation["result_url"],
                "url_location": observation["url_location"],
                "retrieval_source": RETRIEVAL_SOURCE,
                "verified": False,
            }
            for observation in self.observations
        ]
        raw = {
            "collection_method": "offline_index_candidate_import",
            "provenance": {
                "kind": PROVENANCE_KIND,
                "strategy": PROVENANCE_STRATEGY,
                "native_tiktok_search": False,
            },
            "content_verification": "not_performed",
            "comments_fetched": False,
            "source_video_url": self.url,
            "scope_note": self.scope_note,
            "index_observations": raw_observations,
        }
        video = VideoRecord(
            source="tiktok",
            source_id=self.video_id,
            url=self.url,
            author=self.handle,
            # Keep the search-index text searchable, but label it so it cannot
            # be mistaken for verified TikTok-native description content.
            description=_index_description(self.observations),
            raw=raw,
        )
        return VideoWithComments(video=video, comments=())

    @property
    def evidence_url(self) -> str:
        # The evidence points to the retained index-observation result URL,
        # not to an unvisited TikTok page as if it had been verified.
        return self.observations[0]["result_url"]


@dataclass(frozen=True)
class ValidationResult:
    candidate: Candidate | None
    error: str | None = None


def _merge_import_metadata(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Merge observations from a later import without duplicating a repeat import."""
    merged = dict(current)
    previous_observations = previous.get("index_observations", [])
    current_observations = current.get("index_observations", [])
    if not isinstance(previous_observations, list):
        previous_observations = []
    if not isinstance(current_observations, list):
        current_observations = []
    old_counts: dict[str, int] = {}
    for observation in previous_observations:
        signature = json.dumps(observation, ensure_ascii=False, sort_keys=True, default=str)
        old_counts[signature] = old_counts.get(signature, 0) + 1
    all_observations = list(previous_observations)
    for observation in current_observations:
        signature = json.dumps(observation, ensure_ascii=False, sort_keys=True, default=str)
        if old_counts.get(signature, 0):
            old_counts[signature] -= 1
        else:
            all_observations.append(observation)
    merged["index_observations"] = all_observations
    return merged


def _merge_existing_raw(existing_json: str, current: dict[str, Any]) -> dict[str, Any]:
    """Preserve prior raw source data while attaching this index-import metadata."""
    try:
        old_value: Any = json.loads(existing_json)
    except (TypeError, json.JSONDecodeError):
        old_value = {"previous_raw_json": existing_json}
    if not isinstance(old_value, dict):
        old_value = {"previous_raw": old_value}
    existing = dict(old_value)
    if existing.get("collection_method") == "offline_index_candidate_import":
        return _merge_import_metadata(existing, current)
    previous_import = existing.get("index_candidate_import")
    if isinstance(previous_import, dict):
        existing["index_candidate_import"] = _merge_import_metadata(previous_import, current)
    else:
        existing["index_candidate_import"] = current
    return existing


def _video_for_import(conn: sqlite3.Connection, candidate: Candidate) -> VideoWithComments:
    """Do not erase a description or other video metadata already in the corpus."""
    candidate_item = candidate.as_video()
    existing = conn.execute(
        "SELECT url, author, description, published_at, raw_json FROM video "
        "WHERE source = 'tiktok' AND source_id = ?",
        (candidate.video_id,),
    ).fetchone()
    if existing is None:
        return candidate_item
    video = candidate_item.video
    preserved = VideoRecord(
        source=video.source,
        source_id=video.source_id,
        url=existing["url"] or video.url,
        author=existing["author"] or video.author,
        description=existing["description"] or video.description,
        published_at=existing["published_at"],
        raw=_merge_existing_raw(existing["raw_json"], video.raw),
    )
    return VideoWithComments(video=preserved, comments=())


def _nonempty_string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _valid_observation_url(value: Any) -> str:
    url = _nonempty_string(value, "observation.result_url")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ValueError("observation.result_url must be a valid HTTP(S) URL") from None
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 80, 443)
    ):
        raise ValueError("observation.result_url must be a valid HTTP(S) URL")
    return url


def validate_candidate(value: Any) -> ValidationResult:
    """Validate one source JSON object without coercing identifiers or provenance."""
    try:
        if not isinstance(value, dict):
            raise ValueError("record must be a JSON object")
        video_id = value.get("video_id")
        if not isinstance(video_id, str) or not VIDEO_ID_PATTERN.fullmatch(video_id):
            raise ValueError("video_id must be a 5-25 digit string")
        handle = value.get("handle")
        if not isinstance(handle, str) or not HANDLE_PATTERN.fullmatch(handle):
            raise ValueError("handle must contain only TikTok username characters")
        url = _nonempty_string(value.get("url"), "url")
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            raise ValueError("url must be a direct TikTok /@handle/video/<id> URL") from None
        match = VIDEO_PATH_PATTERN.fullmatch(parsed.path)
        if (
            parsed.scheme.lower() != "https"
            or (parsed.hostname or "").lower() not in ALLOWED_VIDEO_HOSTS
            or parsed.netloc.lower() not in ALLOWED_VIDEO_HOSTS
            or port is not None
            or parsed.query
            or parsed.fragment
            or match is None
        ):
            raise ValueError("url must be a direct TikTok /@handle/video/<id> URL")
        if match.group(1) != handle or match.group(2) != video_id:
            raise ValueError("url handle and video ID must match the record")
        if value.get("retrieval_source") != RETRIEVAL_SOURCE:
            raise ValueError("retrieval_source must remain 'web_search_index'")

        observations_value = value.get("observations")
        if not isinstance(observations_value, list) or not observations_value:
            raise ValueError("observations must be a non-empty array")
        observations: list[dict[str, Any]] = []
        for index, observation in enumerate(observations_value):
            if not isinstance(observation, dict):
                raise ValueError(f"observation {index} must be a JSON object")
            if observation.get("retrieval_source") != RETRIEVAL_SOURCE:
                raise ValueError(f"observation {index} retrieval_source must remain 'web_search_index'")
            query = _nonempty_string(observation.get("query"), f"observation {index}.query")
            lang = _nonempty_string(observation.get("lang"), f"observation {index}.lang")
            title = observation.get("title")
            snippet = observation.get("snippet")
            if not isinstance(title, str) or not isinstance(snippet, str):
                raise ValueError(f"observation {index} title and snippet must be strings")
            url_location = observation.get("url_location")
            if url_location not in {"url", "snippet"}:
                raise ValueError(f"observation {index}.url_location must be 'url' or 'snippet'")
            observations.append(
                {
                    "query": query,
                    "lang": lang,
                    "title": title,
                    "snippet": snippet,
                    "result_url": _valid_observation_url(observation.get("result_url")),
                    "url_location": url_location,
                }
            )
        scope_note_value = value.get("scope_note")
        if scope_note_value is not None and not isinstance(scope_note_value, str):
            raise ValueError("scope_note must be a string when present")
        return ValidationResult(
            candidate=Candidate(
                video_id=video_id,
                handle=handle,
                url=url,
                observations=tuple(observations),
                scope_note=scope_note_value,
            )
        )
    except ValueError as exc:
        return ValidationResult(candidate=None, error=str(exc))


def _read_candidates(path: Path) -> tuple[list[Candidate], int, int, list[str]]:
    """Read JSONL, count invalid lines and collapse repeated IDs without losing observations."""
    candidates: dict[str, Candidate] = {}
    invalid = 0
    duplicates = 0
    details: list[str] = []
    with path.open(encoding="utf-8") as source:
        for line_number, line in enumerate(source, start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                invalid += 1
                if len(details) < MAX_INVALID_DETAILS:
                    details.append(f"line {line_number}: invalid JSON ({exc.msg})")
                continue
            result = validate_candidate(record)
            if result.candidate is None:
                invalid += 1
                if len(details) < MAX_INVALID_DETAILS:
                    details.append(f"line {line_number}: {result.error}")
                continue
            candidate = result.candidate
            prior = candidates.get(candidate.video_id)
            if prior is None:
                candidates[candidate.video_id] = candidate
                continue
            if prior.url != candidate.url or prior.handle != candidate.handle:
                invalid += 1
                if len(details) < MAX_INVALID_DETAILS:
                    details.append(
                        f"line {line_number}: duplicate video ID {candidate.video_id} "
                        "has a conflicting URL/handle"
                    )
                continue
            duplicates += 1
            candidates[candidate.video_id] = Candidate(
                video_id=prior.video_id,
                handle=prior.handle,
                url=prior.url,
                observations=prior.observations + candidate.observations,
                scope_note=prior.scope_note or candidate.scope_note,
            )
    return list(candidates.values()), invalid, duplicates, details


def import_candidates(conn: sqlite3.Connection, input_path: str | Path) -> dict[str, Any]:
    """Create an index-provenance run and ingest validated candidates using Repository."""
    path = Path(input_path)
    candidates, invalid, duplicates, invalid_details = _read_candidates(path)
    provenance = {
        "kind": PROVENANCE_KIND,
        "strategy": PROVENANCE_STRATEGY,
        "adapter": "offline_index_candidate_import",
        "native_tiktok_search": False,
    }
    repo = Repository(conn)
    run_id = repo.start_run(
        source=PROVENANCE_KIND,
        query="offline web-index TikTok candidate import",
        profile="index_import",
        meta={
            "run_mode": "offline_index_candidate_import",
            "provenance": provenance,
            "native_tiktok_search": False,
            "comments_fetched": False,
            "content_verification": "not_performed",
            "input_name": path.name,
            "input_candidates": len(candidates) + duplicates + invalid,
        },
    )
    result: dict[str, Any] = {}
    try:
        items = tuple(_video_for_import(conn, candidate) for candidate in candidates)
        batch = CollectionBatch(
            videos=items,
            pages_fetched=0,
            errors=tuple(invalid_details),
            meta={
                "provenance": provenance,
                "native_tiktok_search": False,
                "comments_fetched": False,
            },
        )
        with transaction(conn):
            stats: IngestStats = repo.ingest_batch(run_id, batch)
            evidence_created = 0
            for candidate, item in zip(candidates, items, strict=True):
                video_row = conn.execute(
                    "SELECT id FROM video WHERE source = 'tiktok' AND source_id = ?",
                    (candidate.video_id,),
                ).fetchone()
                if video_row is None:
                    raise RuntimeError(f"ingested video {candidate.video_id} was not persisted")
                video_db_id = int(video_row["id"])
                # Repository.ingest_batch's generic evidence points at the TikTok
                # URL. This import did not visit that page, so replace that generic
                # row with evidence citing the retained web-index observation URL.
                conn.execute(
                    "DELETE FROM evidence WHERE run_id = ? AND object_type = 'video' AND object_id = ?",
                    (run_id, video_db_id),
                )
                conn.execute(
                    "UPDATE video SET raw_json = ? WHERE id = ?",
                    (json.dumps(item.video.raw, ensure_ascii=False, sort_keys=True), video_db_id),
                )
                evidence_id = repo.add_evidence(
                    run_id=run_id,
                    object_type="video",
                    object_id=video_db_id,
                    source=RETRIEVAL_SOURCE,
                    source_url=candidate.evidence_url,
                    quote=(
                        "Web-search-index candidate only; title and snippet are unverified. "
                        "Native TikTok search and TikTok page verification were not performed."
                    ),
                    locator=f"web_search_index:{candidate.video_id};observations={len(candidate.observations)}",
                )
                evidence_created += evidence_id is not None
            run_status = "partial" if invalid else "succeeded"
            result = {
                "run_id": run_id,
                "status": run_status,
                "inserted": stats.videos_inserted,
                "updated": stats.videos_updated,
                "unchanged": stats.videos_unchanged,
                "invalid": invalid,
                "duplicates": duplicates,
                "observations_preserved": sum(len(item.observations) for item in candidates),
                "evidence_created": evidence_created,
                "comments_inserted": stats.comments_inserted,
                "invalid_details": invalid_details,
                "provenance": provenance,
                "native_tiktok_search": False,
                "comments_fetched": False,
            }
            repo.finish_run(
                run_id,
                run_status,
                pages_fetched=0,
                error=f"{invalid} invalid input record(s)" if invalid else None,
                meta={"index_candidate_import": result},
            )
        return result
    except BaseException as exc:
        repo.finish_run(
            run_id,
            "failed",
            pages_fetched=0,
            error=f"{type(exc).__name__}: {str(exc)[:300]}",
        )
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="input JSONL candidate file")
    parser.add_argument(
        "--db",
        required=True,
        type=Path,
        help="explicit SQLite database path; no default user corpus database is used",
    )
    args = parser.parse_args(argv)
    conn = connect(args.db)
    try:
        init_db(conn)
        report = import_candidates(conn, args.input)
    finally:
        conn.close()
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
