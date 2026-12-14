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
import sqlite3
import sys
from collections.abc import Callable
from typing import Any, TextIO

from .api import _run_results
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
                "Get the persisted status, observed page/evidence counts and coverage note "
                "for a job."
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
            return {**report, "job": self.runner.status(job_id)}

        if name == "cancel_job":
            self._only_fields(args, {"job_id"})
            job_id = self._positive_int(args, "job_id")
            return self.runner.cancel(job_id)

        if name == "get_job_results":
            self._only_fields(args, {"job_id"})
            job_id = self._positive_int(args, "job_id")
            if self.repo.get_run(job_id) is None:
                raise ValueError(f"job {job_id} not found")
            return _run_results(self.conn, job_id)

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
                "matching_comments": self.repo.search_comments(query.strip(), limit) if query else [],
                "findings": self.repo.list_findings(topic=topic, limit=limit),
                "coverage_note": COVERAGE_NOTE,
            }

        if name == "get_evidence":
            self._only_fields(args, {"object_type", "object_id"})
            object_type = args.get("object_type")
            if object_type not in ("video", "comment"):
                raise ValueError("object_type must be video or comment")
            object_id = self._positive_int(args, "object_id")
            return {
                "object_type": object_type,
                "object_id": object_id,
                "evidence": self.repo.evidence_for(object_type, object_id),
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
