from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from types import ModuleType, SimpleNamespace

import pytest

from agents_tiktok.browser import TikTokBrowserAdapter
from agents_tiktok.db import connect, init_db
from agents_tiktok.jobs import run_job
from agents_tiktok.repository import Repository


class FakeVideo:
    def __init__(self, source_id: int):
        self.id = str(source_id)
        self.url = f"https://www.tiktok.com/@author/video/{self.id}"
        self.description = f"caption {self.id}"
        self.author_username = "author"
        self.created_at = datetime(2026, 12, 1, tzinfo=UTC)
        self.raw = {"id": self.id, "desc": self.description, "author": {"uniqueId": "author"}}


class FakeComment:
    def __init__(self, video_id: str, index: int):
        self.id = f"{video_id}-comment-{index}"
        self.text = f"comment {index} on {video_id}"
        self.author_username = "commenter"
        self.parent_id = "parent-id" if index == 1 else None
        self.like_count = index
        self.created_at = datetime(2026, 12, 2, tzinfo=UTC)

    def model_dump(self, mode="python"):
        return {
            "id": self.id,
            "text": self.text,
            "author_username": self.author_username,
            "parent_id": self.parent_id,
            "like_count": self.like_count,
        }


class FakeBrowser:
    def __init__(self, *, fail_search=False, fail_comments_for=()):
        self.fail_search = fail_search
        self.fail_comments_for = set(fail_comments_for)
        self.common_params = {"device_id": "never-persist-this-value"}
        self.closed = False
        self.requests = []

    async def start(self):
        return None

    async def close(self):
        self.closed = True

    async def is_showing_captcha(self):
        return False

    async def request_json(self, url, params, from_page="video", retries=2):
        self.requests.append((url, dict(params), from_page))
        if "/api/search/" in url:
            if self.fail_search:
                raise RuntimeError("Empty response from /api/search/general/full/")
            return {
                "status_code": 0,
                "data": [{"item": {"id": "search-result"}}],
                "cursor": 12,
                "has_more": True,
            }
        video_id = str(params["aweme_id"])
        if video_id in self.fail_comments_for:
            raise ConnectionError("comment connection closed")
        return {
            "status_code": 0,
            "comments": [{"cid": f"{video_id}-comment", "text": "comment text"}],
            "cursor": 1,
            "has_more": False,
        }


def _install_iterators(monkeypatch, *, pages=1):
    tokscrape = ModuleType("tokscrape")
    tokscrape.__path__ = []
    comments_module = SimpleNamespace()
    search_module = SimpleNamespace()

    async def iter_search_videos(browser, keyword, limit=None):
        for page in range(pages):
            await browser.request_json(
                "https://www.tiktok.com/api/search/general/full/",
                {"keyword": keyword, "offset": page * 12, "cursor": page * 12, "count": 12},
                from_page="search",
            )
            for i in range(12):
                yield FakeVideo(page * 12 + i + 1)
                if limit is not None and page * 12 + i + 1 >= limit:
                    return

    async def iter_comments(browser, video_id, with_replies=False):
        await browser.request_json(
            "https://www.tiktok.com/api/comment/list/",
            {"aweme_id": video_id, "count": 50, "cursor": 0},
        )
        for i in range(1, 4):
            yield FakeComment(video_id, i)

    search_module.VIDEOS_PER_REQUEST = 12
    search_module.iter_search_videos = iter_search_videos
    comments_module.iter_comments = iter_comments
    monkeypatch.setitem(sys.modules, "tokscrape", tokscrape)
    monkeypatch.setitem(sys.modules, "tokscrape.search", search_module)
    monkeypatch.setitem(sys.modules, "tokscrape.comments", comments_module)


def _adapter_with_browser(monkeypatch, browser, **kwargs):
    adapter = TikTokBrowserAdapter(**kwargs)
    monkeypatch.setattr(adapter, "_create_browser", lambda: browser)
    return adapter


def test_search_maps_video_and_comments_with_bounded_limits(monkeypatch):
    _install_iterators(monkeypatch)
    browser = FakeBrowser()
    adapter = _adapter_with_browser(
        monkeypatch,
        browser,
        proxy="http://user:pass@127.0.0.1:10808",
        max_videos=3,
        max_comments_per_video=2,
    )

    (batch,) = adapter.search("AI router", "quick")

    assert len(batch.videos) == 3
    assert batch.pages_fetched == 1
    assert batch.errors == ()
    first = batch.videos[0]
    assert first.video.source_id == "1"
    assert first.video.url == "https://www.tiktok.com/@author/video/1"
    assert first.video.description == "caption 1"
    assert len(first.comments) == 2
    assert first.comments[0].text == "comment 1 on 1"
    assert first.comments[0].parent_source_id == "parent-id"
    assert first.comments[0].published_at == "2026-12-02T00:00:00+00:00"
    assert batch.meta["limits"]["max_videos"] == 3
    assert batch.meta["limits"]["max_comments_per_video"] == 2
    assert batch.meta["proxy"] == "http://127.0.0.1:10808"
    trace = json.dumps(batch.meta, ensure_ascii=False)
    assert "user:pass" not in trace
    assert "never-persist-this-value" not in trace
    assert browser.closed


def test_search_page_budget_is_enforced_and_recorded(monkeypatch):
    _install_iterators(monkeypatch, pages=10)
    browser = FakeBrowser()
    adapter = _adapter_with_browser(
        monkeypatch,
        browser,
        max_videos=100,
        max_comments_per_video=0,
    )

    (batch,) = adapter.search("AI router", "wide")

    assert len(batch.videos) == 60
    assert batch.pages_fetched == 5
    assert len([c for c in batch.meta["api_calls"] if "/api/search/" in c["path"]]) == 5
    assert batch.meta["pagination_budget_reached"] is True
    assert batch.errors == ()


def test_empty_search_response_is_failure_not_zero_results(monkeypatch, tmp_path):
    _install_iterators(monkeypatch)
    browser = FakeBrowser(fail_search=True)
    adapter = _adapter_with_browser(monkeypatch, browser)

    conn = connect(tmp_path / "failed.sqlite3")
    init_db(conn)
    outcome = run_job(conn, adapter, query="AI router", profile="quick")

    assert outcome.status == "failed"
    assert "Empty response" in (outcome.error or "")
    run = Repository(conn).get_run(outcome.run_id)
    assert run is not None
    assert run["pages_fetched"] == 0
    assert run["meta"]["collection_batches"][0]["api_calls"][0]["status"] == "error"
    assert browser.closed
    conn.close()


def test_comment_error_keeps_video_and_marks_run_partial(monkeypatch, tmp_path):
    _install_iterators(monkeypatch)
    browser = FakeBrowser(fail_comments_for={"1"})
    adapter = _adapter_with_browser(monkeypatch, browser, max_videos=2, max_comments_per_video=2)

    conn = connect(tmp_path / "partial.sqlite3")
    init_db(conn)
    outcome = run_job(conn, adapter, query="AI router", profile="quick")

    assert outcome.status == "partial"
    assert "comment connection closed" in (outcome.error or "")
    assert outcome.stats.videos_inserted == 2
    rows = conn.execute("SELECT source_id, raw_json FROM video ORDER BY source_id").fetchall()
    assert len(rows) == 2
    raw_for_first = json.loads(rows[0]["raw_json"])
    assert "ConnectionError" in raw_for_first["collector"]["comments_error"]
    assert conn.execute("SELECT COUNT(*) FROM comment").fetchone()[0] == 2
    assert browser.closed
    conn.close()


def test_caps_cannot_exceed_profile_and_zero_comments_allowed():
    adapter = TikTokBrowserAdapter(max_videos=10000, max_comments_per_video=0)
    assert adapter.max_videos == 10000
    assert adapter.max_comments_per_video == 0
    with pytest.raises(ValueError):
        TikTokBrowserAdapter(max_videos=0)
    with pytest.raises(ValueError):
        TikTokBrowserAdapter(max_comments_per_video=-1)


def test_cli_accepts_live_source_and_limits():
    from agents_tiktok.__main__ import build_parser

    args = build_parser().parse_args(
        [
            "run",
            "AI router",
            "--live",
            "--profile",
            "quick",
            "--proxy",
            "http://127.0.0.1:10808",
            "--videos",
            "3",
            "--comments",
            "2",
        ]
    )
    assert args.live is True
    assert args.profile == "quick"
    assert args.videos == 3
    assert args.comments == 2
