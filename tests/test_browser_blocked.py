from __future__ import annotations

import json
import sys
from types import ModuleType, SimpleNamespace

import pytest

from agents_tiktok.browser import TikTokBrowserAdapter, TikTokSearchBlocked
from agents_tiktok.discovery import BackendReport, IndexDiscoveryAdapter, SearchHit, build_discovery_router
from agents_tiktok.jobs import job_report, run_job


class _FakeBrokenBrowser:
    """TikTok answers the search API with an error page instead of a list."""

    def __init__(self, *, pages_before_failure=0, payload=None):
        self.common_params = {"device_id": "secret-device"}
        self.closed = False
        self.pages_before_failure = pages_before_failure
        self.payload = payload if payload is not None else {"statusCode": 403, "msg": "forbidden"}
        self.search_calls = 0

    async def start(self):
        return None

    async def close(self):
        self.closed = True

    async def is_showing_captcha(self):
        return False

    async def request_json(self, url, params, from_page="video", retries=2):
        self.search_calls += 1
        # Real successful page unless this is the scripted refusal request.
        if self.pages_before_failure and self.search_calls <= self.pages_before_failure:
            return {"status_code": 0, "data": [{"item": {"id": "x"}}], "cursor": 1, "has_more": True}
        if isinstance(self.payload, Exception):
            raise self.payload
        return dict(self.payload)


def _install_search(monkeypatch, *, successes_before=None):
    """Fake iter_search_videos that yields `successes_before` videos, then hits the error page."""

    tokscrape = ModuleType("tokscrape")
    tokscrape.__path__ = []
    comments_module = SimpleNamespace()
    search_module = SimpleNamespace()

    class _Video:
        def __init__(self, index):
            self.id = str(index)
            self.url = f"https://www.tiktok.com/@a/video/{index}"
            self.description = f"caption {index}"
            self.author_username = "a"
            self.created_at = None
            self.raw = {"id": str(index)}

    async def iter_search_videos(browser, keyword, limit=None):
        for index in range(1, (successes_before or 0) + 1):
            await browser.request_json("https://www.tiktok.com/api/search/general/full/", {"cursor": index})
            yield _Video(index)
        await browser.request_json("https://www.tiktok.com/api/search/general/full/", {"cursor": 99})

    async def iter_comments(browser, video_id, with_replies=False):
        return
        yield  # pragma: no cover - empty async generator

    search_module.VIDEOS_PER_REQUEST = 12
    search_module.iter_search_videos = iter_search_videos
    comments_module.iter_comments = iter_comments
    monkeypatch.setitem(sys.modules, "tokscrape", tokscrape)
    monkeypatch.setitem(sys.modules, "tokscrape.search", search_module)
    monkeypatch.setitem(sys.modules, "tokscrape.comments", comments_module)


def _adapter(monkeypatch, browser, **kwargs):
    kwargs.setdefault("proxy", "http://user:pass@127.0.0.1:10808")
    adapter = TikTokBrowserAdapter(**kwargs)
    monkeypatch.setattr(adapter, "_create_browser", lambda: browser)
    return adapter


def test_live_observed_403_is_raised_as_blocked_not_empty_results(monkeypatch):
    """Live E2E: `AI router` returned status 403 twice; `robot` yielded data."""
    _install_search(monkeypatch)
    browser = _FakeBrokenBrowser()
    adapter = _adapter(monkeypatch, browser)

    with pytest.raises(TikTokSearchBlocked) as raised:
        adapter.search("AI router", "quick")

    exc = raised.value
    assert exc.status == 403
    assert "HTTP 403" in str(exc)
    assert exc.pages_observed() == 0  # no page was ever usable
    assert browser.closed, "browser must be closed even when the search is refused"


def test_tokscrape_http_403_exception_is_normalized_to_blocked(monkeypatch):
    _install_search(monkeypatch)
    browser = _FakeBrokenBrowser(payload=RuntimeError("TikTok request status 403"))
    adapter = _adapter(monkeypatch, browser)

    with pytest.raises(TikTokSearchBlocked) as raised:
        adapter.search("AI router", "quick")

    assert raised.value.status == 403
    assert str(raised.value) == "TikTok search HTTP 403"
    assert browser.closed


def test_actual_browser_403_routes_to_real_index_adapter_and_marks_partial(conn, monkeypatch):
    """Full path: live adapter refusal → production index adapter → persisted partial run."""
    _install_search(monkeypatch)
    browser = _FakeBrokenBrowser(payload=RuntimeError("TikTok request status 403"))
    browser_adapter = _adapter(monkeypatch, browser)

    class _ObservedIndexBackend:
        name = "bing"
        calls = 0

        def search(self, query, limit, timeout):
            self.calls += 1
            return BackendReport(
                backend=self.name,
                status="ok",
                requested_limit=limit,
                results=(SearchHit(url="https://www.tiktok.com/@index/video/101", title="Index result"),),
                http_status=200,
            )

    index_backend = _ObservedIndexBackend()
    index_adapter = IndexDiscoveryAdapter([index_backend], limit=5, timeout=3)
    router = build_discovery_router(
        browser_adapter=browser_adapter,
        index_adapter=index_adapter,
        max_retries_per_adapter=1,
        retry_delay_seconds=0,
    )

    outcome = run_job(conn, router, query="AI router", profile="quick")

    assert outcome.status == "partial"
    assert outcome.stats.videos_inserted == 1
    assert outcome.pages_fetched == 14  # seed/fallback + expanded phrases + literal hashtag searches
    assert index_backend.calls == 14
    assert "HTTP 403" in (outcome.error or "")
    report = job_report(conn, outcome.run_id)
    assert report is not None
    expansion = report["run"]["meta"]["query_expansion"]
    trace = expansion["terms"][0]["source_meta"][0]["discovery_router"]
    assert trace["selected_adapter"] == "tiktok_index"
    assert expansion["terms_completed"] == 14
    assert [(item["adapter"], item["status"]) for item in trace["attempts"]] == [
        ("tiktok", "failed"),
        ("tiktok_index", "selected"),
    ]
    stored = conn.execute("SELECT raw_json FROM video WHERE source_id = ?", ("101",)).fetchone()
    assert stored is not None
    stored_raw = json.loads(stored["raw_json"])
    assert stored_raw["index_discovery"]["title"] == "Index result"
    assert stored_raw["index_discovery"]["backends"] == ["bing"]
    assert browser.closed


def test_403_after_some_videos_still_raises_and_reports_observed_pages(monkeypatch):
    """Pages observed before the refusal are counted; the refusal is not a partial batch."""
    _install_search(monkeypatch, successes_before=2)
    # 1 page returns data, the second request is the 403 refusal.
    browser = _FakeBrokenBrowser(pages_before_failure=1)
    # quick caps search at one page, so use wide to reach the later refusal.
    adapter = _adapter(monkeypatch, browser, max_comments_per_video=0)

    with pytest.raises(TikTokSearchBlocked) as raised:
        adapter.search("AI router", "wide")

    assert raised.value.status == 403
    assert raised.value.pages_observed() == 1  # only the page that returned data
    assert browser.search_calls == 2
    assert browser.closed


def test_status_less_error_page_without_data_list_is_blocked(monkeypatch):
    """A status-less payload missing `data` is still a refusal, never zero results."""
    _install_search(monkeypatch)
    browser = _FakeBrokenBrowser(payload={})
    adapter = _adapter(monkeypatch, browser)

    with pytest.raises(TikTokSearchBlocked) as raised:
        adapter.search("AI router", "quick")

    assert raised.value.status is None
    assert "missing the data list" in str(raised.value)


def test_blocked_exception_does_not_leak_proxy_credentials(monkeypatch):
    _install_search(monkeypatch)
    browser = _FakeBrokenBrowser(payload={"statusCode": 403, "msg": "forbidden"})
    adapter = _adapter(monkeypatch, browser)

    with pytest.raises(TikTokSearchBlocked) as raised:
        adapter.search("AI router", "quick")

    text = f"{raised.value}"
    assert "user:pass" not in text
    assert "secret-device" not in text
