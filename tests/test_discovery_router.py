from __future__ import annotations

from collections.abc import Callable

import pytest

from agents_tiktok.db import connect, init_db
from agents_tiktok.discovery import (
    MAX_ADAPTERS,
    MAX_RETRIES_PER_ADAPTER,
    BraveBackend,
    DiscoveryAdapterRouter,
    DiscoveryError,
    FetchResponse,
    IndexDiscoveryAdapter,
)
from agents_tiktok.jobs import job_report, run_job
from agents_tiktok.models import CollectionBatch, VideoRecord, VideoWithComments
from agents_tiktok.sources import TikTokAdapter


def _batch(*, pages: int = 1, videos: int = 0, errors: tuple[str, ...] = ()) -> CollectionBatch:
    records = tuple(
        VideoWithComments(
            video=VideoRecord(
                source="tiktok",
                source_id=f"test-{index}",
                url=f"https://www.tiktok.com/@_/video/test-{index}",
                description="local test record",
            )
        )
        for index in range(videos)
    )
    return CollectionBatch(videos=records, pages_fetched=pages, errors=errors)


class StubAdapter:
    def __init__(self, name: str, action: Callable[[str, str], list[CollectionBatch]]) -> None:
        self.name = name
        self.action = action
        self.calls = 0

    def search(self, query: str, profile: str) -> list[CollectionBatch]:
        self.calls += 1
        return self.action(query, profile)


def test_retries_then_falls_back_and_persists_trace_and_progress(conn):
    primary = StubAdapter("primary", lambda _query, _profile: _raise_connection())
    backup = StubAdapter("backup", lambda _query, _profile: [_batch(videos=1)])
    sleeps: list[float] = []
    router = DiscoveryAdapterRouter(
        [primary, backup], max_retries_per_adapter=1, retry_delay_seconds=0.1, sleep=sleeps.append
    )

    outcome = run_job(conn, router, query="an observed query")

    assert primary.calls == 2
    assert backup.calls == 1
    assert sleeps == [0.1]
    assert outcome.status == "partial"
    assert "discovery fallback used" in (outcome.error or "")
    assert outcome.pages_fetched == 1  # exceptions do not claim unknown pages
    report = job_report(conn, outcome.run_id)
    trace = report["run"]["meta"]["batch_meta"][0]["discovery_router"]
    assert trace["selected_adapter"] == "backup"
    assert trace["fallback_used"] is True
    assert [(item["adapter"], item["status"]) for item in trace["attempts"]] == [
        ("primary", "failed"),
        ("primary", "failed"),
        ("backup", "selected"),
    ]
    assert report["run"]["meta"]["batch_errors"] == [outcome.error]
    assert report["run"]["pages_fetched"] == 1


def _raise_connection() -> list[CollectionBatch]:
    raise ConnectionError("provider connection failed")


def test_search_index_results_are_partial_in_persisted_job_provenance(conn):
    class Indexed:
        name = "brave"

        def search(self, query, limit, timeout):
            from agents_tiktok.discovery import BackendReport, SearchHit

            return BackendReport(
                backend=self.name,
                status="ok",
                requested_limit=limit,
                results=(SearchHit("https://www.tiktok.com/@a/video/100", "indexed title"),),
                http_status=200,
            )

    adapter = IndexDiscoveryAdapter([Indexed()], limit=3)
    outcome = run_job(conn, adapter, query="AI router")

    assert outcome.status == "partial"
    report = job_report(conn, outcome.run_id)
    assert report is not None
    assert report["run"]["meta"]["discovery_reports"][0]["status"] == "partial"
    assert any("search-index results are partial" in error for error in report["run"]["meta"]["batch_errors"])
    indexed = report["run"]["meta"]["batch_meta"][0]["discovery"]["results"][0]
    assert indexed["backends"] == ["brave"]
    assert indexed["url"] == "https://www.tiktok.com/@a/video/100"


def test_brave_rate_limit_is_not_retried_and_fails_over_once():
    calls = 0

    def rate_limited(request, timeout):
        nonlocal calls
        calls += 1
        return FetchResponse(429, b"rate limited")

    index = IndexDiscoveryAdapter([BraveBackend(fetcher=rate_limited)], limit=2)
    fallback = StubAdapter("fallback", lambda _query, _profile: [_batch(videos=1)])
    sleeps: list[float] = []
    router = DiscoveryAdapterRouter(
        [index, fallback], max_retries_per_adapter=3, retry_delay_seconds=1, sleep=sleeps.append
    )

    (batch,) = router.search("AI router", "quick")

    assert calls == 1
    assert sleeps == []
    trace = batch.meta["discovery_router"]
    assert trace["attempts"][0]["retryable"] is False
    assert trace["selected_adapter"] == "fallback"
    assert trace["fallback_used"] is True


def test_transient_retry_can_recover_without_using_fallback():
    calls = 0
    backup_calls = 0
    sleeps: list[float] = []

    def flaky(_query: str, _profile: str) -> list[CollectionBatch]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError("provider timed out")
        return [_batch(videos=1)]

    def backup(_query: str, _profile: str) -> list[CollectionBatch]:
        nonlocal backup_calls
        backup_calls += 1
        return [_batch(videos=1)]

    primary = StubAdapter("primary", flaky)
    secondary = StubAdapter("secondary", backup)
    result = DiscoveryAdapterRouter(
        [primary, secondary], max_retries_per_adapter=1, retry_delay_seconds=0.05, sleep=sleeps.append
    ).search("query", "quick")

    assert primary.calls == 2
    assert secondary.calls == backup_calls == 0
    assert sleeps == [0.05]
    trace = result[0].meta["discovery_router"]
    assert trace["fallback_used"] is False
    assert [attempt["status"] for attempt in trace["attempts"]] == ["failed", "selected"]


def test_valid_zero_results_stop_fallback_instead_of_becoming_an_error(conn):
    primary = StubAdapter("primary", lambda _query, _profile: [_batch()])
    secondary = StubAdapter("secondary", lambda _query, _profile: [_batch(videos=1)])
    db = connect(":memory:")
    try:
        init_db(db)
        outcome = run_job(db, DiscoveryAdapterRouter([primary, secondary]), query="no matches")
        assert outcome.status == "succeeded"
        assert outcome.stats.videos_inserted == 0
        assert outcome.pages_fetched == 1
        assert primary.calls == 1 and secondary.calls == 0
        trace = job_report(db, outcome.run_id)["run"]["meta"]["batch_meta"][0]["discovery_router"]
        assert trace["attempts"][0]["zero_results"] is True
    finally:
        db.close()


def test_failed_page_progress_is_counted_when_a_fallback_succeeds(conn):
    primary = StubAdapter(
        "primary", lambda _query, _profile: [_batch(pages=2, errors=("search page unavailable",))]
    )
    backup = StubAdapter("backup", lambda _query, _profile: [_batch(pages=1, videos=1)])

    outcome = run_job(
        conn, DiscoveryAdapterRouter([primary, backup], max_retries_per_adapter=0), query="query"
    )

    assert outcome.status == "partial"
    assert outcome.pages_fetched == 3
    report = job_report(conn, outcome.run_id)
    assert report["run"]["pages_fetched"] == 3
    trace = report["run"]["meta"]["batch_meta"][0]["discovery_router"]
    assert trace["pages_fetched_failed_attempts"] == 2
    assert trace["attempts"][0]["pages_fetched"] == 2


def test_failed_results_retry_and_exhaustion_are_honestly_recorded(conn):
    source_errors = StubAdapter(
        "empty-provider", lambda _query, _profile: [_batch(errors=("response body was empty",))]
    )
    network_errors = StubAdapter("offline-provider", lambda _query, _profile: _raise_connection())
    router = DiscoveryAdapterRouter(
        [source_errors, network_errors],
        max_retries_per_adapter=1,
        retry_delay_seconds=0,
        sleep=lambda _: None,
    )

    outcome = run_job(conn, router, query="query")

    assert outcome.status == "failed"
    assert outcome.pages_fetched == 2  # both observed failed-provider pages
    assert "empty-provider attempt 1" in (outcome.error or "")
    assert "response body was empty" in (outcome.error or "")
    assert "offline-provider attempt 2" in (outcome.error or "")
    report = job_report(conn, outcome.run_id)
    assert report["run"]["status"] == "failed"
    assert report["run"]["pages_fetched"] == 2
    trace = report["run"]["meta"]["discovery_router"]
    assert trace["pages_fetched"] == 2
    assert len(trace["attempts"]) == 4
    assert all(item["status"] == "failed" for item in trace["attempts"])


def test_unverified_empty_adapter_output_falls_through_to_next_adapter():
    bad = StubAdapter("bad", lambda _query, _profile: [])
    good = StubAdapter("good", lambda _query, _profile: [_batch(videos=1)])
    batches = DiscoveryAdapterRouter([bad, good], max_retries_per_adapter=3).search("query", "quick")

    assert bad.calls == 1  # protocol errors are not retried as transient failures
    assert good.calls == 1
    trace = batches[0].meta["discovery_router"]
    assert trace["attempts"][0]["error"].startswith("DiscoveryAdapterError:")
    assert trace["selected_adapter"] == "good"
    assert batches[0].errors and "discovery fallback used" in batches[0].errors[0]


def test_partial_data_with_page_errors_is_kept_without_fallback(conn):
    primary = StubAdapter(
        "primary", lambda _query, _profile: [_batch(videos=1, errors=("next page failed",))]
    )
    backup = StubAdapter("backup", lambda _query, _profile: [_batch(videos=1)])

    outcome = run_job(conn, DiscoveryAdapterRouter([primary, backup]), query="query")

    assert outcome.status == "partial"
    assert outcome.stats.videos_inserted == 1
    assert primary.calls == 1 and backup.calls == 0
    assert "next page failed" in (outcome.error or "")


def test_router_configuration_has_hard_attempt_and_adapter_caps():
    adapter = StubAdapter("one", lambda _query, _profile: [_batch()])
    with pytest.raises(ValueError, match="max_retries_per_adapter"):
        DiscoveryAdapterRouter([adapter], max_retries_per_adapter=MAX_RETRIES_PER_ADAPTER + 1)
    with pytest.raises(ValueError, match="at most"):
        DiscoveryAdapterRouter(
            [
                StubAdapter(f"provider-{index}", lambda _query, _profile: [_batch()])
                for index in range(MAX_ADAPTERS + 1)
            ]
        )
    with pytest.raises(ValueError, match="unique"):
        DiscoveryAdapterRouter([adapter, StubAdapter("one", lambda _query, _profile: [_batch()])])


def test_tiktok_adapter_rejects_malformed_response_instead_of_empty_success():
    adapter = TikTokAdapter(lambda _query, _cursor, _limit: ({"status": "ok"}, None))
    with pytest.raises(ValueError, match="videos list"):
        adapter.search("query", "quick")


def test_exception_secrets_are_redacted_before_persistence():
    adapter = StubAdapter(
        "provider",
        lambda _query, _profile: _raise_runtime(
            "request failed: https://user:pass@example.com/search?api_token=private"
        ),
    )
    router = DiscoveryAdapterRouter([adapter], max_retries_per_adapter=0)

    with pytest.raises(DiscoveryError) as raised:
        router.search("query", "quick")

    message = str(raised.value)
    assert "private" not in message
    assert "user:pass" not in message
    assert "[redacted]" in message


def _raise_runtime(message: str) -> list[CollectionBatch]:
    raise RuntimeError(message)


def test_all_failed_adapters_raise_structured_discovery_error():
    adapter = StubAdapter("provider", lambda _query, _profile: _raise_connection())
    router = DiscoveryAdapterRouter([adapter], max_retries_per_adapter=0)

    with pytest.raises(DiscoveryError) as raised:
        router.search("query", "quick")

    assert len(raised.value.attempts) == 1
    assert raised.value.pages_fetched == 0
    assert raised.value.as_dict()["attempts"][0]["adapter"] == "provider"
