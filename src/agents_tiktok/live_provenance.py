"""Read explicit discovery-route evidence from persisted live-run metadata."""

from __future__ import annotations

from typing import Any


def discovery_router_traces(meta: Any) -> list[dict[str, Any]]:
    """Return router traces from the known persisted metadata layouts.

    Older runs store traces in ``batch_meta[*].discovery_router``. Query
    expansion stores them under ``query_expansion.terms[*].source_meta[*]``.
    This intentionally follows only those schema paths; it does not search
    arbitrary nested metadata for a matching adapter name.
    """
    if not isinstance(meta, dict):
        return []

    traces: list[dict[str, Any]] = []

    def append_trace(source_meta: Any) -> None:
        if not isinstance(source_meta, dict):
            return
        trace = source_meta.get("discovery_router")
        if isinstance(trace, dict):
            traces.append(trace)

    batches = meta.get("batch_meta")
    if isinstance(batches, list):
        for batch in batches:
            append_trace(batch)

    expansion = meta.get("query_expansion")
    reports = expansion if isinstance(expansion, list) else [expansion]
    for report in reports:
        if not isinstance(report, dict):
            continue
        terms = report.get("terms")
        if not isinstance(terms, list):
            continue
        for term in terms:
            if not isinstance(term, dict):
                continue
            source_metas = term.get("source_meta")
            if not isinstance(source_metas, list):
                continue
            for source_meta in source_metas:
                append_trace(source_meta)

    return traces
