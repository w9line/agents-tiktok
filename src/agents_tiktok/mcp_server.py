"""MCP stdio server for the existing agents-tiktok storage and job layer.

This is a small JSON-RPC 2.0 implementation of MCP stdio (newline-delimited
UTF-8 JSON messages); it deliberately adds no runtime dependency. It exposes
only operations backed by the repository/API.

The server is adapter-agnostic: the caller supplies a
:class:`~agents_tiktok.provenance.CollectionAdapter`, so the same server serves
a live browser/index route or a local fixture. Provenance comes from that
adapter and is persisted on the run; tool descriptions, the initialize
instructions and every job response are generated from it, so a live job is
never described or recorded as a fixture (and vice versa).
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from collections.abc import Callable
from typing import Any, TextIO
from urllib.parse import urlsplit, urlunsplit

from .async_runner import JobQueueFull, JobRunner
from .jobs import job_report
from .provenance import (
    FIXTURE,
    LIVE,
    UNKNOWN,
    CollectionAdapter,
    describe_adapter,
    provenance_note,
)
from .repository import Repository
from .schedules import MAX_HISTORY_LIMIT, MAX_INTERVAL_SECONDS, MAX_SAVED_SEARCHES, MIN_INTERVAL_SECONDS
from .sources import SEARCH_PROFILES, SourceAdapter

PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = {"2025-03-26", PROTOCOL_VERSION}
SERVER_INFO = {"name": "agents-tiktok", "version": "0.1.0"}
COVERAGE_NOTE = (
    "Corpus counts and matches describe only records actually stored. "
    "They do not imply complete TikTok coverage."
)
MAX_EVIDENCE_PER_OBJECT = 20
MAX_INDEX_OBSERVATIONS = 5
MAX_INDEX_TEXT_CHARS = 1200
MAX_INDEX_QUERY_CHARS = 500
MAX_INDEX_URL_CHARS = 2048
_INDEX_SOURCE_NAMES = {"index", "web_search_index"}
_INDEX_VIDEO_HOSTS = {"tiktok.com", "www.tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"}
_SAFE_PROVENANCE_KINDS = {LIVE, FIXTURE, UNKNOWN, "index"}
_SAFE_SOURCE_NAMES = {LIVE, FIXTURE, UNKNOWN, "index"}


def _safe_source(value: Any) -> str | None:
    return value if isinstance(value, str) and value in _SAFE_SOURCE_NAMES else None


def _safe_provenance(run: dict[str, Any] | None, source: str | None = None) -> dict[str, Any]:
    meta = run.get("meta", {}) if isinstance(run, dict) else {}
    provenance = meta.get("provenance") if isinstance(meta, dict) else None
    if not isinstance(provenance, dict):
        return {"kind": UNKNOWN, "strategy": "not_recorded", "source": _safe_source(source)}

    kind = provenance.get("kind")
    if not isinstance(kind, str) or kind not in _SAFE_PROVENANCE_KINDS:
        return {"kind": UNKNOWN, "strategy": "not_recorded", "source": _safe_source(source)}
    safe: dict[str, Any] = {"kind": kind}
    for key, maximum in (("strategy", 100), ("adapter", 160)):
        value = provenance.get(key)
        if isinstance(value, str) and 0 < len(value) <= maximum:
            safe[key] = value
    native = provenance.get("native_tiktok_search")
    if isinstance(native, bool):
        safe["native_tiktok_search"] = native
    run_source = run.get("source") if isinstance(run, dict) else None
    safe["source"] = _safe_source(source) or _safe_source(run_source)
    return safe


def _safe_https_url(value: Any, *, tiktok_only: bool = False) -> str | None:
    """Accept only bounded, credential-free HTTPS URLs with a public DNS host."""
    if not isinstance(value, str) or not value or len(value) > MAX_INDEX_URL_CHARS:
        return None
    if any(ord(char) <= 32 or ord(char) == 127 for char in value) or "\\" in value:
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
        hostname = parsed.hostname
    except ValueError:
        return None
    if (
        parsed.scheme.lower() != "https"
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
    ):
        return None
    try:
        ascii_host = hostname.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", ascii_host):
        return None
    if ascii_host.endswith((".localhost", ".local", ".internal")):
        return None
    if tiktok_only and ascii_host not in _INDEX_VIDEO_HOSTS:
        return None
    safe_path = parsed.path or "/"
    return urlunsplit(("https", ascii_host, safe_path, "", ""))


def _safe_video_url(value: Any, source: Any) -> str | None:
    """Return a query/fragment-free video URL, restricted to TikTok for TikTok records."""
    return _safe_https_url(value, tiktok_only=source == "tiktok")


def _index_text(value: Any, maximum: int, *, required: bool = False) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or len(value) > maximum or (required and not value.strip()):
        return None
    return value


def _index_candidate_metadata(raw: Any) -> tuple[bool, dict[str, Any] | None]:
    if not isinstance(raw, dict):
        return False, None
    imported = raw.get("index_candidate_import")
    is_candidate = (
        "index_candidate_import" in raw
        or raw.get("collection_method") == "offline_index_candidate_import"
        or (isinstance(raw.get("provenance"), dict) and raw["provenance"].get("kind") == "index")
    )
    if not is_candidate:
        return False, None
    return True, imported if isinstance(imported, dict) else raw


def _safe_index_observations(
    metadata: dict[str, Any] | None,
    *,
    video_url: Any,
    evidence_ids: list[int],
) -> list[dict[str, Any]]:
    if not isinstance(metadata, dict) or not isinstance(metadata.get("index_observations"), list):
        return []
    safe_video_url = _safe_https_url(metadata.get("source_video_url"), tiktok_only=True)
    if safe_video_url is None:
        safe_video_url = _safe_https_url(video_url, tiktok_only=True)
    observations: list[dict[str, Any]] = []
    for observation in metadata["index_observations"][:MAX_INDEX_OBSERVATIONS]:
        if not isinstance(observation, dict) or observation.get("verified") is not False:
            continue
        snippet = _index_text(observation.get("snippet_unverified"), MAX_INDEX_TEXT_CHARS, required=True)
        query = _index_text(observation.get("query"), MAX_INDEX_QUERY_CHARS, required=True)
        result_url = _safe_https_url(observation.get("result_url"))
        title_value = observation.get("title_unverified")
        title = _index_text(title_value, 500) if title_value is not None else None
        retrieval_source = observation.get("retrieval_source", "web_search_index")
        if (
            snippet is None
            or query is None
            or result_url is None
            or (title_value is not None and title is None)
            or not isinstance(retrieval_source, str)
            or retrieval_source not in _INDEX_SOURCE_NAMES
        ):
            continue
        observations.append(
            {
                "title": title,
                "quote": snippet,
                "query": query,
                "retrieval_source": retrieval_source,
                "source_url": result_url,
                "video_url": safe_video_url,
                "verification_status": "unverified_search_index_excerpt",
                "evidence_ids": evidence_ids,
            }
        )
    return observations


def _citation(conn: sqlite3.Connection, evidence: dict[str, Any]) -> dict[str, Any]:
    """Return a source citation with the run state that produced it."""
    run = Repository(conn).get_run(int(evidence["run_id"])) if evidence.get("run_id") is not None else None
    provenance = _safe_provenance(run, evidence.get("source"))
    raw_video = None
    if evidence.get("object_type") == "video":
        row = conn.execute("SELECT raw_json FROM video WHERE id = ?", (evidence.get("object_id"),)).fetchone()
        try:
            raw_video = json.loads(row["raw_json"]) if row else None
        except (TypeError, json.JSONDecodeError):
            raw_video = None
    imported_index, _ = _index_candidate_metadata(raw_video)
    is_index_evidence = provenance.get("kind") == "index" or evidence.get("source") in _INDEX_SOURCE_NAMES
    if imported_index or is_index_evidence:
        verification = "unverified_index_observation"
        interpretation = "Search-index candidate only; TikTok content/page was not verified."
    elif evidence.get("object_type") == "comment":
        verification = "observed_comment_text_not_claim_verified"
        interpretation = "Verbatim source comment; its claims are not independently verified."
    else:
        verification = "observed_source_content_not_independently_verified"
        interpretation = "Captured source content; derived claims are not independently verified."
    return {
        "evidence_id": evidence.get("id"),
        "object_type": evidence.get("object_type"),
        "object_id": evidence.get("object_id"),
        "run_id": evidence.get("run_id"),
        "source": evidence.get("source"),
        "source_url": _safe_https_url(evidence.get("source_url")),
        "quote": None if imported_index else evidence.get("quote"),
        "locator": None if imported_index else evidence.get("locator"),
        "captured_at": evidence.get("captured_at"),
        "collection_status": run.get("status") if run else "unknown",
        "provenance": provenance,
        "verification_status": verification,
        "interpretation": interpretation,
    }


def _citations(conn: sqlite3.Connection, object_type: str, object_id: int) -> list[dict[str, Any]]:
    rows = Repository(conn).evidence_for(object_type, object_id)
    rows.sort(key=lambda row: int(row.get("id") or 0), reverse=True)
    return [_citation(conn, row) for row in rows[:MAX_EVIDENCE_PER_OBJECT]]


def _compact_run(run: dict[str, Any]) -> dict[str, Any]:
    provenance = _safe_provenance(run)
    return {
        key: run.get(key)
        for key in (
            "id",
            "source",
            "query",
            "profile",
            "status",
            "started_at",
            "finished_at",
            "pages_fetched",
        )
    } | {"provenance": provenance, "meta": {"provenance": provenance}}


def _safe_runner_status(status: Any) -> dict[str, Any]:
    """Project runner status onto a bounded schema; never pass persisted metadata through."""
    if not isinstance(status, dict):
        return {}
    result: dict[str, Any] = {}
    job_id = status.get("job_id")
    if isinstance(job_id, int) and not isinstance(job_id, bool) and job_id > 0:
        result["job_id"] = job_id
    for key in ("status", "worker_id", "queued_at", "started_at", "finished_at", "heartbeat_at"):
        value = status.get(key)
        if isinstance(value, str) and len(value) <= 500:
            result[key] = value
    for key in ("terminal", "dispatched_to_this_runner"):
        value = status.get(key)
        if isinstance(value, bool):
            result[key] = value
    pages = status.get("pages_fetched")
    if isinstance(pages, int) and not isinstance(pages, bool) and pages >= 0:
        result["pages_fetched"] = pages
    error = status.get("error")
    if isinstance(error, str) and len(error) <= 2000:
        result["error"] = error
    source = _safe_source(status.get("source"))
    if source is not None:
        result["source"] = source
    provenance = _safe_provenance(
        {"source": source, "meta": {"provenance": status.get("provenance")}},
        source,
    )
    result["provenance"] = provenance
    strategy = provenance.get("strategy")
    safe_strategy = strategy if isinstance(strategy, str) else None
    result["note"] = provenance_note(provenance["kind"], safe_strategy)
    if status.get("execution") == "background":
        result["execution"] = "background"
    progress = status.get("progress")
    if isinstance(progress, dict):
        safe_progress = {
            key: value
            for key, value in progress.items()
            if key in {"batches_seen", "batches_committed"}
            and isinstance(value, int)
            and not isinstance(value, bool)
            and value >= 0
        }
        result["progress"] = safe_progress
    limits = status.get("limits")
    if isinstance(limits, dict):
        safe_limits = {}
        for key in ("job_timeout_seconds", "max_concurrency"):
            value = limits.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                safe_limits[key] = value
        result["limits"] = safe_limits
    return result


def _agent_job_results(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    """Return compact source-backed results; never serialize author/raw payloads."""
    run = Repository(conn).get_run(run_id)
    if run is None:
        raise ValueError(f"job {run_id} not found")
    from .api import _run_results

    base = _run_results(conn, run_id)
    videos: list[dict[str, Any]] = []
    for video in base["videos"]:
        video_id = int(video["id"])
        video_evidence = [
            row for row in Repository(conn).evidence_for("video", video_id) if row["run_id"] == run_id
        ]
        raw_row = conn.execute("SELECT raw_json FROM video WHERE id = ?", (video_id,)).fetchone()
        try:
            raw = json.loads(raw_row["raw_json"]) if raw_row else {}
        except (TypeError, json.JSONDecodeError):
            raw = {}
        imported_index, import_metadata = _index_candidate_metadata(raw)
        index_evidence = [
            row
            for row in Repository(conn).evidence_for("video", video_id)
            if row.get("source") in _INDEX_SOURCE_NAMES
        ]
        index_ids = [int(row["id"]) for row in index_evidence[:MAX_EVIDENCE_PER_OBJECT]]
        observations = _safe_index_observations(
            import_metadata,
            video_url=video["url"],
            evidence_ids=index_ids,
        )
        item = {
            "id": video_id,
            "source": video["source"],
            "source_id": video["source_id"],
            "url": _safe_video_url(video["url"], video["source"]),
            "description": None if imported_index else video["description"],
            "published_at": video["published_at"],
            "collection_status": run["status"],
            "provenance": (
                {
                    "kind": "index",
                    "strategy": "web_search_index",
                    "adapter": "offline_index_candidate_import",
                    "source": "index",
                }
                if imported_index
                else _safe_provenance(run)
            ),
            "evidence_ids": index_ids if imported_index else video["evidence_ids"],
            "citations": (
                [_citation(conn, row) for row in video_evidence[:MAX_EVIDENCE_PER_OBJECT]]
                if not imported_index
                else [
                    _citation(conn, row)
                    for row in video_evidence[:MAX_EVIDENCE_PER_OBJECT]
                    if row.get("source") in _INDEX_SOURCE_NAMES
                ]
            ),
            "comments": [],
        }
        if imported_index:
            item["verification_status"] = "unverified_search_index_candidate"
        if observations:
            item["unverified_index_observations"] = observations
        for comment in video["comments"]:
            evidence_id = comment["evidence_ids"][0] if comment["evidence_ids"] else None
            evidence_row = (
                conn.execute("SELECT * FROM evidence WHERE id = ?", (evidence_id,)).fetchone()
                if evidence_id
                else None
            )
            comment_citations = [_citation(conn, dict(evidence_row))] if evidence_row else []
            safe_analyses = [
                {
                    key: analysis[key]
                    for key in (
                        "id",
                        "provider",
                        "model",
                        "prompt_version",
                        "status",
                        "decision",
                        "score",
                        "confidence",
                        "rationale",
                        "evidence_quote",
                        "source_evidence_id",
                    )
                    if key in analysis
                }
                | {"verification_status": "model_output_not_independently_verified"}
                for analysis in comment["analysis"][:10]
            ]
            item["comments"].append(
                {
                    "id": comment["id"],
                    "source_id": comment["source_id"],
                    "parent_source_id": comment["parent_source_id"],
                    "quote": comment_citations[0]["quote"] if comment_citations else comment["text"],
                    "text": comment["text"],
                    "published_at": comment.get("published_at"),
                    "collection_status": run["status"],
                    "evidence_ids": comment["evidence_ids"],
                    "citations": comment_citations,
                    "analysis": safe_analyses,
                }
            )
        videos.append(item)
    evidence_count = int(
        conn.execute("SELECT COUNT(*) FROM evidence WHERE run_id = ?", (run_id,)).fetchone()[0]
    )
    return {
        "run_id": run_id,
        "run": _compact_run(run),
        "collection": {
            "run_id": run_id,
            "query": run["query"],
            "profile": run["profile"],
            "source": run["source"],
            "status": run["status"],
            "provenance": _safe_provenance(run),
            "pages_fetched": run["pages_fetched"],
            "evidence_count": evidence_count,
            "video_count": len(videos),
            "comment_count": sum(len(video["comments"]) for video in videos),
            "error_present": bool(run.get("error")),
            "coverage_note": COVERAGE_NOTE,
        },
        "videos": videos,
    }


def _safe_comment_match(conn: sqlite3.Connection, comment: dict[str, Any]) -> dict[str, Any]:
    citations = _citations(conn, "comment", int(comment["id"]))[:5]
    return {
        "comment_id": comment["id"],
        "comment_source_id": comment["source_id"],
        "video_id": comment["video_id"],
        "video_source": comment["video_source"],
        "video_source_id": comment["video_source_id"],
        "video_url": _safe_video_url(comment["video_url"], comment.get("video_source")),
        "parent_source_id": comment["parent_source_id"],
        "quote": comment["text"],
        "text": comment["text"],
        "evidence_ids": [citation["evidence_id"] for citation in citations],
        "citations": citations,
    }


def _safe_finding(conn: sqlite3.Connection, finding: dict[str, Any]) -> dict[str, Any]:
    citations = [_citation(conn, row) for row in finding.get("evidence", [])[:MAX_EVIDENCE_PER_OBJECT]]
    return {
        key: finding.get(key)
        for key in ("id", "run_id", "topic", "statement", "claim_type", "confidence", "created_at")
    } | {"citations": citations, "verification_status": "derived_claim_requires_citation_review"}


_START_SEARCH_SOURCE = {
    LIVE: (
        "Enqueues bounded live TikTok collection (headless Chromium search with a "
        "public search-index fallback). Live results may be partial or empty."
    ),
    FIXTURE: (
        "Enqueues bounded collection from a local JSON fixture. Records are replayed, "
        "not collected from live TikTok."
    ),
    UNKNOWN: (
        "Enqueues bounded collection through an adapter whose provenance was not declared; "
        "treat the records as unverified source data."
    ),
}


def _tool_definitions(source: str = UNKNOWN) -> list[dict[str, Any]]:
    return [
        {
            "name": "start_search",
            "description": (
                "Enqueue a bounded background job and return immediately with job_id. "
                "Poll get_job_status and read results with get_job_results. "
                + _START_SEARCH_SOURCE.get(source, _START_SEARCH_SOURCE[UNKNOWN])
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Non-empty search query."},
                    "profile": {
                        "type": "string",
                        "enum": sorted(SEARCH_PROFILES),
                        "default": "quick",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
        {
            "name": "get_job_status",
            "description": (
                "Get the persisted status, observed page/evidence counts and coverage note for a job."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {"job_id": {"type": "integer", "minimum": 1}},
                "required": ["job_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "cancel_job",
            "description": (
                "Request cooperative cancellation for a queued/running job; "
                "already committed data is retained."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {"job_id": {"type": "integer", "minimum": 1}},
                "required": ["job_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "get_job_results",
            "description": "Get videos, comments and evidence IDs stored for one job.",
            "inputSchema": {
                "type": "object",
                "properties": {"job_id": {"type": "integer", "minimum": 1}},
                "required": ["job_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "create_scheduled_search",
            "description": (
                "Save a periodic search using the configured source adapter and bounded async worker. "
                f"The first automatic run is interval_seconds later; interval is "
                f"{MIN_INTERVAL_SECONDS} seconds "
                f"to {MAX_INTERVAL_SECONDS} seconds and at most {MAX_SAVED_SEARCHES} saved searches exist. "
                "Creation does not send messages or perform actions outside collection."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1, "maxLength": 500},
                    "profile": {"type": "string", "enum": sorted(SEARCH_PROFILES), "default": "quick"},
                    "interval_seconds": {
                        "type": "integer",
                        "minimum": MIN_INTERVAL_SECONDS,
                        "maximum": MAX_INTERVAL_SECONDS,
                    },
                    "enabled": {"type": "boolean", "default": True},
                },
                "required": ["query", "interval_seconds"],
                "additionalProperties": False,
            },
        },
        {
            "name": "list_scheduled_searches",
            "description": "List saved periodic searches, enabled state, interval and next run time.",
            "inputSchema": {
                "type": "object",
                "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": MAX_SAVED_SEARCHES}},
                "additionalProperties": False,
            },
        },
        {
            "name": "toggle_scheduled_search",
            "description": (
                "Enable or pause one saved periodic search. Re-enabling schedules its next run "
                "after one interval."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "search_id": {"type": "integer", "minimum": 1},
                    "enabled": {"type": "boolean"},
                },
                "required": ["search_id", "enabled"],
                "additionalProperties": False,
            },
        },
        {
            "name": "run_scheduled_search",
            "description": (
                "Queue one immediate run of a saved search through the normal bounded worker; "
                "does not change its cadence."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {"search_id": {"type": "integer", "minimum": 1}},
                "required": ["search_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "get_scheduled_search_history",
            "description": (
                "Read a saved search's bounded run journal and aggregate status report. "
                "Each run links to its job_id, which can be passed to get_job_status or get_job_results."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "search_id": {"type": "integer", "minimum": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": MAX_HISTORY_LIMIT, "default": 20},
                },
                "required": ["search_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "get_corpus",
            "description": (
                "Inspect corpus counts and saved findings; optionally search stored comments "
                "by literal text. "
                "The corpus is only as complete as its recorded collection runs."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Optional substring to find in stored comments.",
                    },
                    "topic": {"type": "string", "description": "Optional exact finding topic."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "get_evidence",
            "description": "Retrieve provenance/evidence rows for a stored video or comment ID.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "object_type": {"type": "string", "enum": ["video", "comment"]},
                    "object_id": {"type": "integer", "minimum": 1},
                },
                "required": ["object_type", "object_id"],
                "additionalProperties": False,
            },
        },
    ]


def _as_collection_adapter(
    adapter: CollectionAdapter | Callable[[], SourceAdapter],
) -> CollectionAdapter:
    """Keep the old factory injection API safe without defaulting it to fixture."""
    if isinstance(adapter, CollectionAdapter):
        return adapter
    sample = adapter()
    provenance = describe_adapter(sample)
    return CollectionAdapter(
        kind=provenance.kind,
        factory=adapter,
        description=f"compat:{provenance.adapter_name}",
    )


class MCPServer:
    """Handle MCP JSON-RPC messages over a caller-owned SQLite connection."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        adapter: CollectionAdapter | Callable[[], SourceAdapter],
        runner: JobRunner | None = None,
    ) -> None:
        self.conn = conn
        self.repo = Repository(conn)
        self.adapter = _as_collection_adapter(adapter)
        self.provenance = self.adapter.provenance()
        database_path = str(conn.execute("PRAGMA database_list").fetchone()[2])
        if runner is None:
            if not database_path:
                raise ValueError("background jobs require a file-backed SQLite database")
            runner = JobRunner(
                database_path,
                self.adapter.factory,
                adapter=self.adapter,
                # A live browser route owns one Chromium profile; serialize live
                # jobs instead of racing several browsers over that profile.
                max_concurrency=1 if self.provenance.kind == LIVE else 2,
            )
        if runner.provenance != self.provenance:
            raise ValueError(
                "MCP adapter and job runner provenance differ: "
                f"{self.provenance.as_dict()!r} != {runner.provenance.as_dict()!r}"
            )
        self.runner = runner
        self.runner.start()
        self.tools = _tool_definitions(self.provenance.kind)

    # Backwards-compatible factory accessor for callers that used it directly.
    @property
    def adapter_factory(self) -> Callable[[], SourceAdapter]:
        return self.adapter.factory

    @property
    def source(self) -> str:
        return self.provenance.kind

    def close(self) -> None:
        """Cancel outstanding work and shut down the in-process worker pool."""
        self.runner.shutdown(drain=True)

    @staticmethod
    def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

    @staticmethod
    def _tool_result(value: Any, *, is_error: bool = False) -> dict[str, Any]:
        encoded = json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
        return {
            "content": [{"type": "text", "text": encoded}],
            "structuredContent": value,
            "isError": is_error,
        }

    def handle(self, message: Any) -> dict[str, Any] | None:
        """Handle one decoded request/notification; notifications have no reply."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            request_id = message.get("id") if isinstance(message, dict) else None
            return self._rpc_error(request_id, -32600, "Invalid Request")

        has_id = "id" in message
        request_id = message.get("id")
        if has_id and (isinstance(request_id, bool) or not isinstance(request_id, (str, int, float))):
            return self._rpc_error(None, -32600, "Invalid Request: id must be a string or number")
        method = message.get("method")
        if not isinstance(method, str):
            return self._rpc_error(request_id, -32600, "Invalid Request") if has_id else None
        params = message.get("params", {})
        if not isinstance(params, dict):
            return self._rpc_error(request_id, -32602, "Invalid params") if has_id else None

        # Notifications, including the lifecycle-ready signal, never receive a response.
        if not has_id:
            return None

        if method == "initialize":
            client_version = params.get("protocolVersion")
            version = client_version if client_version in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {**SERVER_INFO, "source": self.provenance.kind},
                    "instructions": (
                        "Tools operate on the local agents-tiktok corpus. "
                        "start_search enqueues background collection over the configured "
                        f"{self.provenance.kind} adapter ({self.provenance.strategy}); poll job status "
                        "with get_job_status and read results with get_job_results. Saved periodic searches "
                        "use the same adapter and bounded worker; history is available through "
                        "get_scheduled_search_history. These tools only collect/report and do not send "
                        "messages or perform external actions. "
                        + provenance_note(self.provenance.kind, self.provenance.strategy)
                    ),
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": request_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": self.tools}}
        if method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments", {})
            if not isinstance(tool_name, str) or not isinstance(arguments, dict):
                return self._rpc_error(request_id, -32602, "tools/call requires a name and object arguments")
            try:
                value = self._call_tool(tool_name, arguments)
                result = self._tool_result(value)
            except (TypeError, ValueError, KeyError) as exc:
                result = self._tool_result({"error": str(exc)}, is_error=True)
            except Exception as exc:  # noqa: BLE001 - return a bounded protocol error, not a process crash
                result = self._tool_result({"error": f"{type(exc).__name__}: {exc}"}, is_error=True)
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        return self._rpc_error(request_id, -32601, f"Method not found: {method}")

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "start_search":
            self._only_fields(args, {"query", "profile"})
            query = args.get("query")
            profile = args.get("profile", "quick")
            if not isinstance(query, str) or not query.strip():
                raise ValueError("query must be a non-empty string")
            if not isinstance(profile, str) or profile not in SEARCH_PROFILES:
                raise ValueError(f"profile must be one of {sorted(SEARCH_PROFILES)}")
            try:
                # No source argument: the runner persists the adapter's own
                # provenance, so an MCP job can never be mislabelled here.
                job = self.runner.enqueue(query=query.strip(), profile=profile, submitter="mcp")
            except JobQueueFull:
                raise
            return {
                **job.as_dict(),
                "execution": "background",
                "source": self.provenance.kind,
                "provenance": self.provenance.as_dict(),
                "note": provenance_note(self.provenance.kind, self.provenance.strategy),
                "limits": {
                    "max_concurrency": self.runner.max_concurrency,
                    "max_queue": self.runner.max_queue,
                    "job_timeout_seconds": self.runner.job_timeout,
                },
            }

        if name == "get_job_status":
            self._only_fields(args, {"job_id"})
            job_id = self._positive_int(args, "job_id")
            report = job_report(self.conn, job_id)
            if report is None:
                raise ValueError(f"job {job_id} not found")
            return {
                **report,
                "run": _compact_run(report["run"]),
                "job": _safe_runner_status(self.runner.status(job_id)),
            }

        if name == "cancel_job":
            self._only_fields(args, {"job_id"})
            job_id = self._positive_int(args, "job_id")
            return self.runner.cancel(job_id)

        if name == "get_job_results":
            self._only_fields(args, {"job_id"})
            job_id = self._positive_int(args, "job_id")
            if self.repo.get_run(job_id) is None:
                raise ValueError(f"job {job_id} not found")
            return _agent_job_results(self.conn, job_id)

        if name == "create_scheduled_search":
            self._only_fields(args, {"query", "profile", "interval_seconds", "enabled"})
            query = args.get("query")
            profile = args.get("profile", "quick")
            interval_seconds = args.get("interval_seconds")
            enabled = args.get("enabled", True)
            if not isinstance(query, str) or not query.strip():
                raise ValueError("query must be a non-empty string")
            if not isinstance(profile, str) or profile not in SEARCH_PROFILES:
                raise ValueError(f"profile must be one of {sorted(SEARCH_PROFILES)}")
            if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, int):
                raise ValueError("interval_seconds must be an integer")
            if not isinstance(enabled, bool):
                raise ValueError("enabled must be a boolean")
            saved = self.runner.create_saved_search(
                query=query,
                profile=profile,
                interval_seconds=interval_seconds,
                enabled=enabled,
            )
            return {
                "search": saved,
                "source": self.provenance.kind,
                "provenance": self.provenance.as_dict(),
                "note": provenance_note(self.provenance.kind, self.provenance.strategy),
                "limits": {
                    "max_saved_searches": MAX_SAVED_SEARCHES,
                    "min_interval_seconds": MIN_INTERVAL_SECONDS,
                    "max_interval_seconds": MAX_INTERVAL_SECONDS,
                    "max_concurrency": self.runner.max_concurrency,
                    "max_queue": self.runner.max_queue,
                },
            }

        if name == "list_scheduled_searches":
            self._only_fields(args, {"limit"})
            limit = args.get("limit", MAX_SAVED_SEARCHES)
            if isinstance(limit, bool) or not isinstance(limit, int):
                raise ValueError("limit must be an integer")
            return {
                "scheduled_searches": self.runner.list_saved_searches(limit=limit),
                "source": self.provenance.kind,
                "note": provenance_note(self.provenance.kind, self.provenance.strategy),
            }

        if name == "toggle_scheduled_search":
            self._only_fields(args, {"search_id", "enabled"})
            search_id = self._positive_int(args, "search_id")
            enabled = args.get("enabled")
            if not isinstance(enabled, bool):
                raise ValueError("enabled must be a boolean")
            return {
                "search": self.runner.toggle_saved_search(search_id, enabled=enabled),
                "source": self.provenance.kind,
                "note": provenance_note(self.provenance.kind, self.provenance.strategy),
            }

        if name == "run_scheduled_search":
            self._only_fields(args, {"search_id"})
            search_id = self._positive_int(args, "search_id")
            job = self.runner.run_saved_search(search_id)
            return {
                **job.as_dict(),
                "search_id": search_id,
                "execution": "background",
                "source": self.provenance.kind,
                "provenance": self.provenance.as_dict(),
                "note": provenance_note(self.provenance.kind, self.provenance.strategy),
                "limits": {
                    "max_concurrency": self.runner.max_concurrency,
                    "max_queue": self.runner.max_queue,
                    "job_timeout_seconds": self.runner.job_timeout,
                },
            }

        if name == "get_scheduled_search_history":
            self._only_fields(args, {"search_id", "limit"})
            search_id = self._positive_int(args, "search_id")
            limit = args.get("limit", 20)
            if isinstance(limit, bool) or not isinstance(limit, int):
                raise ValueError("limit must be an integer")
            report = self.runner.saved_search_history(search_id, limit=limit)
            if report is None:
                raise ValueError(f"saved search {search_id} not found")
            return report

        if name == "get_corpus":
            self._only_fields(args, {"query", "topic", "limit"})
            query = args.get("query")
            topic = args.get("topic")
            limit = args.get("limit", 20)
            if query is not None and (not isinstance(query, str) or not query.strip()):
                raise ValueError("query must be a non-empty string when provided")
            if topic is not None and (not isinstance(topic, str) or not topic.strip()):
                raise ValueError("topic must be a non-empty string when provided")
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
                raise ValueError("limit must be an integer from 1 to 100")
            return {
                "counts": self.repo.counts(),
                "matching_comments": [
                    _safe_comment_match(self.conn, comment)
                    for comment in (self.repo.search_comments(query.strip(), limit) if query else [])
                ],
                "findings": [
                    _safe_finding(self.conn, item)
                    for item in self.repo.list_findings(topic=topic, limit=limit)
                ],
                "coverage_note": COVERAGE_NOTE,
                "citation_note": "Citations include exact quotes and collection provenance/status.",
            }

        if name == "get_evidence":
            self._only_fields(args, {"object_type", "object_id"})
            object_type = args.get("object_type")
            if object_type not in ("video", "comment"):
                raise ValueError("object_type must be video or comment")
            object_id = self._positive_int(args, "object_id")
            evidence_rows = self.repo.evidence_for(object_type, object_id)
            evidence_rows.sort(key=lambda row: int(row.get("id") or 0), reverse=True)
            object_info: dict[str, Any] | None = None
            if object_type == "video":
                row = self.conn.execute(
                    "SELECT id, source, source_id, url FROM video WHERE id = ?", (object_id,)
                ).fetchone()
                if row is not None:
                    object_info = dict(row)
            else:
                row = self.conn.execute(
                    "SELECT c.id, c.source_id, c.parent_source_id, v.id AS video_id, "
                    "v.source AS video_source, v.source_id AS video_source_id, v.url AS video_url "
                    "FROM comment c JOIN video v ON v.id = c.video_id WHERE c.id = ?",
                    (object_id,),
                ).fetchone()
                if row is not None:
                    object_info = dict(row)
            if object_info is not None:
                if object_type == "video":
                    object_info["url"] = _safe_video_url(object_info.get("url"), object_info.get("source"))
                else:
                    object_info["video_url"] = _safe_video_url(
                        object_info.get("video_url"), object_info.get("video_source")
                    )
            return {
                "object_type": object_type,
                "object_id": object_id,
                "object": object_info,
                "evidence": [_citation(self.conn, row) for row in evidence_rows[:MAX_EVIDENCE_PER_OBJECT]],
                "evidence_truncated": len(evidence_rows) > MAX_EVIDENCE_PER_OBJECT,
            }

        raise ValueError(f"unknown tool: {name}")

    @staticmethod
    def _only_fields(args: dict[str, Any], allowed: set[str]) -> None:
        unexpected = sorted(set(args) - allowed)
        if unexpected:
            raise ValueError(f"unexpected argument(s): {', '.join(unexpected)}")

    @staticmethod
    def _positive_int(args: dict[str, Any], field: str) -> int:
        value = args.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{field} must be a positive integer")
        return value


def serve_stdio(
    conn: sqlite3.Connection,
    adapter: CollectionAdapter | Callable[[], SourceAdapter],
    *,
    reader: TextIO = sys.stdin,
    writer: TextIO = sys.stdout,
) -> None:
    """Run MCP's newline-delimited stdio transport until the input closes.

    ``adapter`` is a provenance-bound registry entry. A bare factory is still
    accepted for compatibility but its adapter is classified on the spot; if
    it cannot be classified, the run is marked ``unknown`` rather than fixture.

    stdout is reserved for protocol messages. Diagnostics belong on stderr.
    """
    adapter = _as_collection_adapter(adapter)
    server = MCPServer(conn, adapter)
    for line in reader:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            response = MCPServer._rpc_error(None, -32700, "Parse error")
        else:
            response = server.handle(message)
        if response is not None:
            writer.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
            writer.flush()
    server.close()
