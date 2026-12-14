from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from agents_tiktok.hashtag import TikTokHashtagAdapter, normalize_hashtag


class FakeBrowser:
    def __init__(self, pages: list[dict[str, Any]], *, detail: dict[str, Any] | None = None):
        self.pages = pages
        self.detail = detail or {
            "statusCode": 0,
            "challengeInfo": {
                "challenge": {"id": "42", "title": "FreeLLM"},
                "stats": {"videoCount": 100, "viewCount": 5000},
            },
        }
        self.requests: list[tuple[str, dict[str, Any], int]] = []
        self.started = False
        self.closed = False
        self.page_calls = 0

    async def start(self):
        self.started = True

    async def close(self):
        self.closed = True

    async def is_showing_captcha(self):
        return False

    async def request_json(self, url, params, from_page="video", retries=2):
        self.requests.append((url, dict(params), retries))
        if url.endswith("/api/challenge/detail/"):
            return self.detail
        if url.endswith("/api/challenge/item_list/"):
            self.page_calls += 1
            index = int(params.get("cursor") or 0)
            if index >= len(self.pages):
                return {"itemList": [], "hasMore": False, "cursor": index}
            return self.pages[index]
        raise AssertionError(f"unexpected URL path: {url}")


def make_video(video_id: str, hashtags: list[str]):
    return SimpleNamespace(
        id=video_id,
        url=f"https://www.tiktok.com/@author/video/{video_id}",
        author_username="author",
        description=f"Video {video_id}",
        created_at=None,
        hashtags=hashtags,
        raw={"id": video_id, "textExtra": hashtags},
    )


def iterator_for(videos_by_cursor: dict[int, list[Any]]):
    async def iterator(browser, hashtag, limit=None):
        await browser.request_json(
            "https://www.tiktok.com/api/challenge/detail/", {"challengeName": hashtag}, from_page="hashtag"
        )
        cursor = 0
        seen = 0
        while True:
            payload = await browser.request_json(
                "https://www.tiktok.com/api/challenge/item_list/",
                {"challengeID": "42", "count": 30, "cursor": cursor},
                from_page="hashtag",
            )
            for video in videos_by_cursor.get(cursor, []):
                yield video
                seen += 1
                if limit is not None and seen >= limit:
                    return
            if not payload.get("hasMore"):
                return
            cursor = int(payload.get("cursor") or 0)

    return iterator


def adapter_for(browser: FakeBrowser, iterator, **kwargs):
    return TikTokHashtagAdapter(
        browser_factory=lambda: browser,
        hashtag_iterator=iterator,
        max_videos=kwargs.pop("max_videos", 10),
        max_pages=kwargs.pop("max_pages", 2),
        **kwargs,
    )


def test_normalize_hashtag_unicode_and_optional_hash():
    assert normalize_hashtag("  #бесплатныеапи ") == "бесплатныеапи"
    assert normalize_hashtag("FreeLLM_2") == "FreeLLM_2"
    for value in ("", "##tag", "two words", "tag?", "a" * 101):
        with pytest.raises(ValueError):
            normalize_hashtag(value)


def test_native_hashtag_retains_exact_and_recommended_results(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":test")
    browser = FakeBrowser([{"itemList": [{"id": "a"}, {"id": "b"}], "hasMore": False, "cursor": 0}])
    iterator = iterator_for({0: [make_video("a", ["freellm", "ai"]), make_video("b", ["openrouter"])]})

    batch = adapter_for(browser, iterator).search("#FreeLLM")[0]

    assert len(batch.videos) == 2, "non-exact challenge-feed results must not be discarded"
    matches = [item.video.raw["hashtag_match"] for item in batch.videos]
    assert [match["match_type"] for match in matches] == ["exact_match", "recommended"]
    assert [match["exact_match"] for match in matches] == [True, False]
    assert batch.meta["exact_match_count"] == 1
    assert batch.meta["recommended_count"] == 1
    assert batch.meta["status"] == "ok"
    assert batch.pages_fetched == 1
    assert browser.started and browser.closed
    assert batch.meta["challenge"] == {"id": "42", "name": "FreeLLM", "video_count": 100, "view_count": 5000}
    assert [call["endpoint"] for call in batch.meta["api_calls"]] == [
        "challenge_detail",
        "challenge_item_list",
    ]
    assert batch.meta["api_calls"][1]["request_cursor"] == 0


def test_page_cursor_and_budget_are_reported(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":test")
    browser = FakeBrowser(
        [
            {"itemList": [{"id": "a"}], "hasMore": True, "cursor": 30},
            {"itemList": [{"id": "b"}], "hasMore": False, "cursor": 60},
        ]
    )
    iterator = iterator_for({0: [make_video("a", ["freellm"])], 30: [make_video("b", ["freeLLM"])]})

    batch = adapter_for(browser, iterator, max_videos=20, max_pages=1).search("freellm")[0]

    assert len(batch.videos) == 1
    assert batch.pages_fetched == 1
    assert batch.meta["search_pages_attempted"] == 2
    assert batch.meta["pagination_budget_reached"] is True
    assert batch.meta["api_calls"][-1]["request_cursor"] == 30
    assert batch.meta["api_calls"][-1]["status"] == "budget_exhausted"
    assert batch.meta["status"] == "partial"
    assert any("page budget" in error for error in batch.errors)


def test_valid_structured_zero_is_empty_not_unavailable(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":test")
    browser = FakeBrowser([{"itemList": [], "hasMore": False, "cursor": 0}])
    iterator = iterator_for({})

    batch = adapter_for(browser, iterator).search("freellm")[0]

    assert not batch.videos
    assert batch.pages_fetched == 1
    assert batch.errors == ()
    assert batch.meta["status"] == "empty"


def test_malformed_item_list_is_not_a_zero_result(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":test")
    browser = FakeBrowser([{"hasMore": False, "cursor": 0}])
    iterator = iterator_for({})

    batch = adapter_for(browser, iterator).search("freellm")[0]

    assert batch.pages_fetched == 0
    assert batch.meta["status"] == "unavailable"
    assert batch.errors
    assert "valid itemList" in batch.errors[0]
    assert batch.meta["api_calls"][-1]["status"] == "error"


def test_http_403_is_unavailable_not_empty(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":test")

    class ForbiddenBrowser(FakeBrowser):
        async def request_json(self, url, params, from_page="video", retries=2):
            if url.endswith("/api/challenge/detail/"):
                raise RuntimeError("TikTok HTTP 403 challenge page")
            return await super().request_json(url, params, from_page, retries)

    browser = ForbiddenBrowser([])
    batch = adapter_for(browser, iterator_for({})).search("freellm")[0]

    assert not batch.videos
    assert batch.pages_fetched == 0
    assert batch.meta["status"] == "unavailable"
    assert "HTTP 403" in batch.errors[0]
    assert batch.meta["api_calls"][-1]["status"] == "error"
    assert browser.closed


def test_api_challenge_status_is_unavailable_not_empty(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":test")
    browser = FakeBrowser(
        [{"itemList": [], "hasMore": False, "cursor": 0}],
        detail={"statusCode": 10221, "challengeInfo": {}},
    )

    batch = adapter_for(browser, iterator_for({})).search("freellm")[0]

    assert not batch.videos
    assert batch.pages_fetched == 0
    assert batch.meta["status"] == "unavailable"
    assert "status=10221" in batch.errors[0]
    assert batch.meta["api_calls"][-1]["status"] == "error"


def test_wrong_challenge_detail_is_unavailable_not_empty(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":test")
    browser = FakeBrowser(
        [{"itemList": [], "hasMore": False, "cursor": 0}],
        detail={
            "statusCode": 0,
            "challengeInfo": {"challenge": {"id": "42", "title": "another-tag"}},
        },
    )

    batch = adapter_for(browser, iterator_for({})).search("freellm")[0]

    assert not batch.videos
    assert batch.pages_fetched == 0
    assert batch.meta["status"] == "unavailable"
    assert "does not match" in batch.errors[0]
    assert batch.meta["api_calls"][-1]["status"] == "error"


def test_missing_display_returns_explicit_headful_unavailable(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    called = False

    def factory():
        nonlocal called
        called = True
        raise AssertionError("must not try to start a browser without a display")

    adapter = TikTokHashtagAdapter(browser_factory=factory, hashtag_iterator=iterator_for({}))
    batch = adapter.search("freellm")[0]

    assert not called
    assert batch.meta["status"] == "unavailable"
    assert batch.pages_fetched == 0
    assert "headful_required" in batch.errors[0]
    assert "Xvfb" in batch.errors[0]


def test_browser_factory_is_always_headful(monkeypatch):
    import sys
    import types

    monkeypatch.setenv("DISPLAY", ":test")
    root = types.ModuleType("tokscrape")
    root.__path__ = []
    browser_module = types.ModuleType("tokscrape.browser")
    captured = {}

    class BrowserStub:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    browser_module.__dict__["TikTokBrowser"] = BrowserStub
    monkeypatch.setitem(sys.modules, "tokscrape", root)
    monkeypatch.setitem(sys.modules, "tokscrape.browser", browser_module)

    browser = TikTokHashtagAdapter()._create_browser()

    assert isinstance(browser, BrowserStub)
    assert captured["headless"] is False
    assert captured["user_data_dir"] is None


def test_overall_timeout_covers_headful_browser_start(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":test")

    class SlowStart(FakeBrowser):
        async def start(self):
            await asyncio.sleep(2)

    browser = SlowStart([])
    batch = adapter_for(browser, iterator_for({}), timeout=1).search("freellm")[0]

    assert batch.meta["status"] == "unavailable"
    assert batch.pages_fetched == 0
    assert "TimeoutError" in batch.errors[0]
    assert browser.closed
    assert batch.meta["elapsed_seconds"] < 2


def test_adapter_declares_live_native_hashtag_provenance():
    from agents_tiktok.provenance import classify_adapter

    assert classify_adapter(TikTokHashtagAdapter()) == ("live", "native_hashtag")


def test_constructor_enforces_hard_collection_caps():
    for kwargs in ({"max_videos": 101}, {"max_pages": 6}, {"timeout": 61}, {"max_pages": True}):
        with pytest.raises(ValueError):
            TikTokHashtagAdapter(**kwargs)


def test_cli_requires_explicit_live_opt_in():
    from agents_tiktok.__main__ import build_parser

    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["collect-hashtag", "freellm"])
    args = parser.parse_args(["collect-hashtag", "freellm", "--live"])
    assert args.func.__name__ == "cmd_collect_hashtag"
    assert args.videos == 10
    assert args.pages == 2


def test_browser_request_retries_are_capped(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":test")
    browser = FakeBrowser([{"itemList": [], "hasMore": False, "cursor": 0}])

    async def iterator(client, tag, limit=None):
        await client.request_json("https://www.tiktok.com/api/challenge/detail/", {"challengeName": tag})
        await client.request_json(
            "https://www.tiktok.com/api/challenge/item_list/", {"cursor": 0, "count": 30}
        )
        if False:
            yield None

    batch = adapter_for(browser, iterator).search("freellm")[0]

    assert [retries for _, _, retries in browser.requests] == [1, 1]
    assert batch.meta["limits"]["request_retries"] == 1
