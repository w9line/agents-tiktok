from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import pytest

from agents_tiktok.jobs import job_report, run_job
from agents_tiktok.models import CollectionBatch
from agents_tiktok.repository import Repository
from agents_tiktok.sources import TikTokCommentClient, TikTokCommentsAdapter

VIDEO_ID = "7106594312292453675"


def _comment(cid: str, *, reply_count: int = 0, parent: str = "0") -> dict:
    return {
        "cid": cid,
        "text": f"comment {cid}",
        "create_time": 1655937393,
        "digg_count": 4,
        "reply_comment_total": reply_count,
        "reply_id": parent,
        "reply_to_reply_id": "0",
        "user": {"unique_id": f"user_{cid}"},
        "opaque_source_field": {"keep": True},
    }


def test_real_comment_and_reply_pagination_ingest_preserves_raw_and_cursors(conn):
    calls: list[tuple[str, dict[str, list[str]]]] = []

    def fetch(url: str, referer: str, timeout: float) -> dict:
        parsed = urlsplit(url)
        params = parse_qs(parsed.query, keep_blank_values=True)
        calls.append((parsed.path, params))
        assert referer.endswith(f"/video/{VIDEO_ID}")
        assert timeout == 15
        assert params["aid"] == ["1988"]
        assert params["msToken"] == [""]
        if parsed.path.endswith("/api/comment/list/"):
            if params["cursor"] == ["0"]:
                return {
                    "status_code": 0,
                    "comments": [_comment("root-1", reply_count=2), _comment("root-2")],
                    "cursor": 20,
                    "has_more": 1,
                }
            assert params["cursor"] == ["20"]
            return {"status_code": 0, "comments": [_comment("root-3")], "cursor": 40, "has_more": 0}
        assert parsed.path.endswith("/api/comment/list/reply/")
        assert params["item_id"] == [VIDEO_ID]
        assert params["comment_id"] == ["root-1"]
        if params["cursor"] == ["0"]:
            return {
                "status_code": 0,
                "comments": [_comment("reply-1", parent="root-1")],
                "cursor": 1,
                "has_more": 1,
            }
        assert params["cursor"] == ["1"]
        return {
            "status_code": 0,
            "comments": [_comment("reply-2")],
            "cursor": 2,
            "has_more": 0,
        }

    client = TikTokCommentClient(json_fetcher=fetch)
    adapter = TikTokCommentsAdapter(client, max_comment_pages=2)
    outcome = run_job(conn, adapter, query=VIDEO_ID, profile="wide")

    assert outcome.status == "succeeded"
    assert outcome.pages_fetched == 4
    assert outcome.stats.comments_inserted == 5
    assert len(calls) == 4
    assert [params["cursor"] for _, params in calls] == [["0"], ["20"], ["0"], ["1"]]
    assert calls[0][0].endswith("/api/comment/list/")
    assert calls[1][0].endswith("/api/comment/list/")
    assert calls[2][0].endswith("/api/comment/list/reply/")
    assert calls[3][0].endswith("/api/comment/list/reply/")
    rows = conn.execute(
        "SELECT source_id, parent_source_id, raw_json FROM comment ORDER BY source_id"
    ).fetchall()
    by_id = {row["source_id"]: row for row in rows}
    assert set(by_id) == {"root-1", "root-2", "root-3", "reply-1", "reply-2"}
    assert by_id["reply-1"]["parent_source_id"] == "root-1"
    assert by_id["reply-2"]["parent_source_id"] == "root-1"
    raw_reply = json.loads(by_id["reply-1"]["raw_json"])
    assert raw_reply["opaque_source_field"] == {"keep": True}

    report = job_report(conn, outcome.run_id)
    trace = report["run"]["meta"]["batch_meta"][0]["comment_collection"]
    assert [page["cursor_in"] for page in trace["comment_pages"]] == [0, 20]
    assert [page["cursor_in"] for page in trace["reply_pages"]] == [0, 1]
    assert trace["pages_fetched"] == 4
    assert report["run"]["meta"]["batch_errors"] == []


def test_empty_response_is_recorded_and_marks_collection_partial(conn):
    calls = 0

    def fetch(url: str, referer: str, timeout: float) -> dict:
        nonlocal calls
        calls += 1
        raise RuntimeError("TikTok returned an empty response body")

    client = TikTokCommentClient(json_fetcher=fetch, retries=0, retry_delay=0)
    adapter = TikTokCommentsAdapter(client)
    outcome = run_job(conn, adapter, query=VIDEO_ID, profile="quick")

    assert calls == 1
    assert outcome.status == "partial"
    assert outcome.pages_fetched == 1
    assert outcome.stats.videos_inserted == 1
    assert outcome.stats.comments_inserted == 0
    report = job_report(conn, outcome.run_id)
    assert report["run"]["meta"]["batch_errors"] == ["comment page 0: TikTok returned an empty response body"]
    page = report["run"]["meta"]["batch_meta"][0]["comment_collection"]["comment_pages"][0]
    assert page["error"] == "TikTok returned an empty response body"


def test_api_retries_bounded_errors_and_report_cursor_not_advanced(conn):
    calls = 0

    def fetch(url: str, referer: str, timeout: float) -> dict:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise RuntimeError("TikTok returned an empty response body")
        return {"status_code": 0, "comments": [_comment("root-1")], "cursor": 0, "has_more": 1}

    outcome = run_job(
        conn,
        TikTokCommentsAdapter(TikTokCommentClient(json_fetcher=fetch, retries=2, retry_delay=0)),
        query=VIDEO_ID,
        profile="quick",
    )
    assert calls == 3
    assert outcome.status == "partial"
    assert outcome.pages_fetched == 1
    report = job_report(conn, outcome.run_id)
    meta = report["run"]["meta"]
    assert meta["batch_errors"] == ["comment page 0: cursor did not advance"]
    trace = meta["batch_meta"][0]["comment_collection"]
    assert trace["comment_pages"][0]["cursor_in"] == 0
    assert trace["comment_pages"][0]["cursor_out"] == 0
    assert trace["comment_pages"][0]["unique_added"] == 1


def test_deduplicates_repeated_comments_and_replies_across_pages(conn):
    def fetch(url: str, referer: str, timeout: float) -> dict:
        parsed = urlsplit(url)
        params = parse_qs(parsed.query, keep_blank_values=True)
        if parsed.path.endswith("/api/comment/list/"):
            if params["cursor"] == ["0"]:
                return {
                    "status_code": 0,
                    "comments": [_comment("root-1", reply_count=1), _comment("root-2")],
                    "cursor": 20,
                    "has_more": 1,
                }
            return {
                "status_code": 0,
                "comments": [_comment("root-1", reply_count=1), _comment("root-3")],
                "cursor": 40,
                "has_more": 0,
            }
        return {
            "status_code": 0,
            "comments": [_comment("root-1", reply_count=1), _comment("reply-1", parent="root-1")],
            "cursor": 1,
            "has_more": 0,
        }

    outcome = run_job(
        conn,
        TikTokCommentsAdapter(TikTokCommentClient(json_fetcher=fetch), max_comment_pages=2),
        query=VIDEO_ID,
        profile="wide",
    )
    assert outcome.status == "succeeded"
    assert outcome.pages_fetched == 3
    assert outcome.stats.comments_inserted == 4
    rows = conn.execute("SELECT source_id FROM comment ORDER BY source_id").fetchall()
    assert [row["source_id"] for row in rows] == ["reply-1", "root-1", "root-2", "root-3"]
    assert conn.execute("SELECT COUNT(*) FROM evidence WHERE object_type='comment'").fetchone()[0] == 4


@pytest.mark.parametrize("video_id", ["", "123abc", "12 3", "-12"])
def test_rejects_non_numeric_video_ids_before_requests(video_id):
    called = False

    def fetch(url: str, referer: str, timeout: float) -> dict:
        nonlocal called
        called = True
        return {}

    client = TikTokCommentClient(json_fetcher=fetch)
    adapter = TikTokCommentsAdapter(client)
    with pytest.raises(ValueError, match="numeric"):
        adapter.search(video_id, "quick")
    assert called is False


def test_page_caps_are_reported_when_api_says_more_is_available():
    def fetch(url: str, referer: str, timeout: float) -> dict:
        parsed = urlsplit(url)
        if parsed.path.endswith("/api/comment/list/"):
            return {
                "status_code": 0,
                "comments": [_comment("root-1", reply_count=1)],
                "cursor": 20,
                "has_more": 1,
            }
        return {
            "status_code": 0,
            "comments": [_comment("reply-1")],
            "cursor": 1,
            "has_more": 1,
        }

    batch = TikTokCommentsAdapter(TikTokCommentClient(json_fetcher=fetch)).search(VIDEO_ID, "quick")[0]
    assert batch.pages_fetched == 2
    assert batch.errors == (
        "comment collection capped at 1 pages",
        "reply thread 0 capped at 1 pages",
    )


def test_non_list_comment_field_is_recorded_as_partial(conn):
    def fetch(url: str, referer: str, timeout: float) -> dict:
        return {"status_code": 0, "comments": {"unexpected": True}, "cursor": 0, "has_more": 0}

    outcome = run_job(
        conn,
        TikTokCommentsAdapter(TikTokCommentClient(json_fetcher=fetch, retries=0)),
        query=VIDEO_ID,
        profile="quick",
    )
    assert outcome.status == "partial"
    report = job_report(conn, outcome.run_id)
    trace = report["run"]["meta"]["batch_meta"][0]["comment_collection"]
    assert trace["comment_pages"][0]["error"] == "comments field was not a list"
    assert report["run"]["meta"]["batch_errors"] == ["comment page 0: comments field was not a list"]


def test_source_trace_is_saved_even_when_batch_persistence_fails(conn, monkeypatch):
    class Adapter:
        name = "tiktok"

        def search(self, query: str, profile: str) -> list[CollectionBatch]:
            return [
                CollectionBatch(
                    pages_fetched=2,
                    meta={"cursor_trace": [{"cursor_in": 0}, {"cursor_in": 20}]},
                )
            ]

    def fail_ingest(self, run_id, batch):
        raise RuntimeError("simulated disk failure")

    monkeypatch.setattr(Repository, "ingest_batch", fail_ingest)
    outcome = run_job(conn, Adapter(), query=VIDEO_ID, profile="quick")
    report = job_report(conn, outcome.run_id)
    assert outcome.status == "failed"
    assert outcome.pages_fetched == 2
    assert outcome.error == "RuntimeError: simulated disk failure"
    assert report["run"]["pages_fetched"] == 2
    assert report["run"]["meta"]["batch_meta"] == [{"cursor_trace": [{"cursor_in": 0}, {"cursor_in": 20}]}]
    assert report["run"]["error"] == "RuntimeError: simulated disk failure"
