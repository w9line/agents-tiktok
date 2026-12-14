"""Asynchronous job execution for collection runs.

Jobs are plain rows plus a worker function, so the service works without a
broker. ``run_job`` is synchronous and testable; the CLI/HTTP/MCP surfaces may
run it inline (live fallback path) or hand it to the bounded background runner
in :mod:`agents_tiktok.async_runner`.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .db import transaction
from .discovery import DiscoveryError
from .model_adapters import (
    ANALYSIS_PROMPT_VERSION,
    SYSTEMONE_PROMPT_VERSION,
    AdapterUnavailable,
    CommentAnalysis,
    CommentInput,
    GigaChatAdapter,
    JevTypedDecisionAdapter,
    SystemOneNoulAdapter,
    VideoContext,
)
from .repository import IngestStats, Repository
from .sources import SEARCH_PROFILES, SourceAdapter

DEFAULT_ANALYSIS_BATCH_SIZE = 20
MAX_ANALYSIS_BATCH_SIZE = 128

# ``comment_analysis.provider`` values produced by each selectable provider.
# ``systemone`` is the direct Jev SystemOne ``noul`` route; ``jev`` remains the
# LiteLLM ``/v1/decisions`` route. They are separate contracts, not aliases.
PROVIDER_LABELS = {
    "jev": "jev-typed",
    "systemone": "jev-systemone",
    "gigachat": "gigachat",
}


def _configured_analysis(
    explicit_adapter: Any | None,
    explicit_batch_size: int | None,
) -> tuple[Any | None, str | None, str | None, int, str | None]:
    """Resolve opt-in analysis; bad model configuration is recorded, not fatal to collection."""
    selected = os.environ.get("COMMENT_ANALYSIS_PROVIDER", "").strip().lower()
    adapter = explicit_adapter
    provider = (
        str(getattr(adapter, "provider", "custom"))
        if adapter is not None
        else PROVIDER_LABELS.get(selected, selected or None)
    )
    model = str(getattr(adapter, "model", "custom")) if adapter is not None else None
    setup_error = None
    batch_config_error = None
    if explicit_batch_size is not None:
        if isinstance(explicit_batch_size, bool) or not 1 <= explicit_batch_size <= MAX_ANALYSIS_BATCH_SIZE:
            raise ValueError(f"analysis_batch_size must be from 1 to {MAX_ANALYSIS_BATCH_SIZE}")
        batch_size = explicit_batch_size
    else:
        try:
            batch_size = int(os.environ.get("COMMENT_ANALYSIS_BATCH_SIZE", str(DEFAULT_ANALYSIS_BATCH_SIZE)))
            if not 1 <= batch_size <= MAX_ANALYSIS_BATCH_SIZE:
                raise ValueError
        except ValueError:
            batch_size = DEFAULT_ANALYSIS_BATCH_SIZE
            batch_config_error = (
                f"COMMENT_ANALYSIS_BATCH_SIZE must be an integer from 1 to {MAX_ANALYSIS_BATCH_SIZE}"
            )
    if adapter is None and selected:
        try:
            if selected == "gigachat":
                adapter = GigaChatAdapter.from_env()
                model = adapter.model
            elif selected == "jev":
                adapter = JevTypedDecisionAdapter.from_env()
                model = adapter.model
            elif selected == "systemone":
                adapter = SystemOneNoulAdapter.from_env()
                model = adapter.model
            else:
                raise AdapterUnavailable(
                    "COMMENT_ANALYSIS_PROVIDER must be 'gigachat', 'jev' or 'systemone'"
                )
        except Exception as exc:  # noqa: BLE001 - model setup must not block source ingestion
            setup_error = f"{type(exc).__name__}: {exc}"
            if selected == "gigachat":
                model = os.environ.get("GIGACHAT_MODEL")
            elif selected == "jev":
                model = os.environ.get("JEV_MODEL", "jev")
            elif selected == "systemone":
                # Direct upstream name, never the gateway alias.
                model = os.environ.get("SYSTEMONE_MODEL", "jev-1.13-free")
            else:
                model = "unconfigured"
    if adapter is not None or selected:
        setup_error = setup_error or batch_config_error
    if explicit_adapter is not None and not provider:
        provider = "custom"
    return adapter, provider, model, batch_size, setup_error


def _video_context(video: Any, query: str) -> VideoContext:
    raw = video.raw if isinstance(video.raw, dict) else {}

    def field(*names: str) -> str:
        for name in names:
            value = raw.get(name)
            if isinstance(value, str):
                return value
        return ""

    return VideoContext(
        video_id=str(video.source_id),
        description=video.description or "",
        transcript=field("transcript", "transcript_text", "video_transcript"),
        ocr=field("ocr", "ocr_text", "video_ocr"),
        raw=raw,
        research_query=query,
    )


def _analysis_error(
    video: VideoContext,
    comment: CommentInput,
    provider: str,
    model: str,
    error: str,
    prompt_version: str = ANALYSIS_PROMPT_VERSION,
) -> CommentAnalysis:
    return CommentAnalysis(
        comment_id=comment.comment_id,
        status="error",
        decision=None,
        score=None,
        rationale=None,
        evidence_quote=None,
        model=model,
        provider=provider,
        raw_input={
            "video": {
                "video_id": video.video_id,
                "research_query": video.research_query,
                "description": video.description,
                "transcript": video.transcript,
                "ocr": video.ocr,
                "source": video.raw,
            },
            "comment": {"comment_id": comment.comment_id, "text": comment.text, "source": comment.raw},
            "parent_comment": (
                {"comment_id": comment.parent_comment_id, "text": comment.parent_text}
                if comment.parent_text is not None
                else None
            ),
        },
        error=error[:500],
        prompt_version=prompt_version,
    )


def _analyze_item(
    repo: Repository,
    run_id: int,
    item: Any,
    query: str,
    adapter: Any | None,
    provider: str,
    model: str,
    batch_size: int,
    setup_error: str | None,
    analysis_prompt_version: str,
    seen_comment_ids: set[int],
    summary: dict[str, Any],
    pages_fetched: int,
    cancelled: Callable[[], bool],
) -> bool:
    targets = repo.comment_analysis_targets(run_id, item.video.source, item.video.source_id)
    if not item.comments:
        return True
    parent_by_source_id = {comment.source_id: comment.text for comment in item.comments}
    video = _video_context(item.video, query)
    inputs = [
        CommentInput(
            comment_id=str(comment.source_id),
            text=comment.text,
            parent_comment_id=comment.parent_source_id,
            parent_text=parent_by_source_id.get(comment.parent_source_id),
            raw=comment.raw,
        )
        for comment in item.comments
    ]
    for offset in range(0, len(inputs), batch_size):
        if cancelled():
            summary["interrupted"] = True
            return False
        chunk = inputs[offset : offset + batch_size]
        prepared: list[tuple[CommentInput, dict[str, int]]] = []
        for comment in chunk:
            target = targets.get(comment.comment_id)
            if target is None:
                summary["comments_total"] += 1
                summary["comments_error"] += 1
                summary["errors"].append("collected comment has no run-linked source evidence")
                continue
            if target["comment_id"] in seen_comment_ids:
                continue
            seen_comment_ids.add(target["comment_id"])
            prepared.append((comment, target))
        if not prepared:
            continue
        summary["comments_total"] += len(prepared)
        summary["batches"] += 1
        comments = [comment for comment, _ in prepared]
        if setup_error:
            results = [
                _analysis_error(video, c, provider, model, setup_error, analysis_prompt_version)
                for c in comments
            ]
        elif adapter is None:
            continue
        else:
            try:
                results = adapter.analyze(video, comments)
                result_ids = [result.comment_id for result in results]
                input_ids = [comment.comment_id for comment in comments]
                if len(results) != len(comments) or result_ids != input_ids:
                    raise ValueError("model adapter result mapping did not match the input comments")
            except Exception as exc:  # noqa: BLE001 - retain every collected comment on model failures
                error = f"{type(exc).__name__}: {exc}"[:500]
                results = [
                    _analysis_error(video, c, provider, model, error, analysis_prompt_version)
                    for c in comments
                ]
        for (_, target), result in zip(prepared, results, strict=True):
            try:
                repo.add_comment_analysis(
                    run_id=run_id,
                    comment_id=target["comment_id"],
                    source_evidence_id=target["source_evidence_id"],
                    provider=result.provider or provider,
                    model=result.model or model,
                    prompt_version=result.prompt_version or analysis_prompt_version,
                    status=result.status,
                    decision=result.decision,
                    score=result.score,
                    confidence=result.confidence,
                    rationale=result.rationale,
                    evidence_quote=result.evidence_quote,
                    raw_input=result.raw_input,
                    raw_response=result.raw_response,
                    error=result.error,
                )
                count_key = "comments_analyzed" if result.status == "analyzed" else "comments_error"
                summary[count_key] += 1
                if result.status == "error" and result.error:
                    summary["errors"].append(result.error[:500])
            except Exception as exc:  # noqa: BLE001 - annotation persistence cannot roll back source data
                summary["comments_error"] += 1
                summary["errors"].append(f"analysis persistence failed: {type(exc).__name__}: {exc}"[:500])
        progress_summary = dict(summary)
        progress_summary["status"] = "running"
        progress_summary["errors"] = summary["errors"][-20:]
        repo.update_progress(
            run_id,
            pages_fetched=pages_fetched,
            meta={"comment_analysis": progress_summary},
        )
    return True


class JobCancelled(Exception):
    """Internal signal used to stop a cooperative background job."""

    def __init__(self, message: str, *, pages_fetched: int = 0) -> None:
        super().__init__(message)
        self.pages_fetched = pages_fetched


@dataclass
class JobOutcome:
    run_id: int
    status: str
    stats: IngestStats
    pages_fetched: int
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "pages_fetched": self.pages_fetched,
            "stats": self.stats.as_dict(),
            "error": self.error,
        }


def run_job(
    conn: sqlite3.Connection,
    adapter: SourceAdapter,
    *,
    query: str,
    profile: str = "quick",
    meta: dict[str, Any] | None = None,
    run_id: int | None = None,
    cancelled: Callable[[], bool] | None = None,
    analysis_adapter: Any | None = None,
    analysis_batch_size: int | None = None,
) -> JobOutcome:
    """Execute one search job end to end.

    A failing batch does not discard batches already committed: the run is
    marked ``partial`` and the error is recorded. A failure before any batch
    commits marks the run ``failed``.

    ``run_id`` lets a background runner use the already-enqueued collection row,
    so the job ID is also the evidence/results ID. ``cancelled`` is checked at
    adapter and batch boundaries; committed batches are retained on cancel.
    """
    if profile not in SEARCH_PROFILES:
        raise ValueError(f"unknown profile: {profile}; expected one of {sorted(SEARCH_PROFILES)}")

    analyzer, selected_provider, selected_model, analysis_batch_size, analysis_setup_error = (
        _configured_analysis(analysis_adapter, analysis_batch_size)
    )
    analysis_enabled = analyzer is not None or analysis_setup_error is not None
    analysis_provider = selected_provider or "unconfigured"
    analysis_model = selected_model or "unconfigured"
    analysis_prompt_version = (
        str(getattr(analyzer, "prompt_version", SYSTEMONE_PROMPT_VERSION))
        if analysis_provider == "jev-systemone"
        else ANALYSIS_PROMPT_VERSION
    )
    analysis_summary: dict[str, Any] = {
        "enabled": analysis_enabled,
        "status": "running" if analysis_enabled else "disabled",
        "provider": analysis_provider if analysis_enabled else None,
        "model": analysis_model if analysis_enabled else None,
        "prompt_version": analysis_prompt_version if analysis_enabled else None,
        "batch_size": analysis_batch_size,
        "batch_semantics": "bounded local batches; one model request per comment",
        "advisory_only": True,
        "corpus_filtered": False,
        "comments_total": 0,
        "comments_analyzed": 0,
        "comments_error": 0,
        "batches": 0,
        "interrupted": False,
        "errors": [],
    }
    if analysis_setup_error:
        analysis_summary["errors"].append(analysis_setup_error[:500])

    repo = Repository(conn)
    run_id = run_id if run_id is not None else repo.start_run(adapter.name, query, profile, meta=meta)
    existing_run = repo.get_run(run_id) or {}
    existing_meta = existing_run.get("meta", {})
    previous_stats = existing_meta.get("ingest_stats", {})
    totals = {
        key: int(previous_stats.get(key, 0))
        for key in (
            "videos_inserted", "videos_updated", "videos_unchanged",
            "comments_inserted", "comments_updated", "comments_unchanged", "evidence_created",
        )
    }
    pages = int(existing_run.get("pages_fetched", 0))
    committed_batches = int(existing_meta.get("batches_committed", existing_meta.get("batches", 0)))
    error: str | None = None
    batch_errors: list[str] = list(existing_meta.get("batch_errors", []))
    batch_meta: list[dict[str, Any]] = list(existing_meta.get("batch_meta", []))
    discovery_reports: list[dict[str, Any]] = list(existing_meta.get("discovery_reports", []))
    query_expansion_reports: list[dict[str, Any]] = []
    was_cancelled = False
    analyzed_comment_ids: set[int] = set()

    def check_cancelled() -> bool:
        return cancelled is not None and cancelled()

    def report_search_progress(progress: dict[str, Any]) -> None:
        if check_cancelled():
            pages_observed = progress.get("pages_fetched", 0)
            observed_pages = (
                pages_observed
                if isinstance(pages_observed, int) and not isinstance(pages_observed, bool)
                else 0
            )
            raise JobCancelled("cancelled by request", pages_fetched=observed_pages)
        observed = progress.get("pages_fetched", 0)
        repo.update_progress(
            run_id,
            pages_fetched=observed if isinstance(observed, int) and not isinstance(observed, bool) else 0,
            meta={"query_expansion_progress": progress},
        )

    def persist_scale_attempt(
        checkpoint: dict[str, Any],
        request_info: dict[str, Any],
        limits: dict[str, int | float],
    ) -> None:
        repo.update_progress(
            run_id,
            pages_fetched=pages,
            meta={
                "scale_checkpoint": checkpoint,
                "scale_limits": limits,
                "scale_progress": {
                    "videos_discovered": checkpoint.get("total_videos", 0),
                    "comments_collected": checkpoint.get("total_comments", 0),
                    "api_pages": checkpoint.get("api_pages", 0),
                    "api_attempts": checkpoint.get("api_attempts", 0),
                },
                "scale_request_in_flight": request_info,
            },
        )

    scale_checkpoint = existing_meta.get("scale_checkpoint")
    batches: Any = []
    try:
        if check_cancelled():
            raise JobCancelled("cancelled by request")
        # Page-at-a-time collection is reserved for the large profile. Adapters
        # such as QueryExpansionAdapter may expose an inner iterator via
        # __getattr__; using it for quick/wide would bypass their normal search
        # pipeline (expansion, fallback, and provenance).
        iterator_factory: Any = getattr(adapter, "iter_batches", None) if profile == "very_deep" else None
        if callable(iterator_factory):
            batches = iterator_factory(
                query,
                profile,
                checkpoint=scale_checkpoint,
                progress_callback=persist_scale_attempt,
            )
        else:
            search_with_progress: Any = getattr(adapter, "search_with_progress", None)
            if callable(search_with_progress):
                batches = list(search_with_progress(query, profile, progress_callback=report_search_progress))
            else:
                batches = adapter.search(query, profile)
        if check_cancelled():
            raise JobCancelled("cancelled by request")
    except DiscoveryError as exc:
        # Live fallback exhausted every discovery adapter. This is never success
        # and never a silent zero-result: observed pages are preserved.
        if check_cancelled():
            was_cancelled = True
            error = "cancelled by request"
            batches = []
        else:
            error = f"{type(exc).__name__}: {exc}"
            repo.finish_run(
                run_id,
                "failed",
                pages_fetched=exc.pages_fetched,
                error=error,
                meta={"discovery_router": exc.as_dict()},
            )
            return JobOutcome(run_id, "failed", IngestStats(), exc.pages_fetched, error)
    except JobCancelled as exc:
        was_cancelled = True
        error = str(exc)
        pages = exc.pages_fetched
        batches = []
    except Exception as exc:  # noqa: BLE001 - recorded, not swallowed
        if check_cancelled():
            was_cancelled = True
            error = "cancelled by request"
            batches = []
        else:
            error = f"{type(exc).__name__}: {exc}"
            repo.finish_run(run_id, "failed", error=error)
            return JobOutcome(run_id, "failed", IngestStats(), 0, error)

    iterator = iter(batches)
    while True:
        try:
            batch = next(iterator)
        except StopIteration:
            break
        except DiscoveryError as exc:
            error = f"{type(exc).__name__}: {exc}"
            pages += exc.pages_fetched
            repo.update_progress(run_id, pages_fetched=pages, meta={"discovery_router": exc.as_dict()})
            break
        except Exception as exc:  # noqa: BLE001 - page-source failures preserve prior commits
            failed_checkpoint = getattr(exc, "scale_checkpoint", None)
            if isinstance(failed_checkpoint, dict):
                repo.update_progress(
                    run_id,
                    pages_fetched=pages,
                    meta={
                        "scale_checkpoint": failed_checkpoint,
                        "scale_limits": getattr(exc, "scale_limits", {}),
                        "scale_progress": {
                            "videos_discovered": failed_checkpoint.get("total_videos", 0),
                            "comments_collected": failed_checkpoint.get("total_comments", 0),
                            "api_pages": failed_checkpoint.get("api_pages", 0),
                            "api_attempts": failed_checkpoint.get("api_attempts", 0),
                        },
                        "scale_last_failed_page": getattr(exc, "scale_failed_page", {}),
                        "scale_last_error": str(exc)[:500],
                        "scale_request_in_flight": None,
                    },
                )
            if check_cancelled():
                was_cancelled = True
                error = "cancelled by request; committed batches were kept"
            else:
                error = f"{type(exc).__name__}: {exc}"
            break
        if check_cancelled():
            was_cancelled = True
            error = "cancelled by request; committed batches were kept"
            break
        # Preserve observed source coverage even when persistence fails; router
        # traces also include pages counted by failed provider attempts.
        pages += batch.pages_fetched
        route_trace = batch.meta.get("discovery_router", {})
        pages += int(route_trace.get("pages_fetched_failed_attempts", 0))
        batch_metadata = dict(batch.meta)
        query_expansion_report = batch_metadata.pop("query_expansion", None)
        if isinstance(query_expansion_report, dict):
            query_expansion_reports.append(query_expansion_report)
        stored_batch_meta = {key: value for key, value in batch.meta.items() if key != "scale_checkpoint"}
        batch_meta.append(stored_batch_meta)
        batch_errors.extend(batch.errors)
        discovery_report = batch.meta.get("discovery")
        if isinstance(discovery_report, dict):
            discovery_reports.append(discovery_report)
        try:
            with transaction(conn):
                stats = repo.ingest_batch(run_id, batch)
                for key, value in stats.as_dict().items():
                    totals[key] += value
                committed_batches += 1
                progress_meta: dict[str, Any] = {
                    "batches_seen": len(batch_meta),
                    "batches_committed": committed_batches,
                    "ingest_stats": dict(totals),
                    "batch_meta": batch_meta,
                    "batch_errors": batch_errors,
                    "scale_request_in_flight": None,
                }
                if isinstance(batch.meta.get("scale_checkpoint"), dict):
                    progress_meta["scale_checkpoint"] = batch.meta["scale_checkpoint"]
                    progress_meta["scale_progress"] = batch.meta.get("progress", {})
                    progress_meta["scale_limits"] = batch.meta.get("limits", {})
                    progress_meta["scale_stop_reason"] = batch.meta.get("stop_reason")
                repo.update_progress(run_id, pages_fetched=pages, meta=progress_meta)
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
            break
        if analysis_enabled:
            for item in batch.videos:
                completed = _analyze_item(
                    repo,
                    run_id,
                    item,
                    query,
                    analyzer,
                    analysis_provider,
                    analysis_model,
                    analysis_batch_size,
                    analysis_setup_error,
                    analysis_prompt_version,
                    analyzed_comment_ids,
                    analysis_summary,
                    pages,
                    check_cancelled,
                )
                if not completed:
                    was_cancelled = True
                    error = "cancelled by request; committed collection records were kept"
                    break
        if was_cancelled:
            break
        repo.update_progress(
            run_id,
            pages_fetched=pages,
            meta={"batches_seen": len(batch_meta), "batches_committed": committed_batches},
        )

    if was_cancelled:
        status = "cancelled"
    elif error is not None:
        status = "partial" if committed_batches else "failed"
    elif batch_errors:
        # A browser/index batch with observed pages and errors is partial, never
        # successful. Empty/challenged responses with no observed pages fail.
        status = "partial" if pages > 0 else "failed"
        error = "; ".join(batch_errors[:20])
    else:
        status = "succeeded"

    run_meta: dict[str, Any] = {
        "batches": committed_batches,
        "profile": profile,
        "batch_meta": batch_meta,
        "batch_errors": batch_errors,
        "stats": totals,
        # Browser collector names retained for consumers of the live adapter.
        "collection_errors": batch_errors,
        "collection_batches": batch_meta,
    }
    if discovery_reports:
        run_meta["discovery_reports"] = discovery_reports
    if query_expansion_reports:
        run_meta["query_expansion"] = (
            query_expansion_reports[0] if len(query_expansion_reports) == 1 else query_expansion_reports
        )
    collected_comment_count = int(
        conn.execute(
            "SELECT COUNT(DISTINCT object_id) FROM evidence "
            "WHERE run_id = ? AND object_type = 'comment'",
            (run_id,),
        ).fetchone()[0]
    )
    if analysis_enabled:
        errors = analysis_summary["comments_error"]
        analyzed = analysis_summary["comments_analyzed"]
        analysis_summary["comments_collected"] = collected_comment_count
        analysis_summary["comments_pending"] = max(
            0, collected_comment_count - analysis_summary["comments_total"]
        )
        if analysis_summary["interrupted"] or analysis_summary["comments_pending"]:
            analysis_summary["status"] = "partial"
        elif errors == 0:
            analysis_summary["status"] = "complete"
        else:
            analysis_summary["status"] = "partial" if analyzed else "failed"
        analysis_summary["errors"] = analysis_summary["errors"][:20]
        run_meta["comment_analysis"] = analysis_summary
    else:
        analysis_summary["comments_collected"] = collected_comment_count
        run_meta["comment_analysis"] = analysis_summary
    repo.finish_run(
        run_id,
        status,
        pages_fetched=pages,
        error=error,
        meta=run_meta,
    )
    return JobOutcome(run_id, status, IngestStats(**totals), pages, error)


def resume_job(
    conn: sqlite3.Connection,
    adapter: SourceAdapter,
    *,
    run_id: int,
    cancelled: Callable[[], bool] | None = None,
) -> JobOutcome:
    """Resume a terminal interrupted very-deep run from its last committed page."""
    repo = Repository(conn)
    run = repo.get_run(run_id)
    if run is None:
        raise ValueError(f"run {run_id} not found")
    if run["profile"] != "very_deep":
        raise ValueError("only very_deep runs support resumable page collection")
    if not callable(getattr(adapter, "iter_batches", None)):
        raise ValueError("configured adapter does not support resumable page collection")
    repo.reopen_run(run_id)
    return run_job(
        conn,
        adapter,
        query=str(run["query"]),
        profile=str(run["profile"]),
        run_id=run_id,
        cancelled=cancelled,
    )


def job_report(conn: sqlite3.Connection, run_id: int) -> dict[str, Any] | None:
    """Status + results for one run, including evidence counts."""
    repo = Repository(conn)
    run = repo.get_run(run_id)
    if run is None:
        return None
    counts = repo.counts()
    evidence = conn.execute("SELECT COUNT(*) FROM evidence WHERE run_id = ?", (run_id,)).fetchone()[0]
    return {
        "run": run,
        "evidence_for_run": int(evidence),
        "corpus_counts": counts,
        "coverage_note": (
            "Counts reflect what was actually stored for this run. "
            "They are not a claim of complete TikTok coverage."
        ),
    }


def dump_run_meta(run: dict[str, Any]) -> str:
    return json.dumps(run.get("meta", {}), ensure_ascii=False, sort_keys=True)
