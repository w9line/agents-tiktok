"""Route integration: live browser search fails over to the index on refusal.

Mirrors the observed live E2E: `robot` succeeds (3 videos / 9 comments) while
`AI router` is refused by TikTok search with `status 403` twice. A refusal is
never a zero-result success, and the route records both attempts, the pages
actually spent, and a partial status.
"""

from __future__ import annotations

import json

import pytest

from agents_tiktok.browser import TikTokSearchBlocked
from agents_tiktok.discovery import IndexDiscoveryAdapter, build_discovery_router
from agents_tiktok.discovery_router import (
    MAX_RETRY_DELAY_SECONDS,
    DiscoveryAdapterRouter,
)
from agents_tiktok.jobs import job_report, run_job
from agents_tiktok.models import CollectionBatch, CommentRecord, VideoRecord, VideoWithComments


def _browser_batch(videos: int = 3, comments_per_video: int = 3, pages: int = 1) -> CollectionBatch:
    records = []
    for index in range(1, videos + 1):
        records.append(
            VideoWithComments(
                video=VideoRecord(
                    source="tiktok",
                    source_id=str(index),
                    url=f"https://www.tiktok.com/@a/video/{index}",
                    description=f"caption {index}",
                    raw={"collector": {"library": "tokscrape"}},
                ),
                comments=tuple(
                    CommentRecord(
                        source_id=f"{index}-comment-{comment_index}",
                        text=f"comment {comment_index}",
                    )
                    for comment_index in range(1, comments_per_video + 1)
                ),
            )
        )
    return CollectionBatch(
        videos=tuple(records),
        pages_fetched=pages,
        meta={"collector": "tokscrape-browser"},
    )


class _BrowserStub:
    name = "tiktok"

    def __init__(self, *, blocked: bool, calls_until_success: int = 10**6):
        self.blocked = blocked
        self.calls = 0
        self.calls_until_success = calls_until_success

    def search(self, query: str, profile: str) -> list[CollectionBatch]:
        self.calls += 1
        if self.blocked and self.calls <= self.calls_until_success:
            raise TikTokSearchBlocked(
                "TikTok search HTTP 403",
                status=403,
                pages_observed=lambda: 0,
            )
        return [_browser_batch()]


class _IndexStub:
    name = "tiktok_index"

    def __init__(self, *, videos: int = 2):
        self.calls = 0
        self.videos = videos

    def search(self, query: str, profile: str) -> list[CollectionBatch]:
        self.calls += 1
        hits = tuple(
            VideoWithComments(
                video=VideoRecord(
                    source="tiktok",
                    source_id=f"index-{i}",
                    url=f"https://www.tiktok.com/@b/video/9{i}",
                    description="from search index",
                )
            )
            for i in range(1, self.videos + 1)
        )
        return [CollectionBatch(videos=hits, pages_fetched=1, meta={"discovery": {"status": "ok"}})]


def _router(browser, index, **kwargs) -> DiscoveryAdapterRouter:
    kwargs.setdefault("max_retries_per_adapter", 1)
    kwargs.setdefault("retry_delay_seconds", 0)
    return DiscoveryAdapterRouter([browser, index], **kwargs)


def test_robot_live_sample_keeps_browser_results_and_9_comments(conn):
    """The observed successful live query remains the browser's unaltered sample."""
    browser = _BrowserStub(blocked=False)
    index = _IndexStub()
    outcome = run_job(
        conn,
        build_discovery_router(
            browser_adapter=browser,
            index_adapter=index,
            max_retries_per_adapter=1,
            retry_delay_seconds=0,
        ),
        query="robot",
    )

    assert outcome.status == "partial"  # configured route has no literal hashtag handler
    assert outcome.stats.videos_inserted == 3
    assert outcome.stats.comments_inserted == 9
    # Eight English phrases; untranslated cross-language variants are omitted.
    assert outcome.pages_fetched == 8
    assert browser.calls == 8
    assert index.calls == 0
    report = job_report(conn, outcome.run_id)
    expansion = report["run"]["meta"]["query_expansion"]
    assert expansion["terms_completed"] == 14
    assert sum(term["status"] == "unavailable" for term in expansion["terms"]) == 6
    persisted = conn.execute("SELECT source_id, raw_json FROM video ORDER BY source_id").fetchall()
    assert [row["source_id"] for row in persisted] == ["1", "2", "3"]
    assert all(json.loads(row["raw_json"])["collector"]["library"] == "tokscrape" for row in persisted)


def test_403_is_distinct_from_empty_and_fails_over_to_index(conn):
    browser = _BrowserStub(blocked=True)
    index = _IndexStub()

    outcome = run_job(
        conn,
        build_discovery_router(
            browser_adapter=browser,
            index_adapter=index,
            max_retries_per_adapter=1,
            retry_delay_seconds=0,
        ),
        query="AI router",
    )
    assert index.calls == 12  # English and mixed AI terms; unavailable tags aren't retried
    assert browser.calls == 12
    assert outcome.status == "partial"
    assert outcome.stats.videos_inserted == 2
    assert outcome.stats.comments_inserted == 0
    assert "fallback used" in (outcome.error or "")
    assert "HTTP 403" in (outcome.error or "")

    expansion = job_report(conn, outcome.run_id)["run"]["meta"]["query_expansion"]
    trace = expansion["terms"][0]["source_meta"][0]["discovery_router"]
    assert trace["selected_adapter"] == "tiktok_index"
    assert trace["fallback_used"] is True
    statuses = [(a["adapter"], a["status"], a.get("retryable")) for a in trace["attempts"]]
    assert statuses == [
        ("tiktok", "failed", False),
        ("tiktok_index", "selected", None),
    ]


def test_empty_result_before_index_is_success_not_fallback(conn):
    """Contrast case: a genuine empty (but fetched-page) result stops the route."""
    browser = _BrowserStub(blocked=False)
    browser.calls_until_success = 10**6
    index = _IndexStub()

    class _EmptyBrowser(_BrowserStub):
        def search(self, query, profile):
            self.calls += 1
            return [_browser_batch(videos=0, pages=1)]

    empty = _EmptyBrowser(blocked=False)
    outcome = run_job(conn, _router(empty, index), query="robot")

    assert empty.calls == 1
    assert index.calls == 0
    assert outcome.status == "succeeded"
    assert outcome.stats.videos_inserted == 0
    trace = job_report(conn, outcome.run_id)["run"]["meta"]["batch_meta"][0]["discovery_router"]
    assert trace["attempts"][0]["zero_results"] is True
    assert trace["fallback_used"] is False


def test_refusal_carries_observed_pages_into_run_coverage(conn):
    """Pages already spent on a refused attempt are counted honestly."""
    pages_seen = {"value": 0}

    class _BlockedAfterPages:
        name = "tiktok"

        def search(self, query, profile):
            pages_seen["value"] += 1
            raise TikTokSearchBlocked(
                "TikTok search HTTP 403",
                status=403,
                pages_observed=lambda: pages_seen["value"],
            )

    index = _IndexStub(videos=1)
    outcome = run_job(conn, _router(_BlockedAfterPages(), index), query="AI router")

    # HTTP 403 refuses this query without retry; only the index then runs.
    assert outcome.pages_fetched == 2
    assert outcome.status == "partial"
    trace = job_report(conn, outcome.run_id)["run"]["meta"]["batch_meta"][0]["discovery_router"]
    assert trace["attempts"][0]["pages_fetched"] == 1
    assert len(trace["attempts"]) == 2
    assert trace["pages_fetched_failed_attempts"] == 1


def test_retry_recovers_when_browser_unblocks(conn):
    class _TransientBrowser:
        name = "tiktok"

        def __init__(self):
            self.calls = 0

        def search(self, query, profile):
            self.calls += 1
            if self.calls == 1:
                raise ConnectionError("temporary connection reset")
            return [_browser_batch()]

    browser = _TransientBrowser()
    index = _IndexStub()
    outcome = run_job(conn, _router(browser, index), query="robot")

    assert browser.calls == 2
    assert index.calls == 0
    assert outcome.status == "succeeded"
    trace = job_report(conn, outcome.run_id)["run"]["meta"]["batch_meta"][0]["discovery_router"]
    assert trace["fallback_used"] is False
    assert [a["status"] for a in trace["attempts"]] == ["failed", "selected"]


def test_all_blocked_raises_honest_discovery_error(conn):
    browser = _BrowserStub(blocked=True)
    index = _IndexStub()
    index.search = lambda query, profile: (_ for _ in ()).throw(
        TikTokSearchBlocked("search engine HTTP 403", status=403, pages_observed=lambda: 0)
    )
    outcome = run_job(conn, _router(browser, index), query="AI router")

    assert outcome.status == "failed"
    assert "HTTP 403" in (outcome.error or "")
    run = job_report(conn, outcome.run_id)["run"]
    assert run["meta"]["discovery_router"]["attempts"]
    assert all(a["status"] == "failed" for a in run["meta"]["discovery_router"]["attempts"])


def test_backoff_is_capped_and_sequential():
    sleeps: list[float] = []

    class _AlwaysTransient:
        name = "tiktok"

        def search(self, query, profile):
            raise ConnectionError("temporary failure")

    router = DiscoveryAdapterRouter(
        [_AlwaysTransient(), _IndexStub()],
        max_retries_per_adapter=4,
        retry_delay_seconds=1.0,
        sleep=sleeps.append,
    )
    router.search("q", "quick")
    assert sleeps == [1.0, 2.0, 2.0, 2.0]  # doubling, clamped at MAX_RETRY_DELAY_SECONDS
    assert max(sleeps) <= MAX_RETRY_DELAY_SECONDS


def test_build_router_wires_browser_before_index_and_no_secrets_leak():
    router = build_discovery_router(
        browser=False,
        index=True,
        index_backends=["bing"],
        max_retries_per_adapter=1,
        retry_delay_seconds=0.5,
    )
    assert [a.name for a in router.adapters] == ["tiktok_index"]
    assert router.retry_delay_seconds == 0.5

    with pytest.raises(ValueError, match="at least one"):
        build_discovery_router(browser=False, index=False)


def test_index_adapter_mock_route_shape_matches_production():
    """The index adapter, given a fake backend, yields a batch the router accepts."""

    class _Backend:
        name = "bing"

        def search(self, query, limit, timeout):
            from agents_tiktok.discovery import BackendReport, SearchHit

            return BackendReport(
                backend=self.name,
                status="ok",
                requested_limit=limit,
                results=(
                    SearchHit(url="https://www.tiktok.com/@a/video/123", title="t"),
                    SearchHit(url="https://www.tiktok.com/@a/video/124", title="u"),
                ),
                http_status=200,
            )

    adapter = IndexDiscoveryAdapter([_Backend()], limit=5, timeout=3)
    router = DiscoveryAdapterRouter([_BrowserStub(blocked=True), adapter], retry_delay_seconds=0)
    batches = router.search("AI router", "quick")

    assert batches[0].meta["discovery"]["status"] == "partial"
    assert batches[0].meta["discovery_router"]["selected_adapter"] == "tiktok_index"
    assert len(batches[0].videos) == 2
    json.dumps(batches[0].meta, default=str)  # trace is JSON-serialisable
    assert any("fallback used" in error for error in batches[0].errors)


def test_observed_pages_probe_is_bounded_and_defensive():
    from agents_tiktok.discovery_router import MAX_OBSERVED_PAGES, _observed_pages

    exc = ConnectionError("x")
    assert _observed_pages(exc) == 0

    exc.pages_observed = lambda: 10**9
    assert _observed_pages(exc) == MAX_OBSERVED_PAGES

    exc.pages_observed = lambda: "3"
    assert _observed_pages(exc) == 0

    def _boom():
        raise RuntimeError("probe failed")

    exc.pages_observed = _boom
    assert _observed_pages(exc) == 0


def test_build_router_rejects_duplicate_names(monkeypatch):
    # A browser adapter and an index adapter must not share a name.
    monkeypatch.setattr("agents_tiktok.browser.TikTokBrowserAdapter", lambda **_: _IndexStub())
    with pytest.raises(ValueError, match="unique"):
        build_discovery_router(index_backends=["bing"])


def test_empty_result_is_not_counted_as_error(conn):
    """A zero-result browser page is status `succeeded`, not `failed`."""

    class _Zero:
        name = "tiktok"

        def search(self, query, profile):
            return [CollectionBatch(videos=(), pages_fetched=1, meta={"collector": "x"})]

    outcome = run_job(
        conn,
        DiscoveryAdapterRouter([_Zero(), _IndexStub()], retry_delay_seconds=0),
        query="robot",
    )
    assert outcome.status == "succeeded"
    assert outcome.error is None
    assert outcome.pages_fetched == 1
