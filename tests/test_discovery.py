from __future__ import annotations

import base64
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from agents_tiktok.discovery import (
    BACKEND_FACTORIES,
    DEFAULT_BACKENDS,
    BackendReport,
    BingBackend,
    BraveBackend,
    DuckDuckGoBackend,
    FetchResponse,
    IndexDiscoveryAdapter,
    SearchHit,
    canonical_video_url,
)

BING_RESULT = b"""
<ol id="b_results"><li class="b_algo"><h2>
<a href="https://www.tiktok.com/@creator/video/1234567890123456789?lang=en">A TikTok clip</a>
</h2></li></ol>
"""

BRAVE_RESULT_HTML = (
    '<script>title:"AI router review",'
    'url:"https://www.tiktok.com/@creator/video/1234567890123456789",'
    'full_title:void 0,description:"A router for agents",'
    'original:"https://www.tiktok.com/@creator/video/1234567890123456789?lang=en"</script>'
).encode()


def test_brave_backend_parses_only_canonical_public_tiktok_video_results():
    seen = {}

    def fetch(request, timeout):
        seen["url"] = request.full_url
        seen["timeout"] = timeout
        return FetchResponse(200, BRAVE_RESULT_HTML)

    result = BraveBackend(fetcher=fetch).search("AI router", limit=3, timeout=4)

    params = parse_qs(urlsplit(seen["url"]).query)
    assert "site:tiktok.com" in params["q"][0]
    assert "AI router" in params["q"][0]
    assert params["source"] == ["web"]
    assert seen["timeout"] == 4
    assert result.status == "ok"
    assert result.result_count == 1
    assert result.results[0].url == "https://www.tiktok.com/@creator/video/1234567890123456789"
    assert result.results[0].title == "AI router review"
    assert result.results[0].snippet == "A router for agents"


def test_brave_backend_reports_429_as_rate_limited_without_results():
    result = BraveBackend(fetcher=lambda request, timeout: FetchResponse(429, b"rate limited")).search(
        "AI router", limit=5, timeout=4
    )

    assert result.status == "unavailable"
    assert result.http_status == 429
    assert result.reason == "rate_limited"
    assert result.results == ()


def test_brave_is_registered_and_included_in_default_index_discovery():
    assert "brave" in BACKEND_FACTORIES
    assert DEFAULT_BACKENDS == ("bing", "duckduckgo", "brave")


def test_bing_backend_extracts_canonical_tiktok_video_and_scopes_query():
    seen = {}

    def fetch(request, timeout):
        seen["url"] = request.full_url
        seen["timeout"] = timeout
        return FetchResponse(200, BING_RESULT)

    result = BingBackend(fetcher=fetch).search("coffee", limit=3, timeout=4)

    params = parse_qs(urlsplit(seen["url"]).query)
    assert "site:tiktok.com" in params["q"][0]
    assert params["count"] == ["3"]
    assert seen["timeout"] == 4
    assert result.status == "ok"
    assert result.result_count == 1
    assert result.results[0].url == "https://www.tiktok.com/@creator/video/1234567890123456789"
    assert result.results[0].title == "A TikTok clip"


def test_duckduckgo_challenge_is_unavailable_not_empty():
    body = b"<html><title>Anomaly detected</title>anomaly.js captcha unusual traffic</html>"
    result = DuckDuckGoBackend(fetcher=lambda request, timeout: FetchResponse(202, body)).search(
        "coffee", limit=10, timeout=5
    )

    assert result.status == "unavailable"
    assert result.reason == "search_engine_challenge"
    assert result.http_status == 202
    assert result.result_count == 0


def test_transport_timeout_is_reported_as_unavailable():
    def timeout(request, seconds):
        raise TimeoutError("search timed out")

    result = BingBackend(fetcher=timeout).search("coffee", limit=10, timeout=2)

    assert result.status == "unavailable"
    assert result.reason == "timeout"
    assert "TimeoutError" in result.error


def test_http_success_without_known_search_layout_is_not_reported_empty():
    result = BingBackend(fetcher=lambda request, timeout: FetchResponse(200, b"<html>shell</html>")).search(
        "coffee", limit=10, timeout=2
    )

    assert result.status == "unavailable"
    assert result.reason == "unrecognized_result_layout"


def test_known_empty_serp_is_reported_separately_from_unavailable():
    body = b'<ol id="b_results"></ol>'

    def fetcher(request, timeout):
        return FetchResponse(200, body)

    result = BingBackend(fetcher=fetcher).search("coffee", limit=10, timeout=2)

    assert result.status == "empty"
    assert result.reason == "no_matching_video_urls"
    assert result.http_status == 200


class StaticBackend:
    def __init__(self, name, results=(), status="ok"):
        self.name = name
        self.results = tuple(results)
        self.status = status

    def search(self, query, limit, timeout):
        return BackendReport(
            backend=self.name,
            status=self.status,
            requested_limit=limit,
            results=self.results[:limit],
            reason="test unavailable" if self.status == "unavailable" else None,
        )


def test_index_adapter_deduplicates_urls_and_retains_all_backend_provenance():
    first = StaticBackend("first", [SearchHit("https://www.tiktok.com/@a/video/100?is_copy_url=1", "Title")])
    second = StaticBackend("second", [SearchHit("https://m.tiktok.com/@a/video/100?lang=en", "Other title")])
    adapter = IndexDiscoveryAdapter([first, second], limit=5)

    report = adapter.discover("coffee")

    assert report.status == "partial"
    assert report.result_count == 1
    assert report.results[0].url == "https://www.tiktok.com/@a/video/100"
    assert report.results[0].backends == ("first", "second")
    assert report.results[0].title == "Title"
    assert report.pages_requested == 2
    assert report.pages_succeeded == 2


def test_duplicate_hits_from_one_backend_are_counted_once_in_provenance():
    backend = StaticBackend(
        "one",
        [SearchHit("https://www.tiktok.com/@a/video/100"), SearchHit("https://m.tiktok.com/@a/video/100")],
    )

    report = IndexDiscoveryAdapter([backend], limit=5).discover("coffee")

    assert report.result_count == 1
    assert report.results[0].backends == ("one",)


def test_result_limit_does_not_hide_duplicate_provenance_from_later_backend():
    first = StaticBackend(
        "first",
        [SearchHit("https://www.tiktok.com/@a/video/100"), SearchHit("https://www.tiktok.com/@a/video/101")],
    )
    second = StaticBackend(
        "second",
        [SearchHit("https://www.tiktok.com/@a/video/100"), SearchHit("https://www.tiktok.com/@a/video/102")],
    )
    report = IndexDiscoveryAdapter([first, second], limit=1).discover("coffee")

    assert report.result_count == 1
    assert report.results[0].url.endswith("/100")
    assert report.results[0].backends == ("first", "second")


def test_index_adapter_reports_partial_backend_failure_without_hiding_success():
    good = StaticBackend("good", [SearchHit("https://www.tiktok.com/@a/video/101")])
    failed = StaticBackend("blocked", status="unavailable")
    report = IndexDiscoveryAdapter([good, failed]).discover("coffee")

    assert report.status == "partial"
    assert report.result_count == 1
    assert report.errors == ("blocked: test unavailable",)
    assert report.pages_succeeded == 1


def test_index_adapter_all_backend_failures_are_unavailable():
    report = IndexDiscoveryAdapter([StaticBackend("blocked", status="unavailable")]).discover("coffee")

    assert report.status == "unavailable"
    assert report.result_count == 0
    assert report.pages_succeeded == 0
    assert report.errors == ("blocked: test unavailable",)


def test_adapter_rejects_unbounded_or_ambiguous_backend_configuration():
    with pytest.raises(ValueError, match="at most 5"):
        IndexDiscoveryAdapter([StaticBackend(str(index)) for index in range(6)])
    with pytest.raises(ValueError, match="unique"):
        IndexDiscoveryAdapter([StaticBackend("same"), StaticBackend("same")])
    with pytest.raises(ValueError, match="between 1 and 20"):
        IndexDiscoveryAdapter(limit=21)


def test_search_profile_returns_one_batch_and_caps_result_limit():
    backend = StaticBackend("one", [SearchHit("https://www.tiktok.com/@a/video/1234567890123456789")])
    (batch,) = IndexDiscoveryAdapter([backend], limit=20).search("coffee", "quick")

    assert len(batch.videos) == 1
    assert batch.videos[0].video.source_id == "1234567890123456789"
    assert batch.videos[0].video.raw["index_discovery"]["backends"] == ["one"]
    assert batch.meta["discovery"]["status"] == "partial"
    assert batch.meta["profile"] == "quick"
    assert batch.pages_fetched == 1
    assert batch.errors == (
        "search-index results are partial: they may be stale or incomplete; video pages were not verified",
    )


def test_source_adapter_profile_honors_configured_limit():
    backend = StaticBackend(
        "one",
        [SearchHit(f"https://www.tiktok.com/@a/video/{video_id}") for video_id in range(1, 21)],
    )

    (batch,) = IndexDiscoveryAdapter([backend], limit=2).search("coffee", "wide")

    assert len(batch.videos) == 2


def test_canonical_video_url_rejects_non_video_and_short_links():
    assert canonical_video_url("https://vm.tiktok.com/ZM123/") is None
    assert canonical_video_url("https://www.tiktok.com/@a/photo/123") is None
    assert canonical_video_url("https://evil.example/@a/video/123") is None


def test_canonical_video_url_unwraps_bing_and_duckduckgo_result_links():
    target = "https://www.tiktok.com/@creator/video/12345?tracking=1"
    encoded = base64.urlsafe_b64encode(target.encode()).decode().rstrip("=")
    bing_redirect = "https://www.bing.com/ck/a?" + urlencode({"u": f"a1{encoded}"})
    ddg_redirect = "https://duckduckgo.com/l/?" + urlencode({"uddg": target})

    expected = "https://www.tiktok.com/@creator/video/12345"
    assert canonical_video_url(bing_redirect) == expected
    assert canonical_video_url(ddg_redirect) == expected


def test_discovery_limits_reject_non_integer_result_count():
    with pytest.raises(ValueError, match="integer"):
        IndexDiscoveryAdapter(limit=1.5)


def test_discovery_rejects_non_numeric_timeout():
    with pytest.raises(ValueError, match="timeout"):
        IndexDiscoveryAdapter(timeout="12")


def test_single_backend_name_can_be_configured_as_string():
    adapter = IndexDiscoveryAdapter("bing")

    assert [backend.name for backend in adapter.backends] == ["bing"]


def test_discovery_rejects_empty_or_overlong_queries():
    adapter = IndexDiscoveryAdapter([StaticBackend("one")])
    with pytest.raises(ValueError, match="must not be empty"):
        adapter.discover("  ")
    with pytest.raises(ValueError, match="at most 500"):
        adapter.discover("x" * 501)


def test_registered_backend_can_be_selected_by_name(monkeypatch):
    monkeypatch.setitem(BACKEND_FACTORIES, "test-index", lambda fetcher: StaticBackend("test-index"))

    report = IndexDiscoveryAdapter(["test-index"]).discover("coffee")

    assert report.backends[0].backend == "test-index"
    assert report.status == "empty"
