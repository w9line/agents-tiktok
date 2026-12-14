from __future__ import annotations

import http.client
import json
import sqlite3
import urllib.error
from email.message import Message

import pytest

import agents_tiktok.comment_backfill as comment_backfill
from agents_tiktok.comment_backfill import (
    ActiveBackfillExists,
    BackfillLimits,
    TikTokCommentBackfill,
    is_public_tiktok_video_id,
)
from agents_tiktok.models import CommentRecord, VideoRecord
from agents_tiktok.repository import Repository

VIDEO_ID = "7106594312292453675"


class FakePages:
    def __init__(self, pages, *, replies=None, failure=None):
        self.pages = pages
        self.replies = replies or {}
        self.failure = failure
        self.calls = []
        self.reply_calls = []

    def fetch_page(self, video_id: str, cursor: int, count: int, **kwargs) -> dict:
        self.calls.append((video_id, cursor, count))
        if self.failure:
            exc, self.failure = self.failure, None
            raise exc
        return self.pages[(video_id, cursor)]

    def fetch_reply_page(self, video_id: str, parent_id: str, cursor: int, count: int, **kwargs) -> dict:
        self.reply_calls.append((video_id, parent_id, cursor, count))
        return self.replies[(video_id, parent_id, cursor)]


def _comment(cid: str, *, parent: str = "0", reply_total: int = 0) -> dict:
    return {
        "cid": cid,
        "text": f"comment {cid}",
        "reply_comment_total": reply_total,
        "reply_id": parent,
        "reply_to_reply_id": "0",
        "user": {"unique_id": f"user-{cid}"},
        "opaque": {"kept": True},
    }


def _seed_video(conn, video_id: str, *, source: str = "tiktok", raw=None) -> None:
    Repository(conn).upsert_video(
        VideoRecord(source, video_id, f"https://www.tiktok.com/@_/video/{video_id}", raw=raw or {})
    )


def _limits(**kwargs) -> BackfillLimits:
    return BackfillLimits(
        max_api_pages=kwargs.pop("max_api_pages", 620),
        max_total_comments=kwargs.pop("max_total_comments", 30_000),
        max_elapsed_seconds=kwargs.pop("max_elapsed_seconds", 1800),
        max_comments_per_video=kwargs.pop("max_comments_per_video", 1000),
        max_pages_per_video=kwargs.pop("max_pages_per_video", 20),
        page_size=kwargs.pop("page_size", 20),
        min_request_interval=kwargs.pop("min_request_interval", 1),
        max_retries=kwargs.pop("max_retries", 2),
        retry_base_seconds=kwargs.pop("retry_base_seconds", 0),
        **kwargs,
    )


def test_backfill_skips_parsing_comment_ids_seen_on_prior_page(conn, tmp_path, monkeypatch):
    _seed_video(conn, VIDEO_ID)
    pages = {
        (VIDEO_ID, 0): {
            "comments": [_comment("c1"), _comment("c2", parent="c1")],
            "cursor": 20,
            "has_more": 1,
        },
        (VIDEO_ID, 20): {
            "comments": [_comment("c2", parent="c3"), _comment("c3")],
            "cursor": 40,
            "has_more": 0,
        },
    }
    parsed_ids = []
    original_parser = comment_backfill._comment_record

    def record(raw, fallback_parent_id=None):
        parsed_ids.append(raw["cid"])
        return original_parser(raw, fallback_parent_id=fallback_parent_id)

    monkeypatch.setattr(comment_backfill, "_comment_record", record)
    report = TikTokCommentBackfill(
        conn,
        FakePages(pages),
        limits=_limits(),
        checkpoint_path=tmp_path / "skip-duplicate-parse.json",
        sleep=lambda _seconds: None,
    ).run()

    assert report.status == "succeeded"
    assert report.comments_accepted == 3
    assert parsed_ids == ["c1", "c2", "c3"]
    stored_parent = conn.execute("SELECT parent_source_id FROM comment WHERE source_id='c2'").fetchone()[0]
    assert stored_parent == "c1"


def test_backfill_paginates_deduplicates_and_preserves_parent_raw_and_evidence(conn, tmp_path):
    original_raw = {"original": "video payload", "opaque": [1, 2, 3]}
    _seed_video(conn, VIDEO_ID, raw=original_raw)
    pages = {
        (VIDEO_ID, 0): {
            "status_code": 0,
            "comments": [_comment("c1"), _comment("c2", parent="c1")],
            "cursor": 20,
            "has_more": 1,
        },
        (VIDEO_ID, 20): {
            "status_code": 0,
            "comments": [_comment("c2", parent="c1"), _comment("c3")],
            "cursor": 40,
            "has_more": 0,
        },
    }
    client = FakePages(pages)
    clock = [0.0]

    def sleep(seconds):
        clock[0] += seconds

    adapter = TikTokCommentBackfill(
        conn,
        client,
        limits=_limits(),
        checkpoint_path=tmp_path / "checkpoint.json",
        clock=lambda: clock[0],
        sleep=sleep,
    )
    report = adapter.run()
    assert report.status == "succeeded"
    assert report.api_pages == 2
    assert report.comments_accepted == 3
    video_raw = conn.execute("SELECT raw_json FROM video WHERE source_id=?", (VIDEO_ID,)).fetchone()[0]
    assert json.loads(video_raw) == original_raw
    assert client.calls == [(VIDEO_ID, 0, 20), (VIDEO_ID, 20, 20)]
    rows = conn.execute(
        "SELECT source_id,parent_source_id,raw_json FROM comment ORDER BY source_id"
    ).fetchall()
    by_id = {row["source_id"]: row for row in rows}
    assert set(by_id) == {"c1", "c2", "c3"}
    assert by_id["c2"]["parent_source_id"] == "c1"
    assert json.loads(by_id["c2"]["raw_json"])["opaque"] == {"kept": True}
    assert conn.execute("SELECT COUNT(*) FROM evidence WHERE object_type='comment'").fetchone()[0] == 3
    evidence = conn.execute(
        "SELECT source,source_url,locator FROM evidence WHERE object_type='comment'"
    ).fetchall()
    assert all(row["source"] == "tiktok" and VIDEO_ID in row["source_url"] for row in evidence)
    run = Repository(conn).get_run(report.run_id)
    assert run["meta"]["run_mode"] == "tiktok_comment_backfill"
    assert run["meta"]["provenance"]["strategy"] == "public_comment_list_api+reply_api"
    assert json.loads((tmp_path / "checkpoint.json").read_text())["status"] == "complete"


def test_checkpoint_resume_after_request_failure_reuses_run_and_cursor(conn, tmp_path):
    _seed_video(conn, VIDEO_ID)
    first_pages = {(VIDEO_ID, 0): {"comments": [_comment("c1")], "cursor": 20, "has_more": 1}}
    checkpoint = tmp_path / "checkpoint.json"
    common = dict(
        conn=conn,
        limits=_limits(max_retries=0),
        checkpoint_path=checkpoint,
        sleep=lambda _seconds: None,
    )

    class FailAtSecondPage:
        def __init__(self):
            self.delegate = FakePages(first_pages)
            self.failed = False

        def fetch_page(self, video_id, cursor, count):
            if cursor == 20 and not self.failed:
                self.failed = True
                raise TimeoutError("timed out")
            return self.delegate.fetch_page(video_id, cursor, count)

    first = TikTokCommentBackfill(client=FailAtSecondPage(), **common)
    failed = first.run()
    assert failed.status == "failed"
    checkpoint_data = json.loads(checkpoint.read_text())
    assert checkpoint_data["cursor"] == 20
    run_id = failed.run_id

    second_client = FakePages({(VIDEO_ID, 20): {"comments": [_comment("c2")], "cursor": 40, "has_more": 0}})
    resumed = TikTokCommentBackfill(client=second_client, **common).run()
    assert resumed.status == "succeeded"
    assert resumed.run_id == run_id
    assert second_client.calls == [(VIDEO_ID, 20, 20)]
    assert conn.execute("SELECT COUNT(*) FROM comment").fetchone()[0] == 2
    assert Repository(conn).get_run(run_id)["status"] == "succeeded"


def test_page_and_comment_hard_caps_stop_without_extra_requests(conn, tmp_path):
    _seed_video(conn, VIDEO_ID)
    client = FakePages(
        {
            (VIDEO_ID, 0): {
                "comments": [_comment("c1"), _comment("c2")],
                "cursor": 20,
                "has_more": 1,
            }
        }
    )
    report = TikTokCommentBackfill(
        conn,
        client,
        limits=_limits(max_api_pages=10, max_total_comments=1, min_request_interval=1),
        checkpoint_path=tmp_path / "caps.json",
        sleep=lambda _seconds: None,
    ).run()
    assert report.status == "partial"
    assert report.stop_reason == "max_total_comments"
    assert report.api_pages == 1
    assert len(client.calls) == 1
    assert report.comments_accepted == 1


@pytest.mark.parametrize(
    "limits",
    [
        {"max_api_pages": 621},
        {"max_total_comments": 30001},
        {"max_elapsed_seconds": 1801},
        {"max_comments_per_video": 1001},
        {"max_pages_per_video": 21},
        {"min_request_interval": 0.99},
    ],
)
def test_hard_limits_cannot_be_raised(limits):
    with pytest.raises(ValueError):
        _limits(**limits).validated()


def test_only_existing_tiktok_numeric_video_ids_are_candidates(conn, tmp_path):
    _seed_video(conn, VIDEO_ID)
    _seed_video(conn, "123456789", source="other")
    _seed_video(conn, "non-numeric")
    assert is_public_tiktok_video_id(VIDEO_ID)
    assert not is_public_tiktok_video_id("12")
    assert not is_public_tiktok_video_id("12345x")
    adapter = TikTokCommentBackfill(
        conn,
        FakePages({}),
        checkpoint_path=tmp_path / "candidate.json",
    )
    assert adapter.candidate_video_ids() == [VIDEO_ID]


def test_403_or_challenge_is_not_retried_and_persists_checkpoint(conn, tmp_path):
    _seed_video(conn, VIDEO_ID)
    client = FakePages(
        {}, failure=urllib.error.HTTPError("https://tiktok.invalid", 403, "not forbidden", {}, None)
    )
    adapter = TikTokCommentBackfill(
        conn,
        client,
        limits=_limits(max_retries=2),
        checkpoint_path=tmp_path / "blocked.json",
        sleep=lambda _seconds: None,
    )
    report = adapter.run()
    assert report.status == "failed"
    assert report.stop_reason == "blocked"
    assert len(client.calls) == 1
    assert "403" in report.errors[0]
    assert json.loads((tmp_path / "blocked.json").read_text())["video_index"] == 0


def test_single_active_lock_blocks_second_backfill(conn, tmp_path):
    _seed_video(conn, VIDEO_ID)
    adapter = TikTokCommentBackfill(
        conn,
        FakePages({}),
        checkpoint_path=tmp_path / "active.json",
    )
    held = adapter._acquire_lock()
    try:
        with pytest.raises(ActiveBackfillExists):
            adapter.run()
    finally:
        import fcntl

        fcntl.flock(held.fileno(), fcntl.LOCK_UN)
        held.close()


def test_replies_fetched_parent_preserved_and_budgets_include_replies(conn, tmp_path):
    _seed_video(conn, VIDEO_ID)
    pages = {
        (VIDEO_ID, 0): {
            "status_code": 0,
            "comments": [_comment("10001", reply_total=2), _comment("10002")],
            "cursor": 20,
            "has_more": 0,
        }
    }
    replies = {
        (VIDEO_ID, "10001", 0): {
            "status_code": 0,
            "comments": [_comment("r1", parent="10001"), _comment("r2", parent="10001")],
            "cursor": 20,
            "has_more": 0,
        }
    }
    client = FakePages(pages, replies=replies)
    report = TikTokCommentBackfill(
        conn,
        client,
        limits=_limits(),
        checkpoint_path=tmp_path / "replies.json",
        sleep=lambda _seconds: None,
    ).run()
    assert report.status == "succeeded"
    assert report.stop_reason == "videos_exhausted"
    assert client.calls == [(VIDEO_ID, 0, 20)]
    assert client.reply_calls == [(VIDEO_ID, "10001", 0, 20)]
    assert report.api_pages == 2
    assert report.top_level_pages == 1
    assert report.reply_pages == 1
    assert report.replies_accepted == 2
    assert report.comments_accepted == 4
    rows = conn.execute("SELECT source_id, parent_source_id FROM comment").fetchall()
    by_id = {row["source_id"]: row["parent_source_id"] for row in rows}
    assert by_id["10001"] is None and by_id["10002"] is None
    assert by_id["r1"] == "10001" and by_id["r2"] == "10001"
    checkpoint = json.loads((tmp_path / "replies.json").read_text())
    assert [entry["kind"] for entry in checkpoint["page_trace"]] == ["top", "reply"]

    # Page budget counts replies too: top page exhausts the 1-page budget.
    tmp2 = tmp_path / "budget"
    tmp2.mkdir()
    _seed_video(conn, "7106594312292453676")
    cap_client = FakePages(
        {
            (VIDEO_ID, 0): pages[(VIDEO_ID, 0)],
            ("7106594312292453676", 0): pages[(VIDEO_ID, 0)],
        },
        replies=replies,
    )
    capped = TikTokCommentBackfill(
        conn,
        cap_client,
        limits=_limits(max_api_pages=1),
        checkpoint_path=tmp2 / "replies.json",
        sleep=lambda _seconds: None,
    ).run()
    assert capped.status == "partial"
    assert capped.stop_reason == "max_api_pages"
    assert capped.api_pages == 1
    assert cap_client.reply_calls == []

    # Comment budget counts replies too: a reply page is asked for only the
    # remaining slot and extra rows in its response are discarded.
    tmp3 = tmp_path / "budget2"
    tmp3.mkdir()
    root_only = {
        (VIDEO_ID, 0): {
            "status_code": 0,
            "comments": [_comment("10001", reply_total=2)],
            "cursor": 20,
            "has_more": 0,
        }
    }
    capped_client = FakePages(root_only, replies=replies)
    capped2 = TikTokCommentBackfill(
        conn,
        capped_client,
        limits=_limits(max_total_comments=2),
        checkpoint_path=tmp3 / "replies.json",
        sleep=lambda _seconds: None,
    ).run()
    assert capped2.status == "partial"
    assert capped2.stop_reason == "max_total_comments"
    assert capped2.comments_accepted == 2
    assert capped2.replies_accepted == 1
    assert capped_client.reply_calls == [(VIDEO_ID, "10001", 0, 1)]

    # A slow top-level request leaves too little time for the paced reply
    # request; elapsed time and pacing share the same wall-clock budget.
    clock = [0.0]

    class SlowTop:
        def __init__(self):
            self.reply_calls = []

        def fetch_page(self, video_id, cursor, count):
            clock[0] += 0.75
            return root_only[(VIDEO_ID, 0)]

        def fetch_reply_page(self, video_id, parent_id, cursor, count):
            self.reply_calls.append((video_id, parent_id, cursor, count))
            return replies[(VIDEO_ID, parent_id, cursor)]

    slow_client = SlowTop()
    timed = TikTokCommentBackfill(
        conn,
        slow_client,
        limits=_limits(max_elapsed_seconds=1.5),
        checkpoint_path=tmp_path / "time-budget.json",
        clock=lambda: clock[0],
        sleep=lambda _seconds: None,
    ).run()
    assert timed.status == "partial"
    assert timed.stop_reason == "max_elapsed_seconds"
    assert timed.api_pages == 1
    assert timed.elapsed_seconds >= 0.75
    assert slow_client.reply_calls == []


def test_reply_queue_resume_without_refetch_or_duplicate(conn, tmp_path):
    _seed_video(conn, VIDEO_ID)
    checkpoint = tmp_path / "reply-resume.json"
    limits = _limits(max_retries=0)

    class FailReplyAtSecondPage:
        def __init__(self):
            self.top = FakePages(
                {
                    (VIDEO_ID, 0): {
                        "status_code": 0,
                        "comments": [_comment("10001", reply_total=2)],
                        "cursor": 20,
                        "has_more": 0,
                    }
                }
            )
            self.failed = False

        def fetch_page(self, video_id, cursor, count):
            return self.top.fetch_page(video_id, cursor, count)

        def fetch_reply_page(self, video_id, parent_id, cursor, count):
            if cursor == 20 and not self.failed:
                self.failed = True
                raise TimeoutError("timed out")
            return {
                "status_code": 0,
                "comments": [_comment(f"r-{cursor}", parent=parent_id)],
                "cursor": cursor + 20,
                "has_more": 1,
            }

        # First reply page (cursor 0) succeeds and advances the durable cursor;
        # the second reply page fails transiently so resume starts at cursor 20.

    first = TikTokCommentBackfill(
        conn,
        FailReplyAtSecondPage(),
        limits=limits,
        checkpoint_path=checkpoint,
        sleep=lambda _seconds: None,
    ).run()
    assert first.status == "failed"
    state = json.loads(checkpoint.read_text())
    assert state["reply_queue"] == [{"parent_id": "10001", "cursor": 20, "pages": 1}]

    reply_client = FakePages(
        {},
        replies={
            (VIDEO_ID, "10001", 20): {
                "status_code": 0,
                "comments": [_comment("r2", parent="10001")],
                "cursor": 40,
                "has_more": 0,
            }
        },
    )
    resumed = TikTokCommentBackfill(
        conn,
        reply_client,
        limits=limits,
        checkpoint_path=checkpoint,
        sleep=lambda _seconds: None,
    ).run()
    assert resumed.status == "succeeded"
    assert resumed.run_id == first.run_id
    assert reply_client.calls == []
    assert reply_client.reply_calls == [(VIDEO_ID, "10001", 20, 20)]
    ids = [row[0] for row in conn.execute("SELECT source_id FROM comment ORDER BY source_id").fetchall()]
    assert ids == ["10001", "r-0", "r2"]


def test_request_timeout_uses_true_remaining_budget_after_retry_backoff(conn, tmp_path):
    _seed_video(conn, VIDEO_ID)
    clock = [0.0]

    class TimeoutAwarePages:
        def __init__(self):
            self.calls = []

        def fetch_page(self, video_id, cursor, count, **kwargs):
            self.calls.append((cursor, kwargs["timeout"], clock[0]))
            if cursor == 0:
                clock[0] += 0.1
                return {"comments": [_comment("10001")], "cursor": 20, "has_more": 1}
            if len([call for call in self.calls if call[0] == 20]) == 1:
                clock[0] += 0.2
                raise TimeoutError("timed out")
            return {"comments": [_comment("10002")], "cursor": 40, "has_more": 0}

        def fetch_reply_page(self, video_id, parent_id, cursor, count, **kwargs):
            raise AssertionError("no reply requests expected")

    client = TimeoutAwarePages()
    max_elapsed = 4.0
    report = TikTokCommentBackfill(
        conn,
        client,
        limits=_limits(
            max_elapsed_seconds=max_elapsed,
            max_retries=1,
            retry_base_seconds=1.5,
            request_timeout=60,
        ),
        checkpoint_path=tmp_path / "timeout-aware.json",
        clock=lambda: clock[0],
        sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
    ).run()

    assert report.status == "succeeded"
    assert len(client.calls) == 3
    # Each injected transport sees a timeout bounded by the budget at its
    # actual invocation, including the pacing and retry-backoff sleeps.
    for _cursor, timeout, started_at in client.calls:
        assert timeout <= max_elapsed - started_at + 1e-9
    assert client.calls[-1][1] == pytest.approx(max_elapsed - client.calls[-1][2])


def test_unaccepted_capped_reply_root_is_not_queued(conn, tmp_path):
    _seed_video(conn, VIDEO_ID)
    client = FakePages(
        {
            (VIDEO_ID, 0): {
                "comments": [_comment("10001"), _comment("10002", reply_total=3)],
                "cursor": 20,
                "has_more": 1,
            }
        }
    )
    checkpoint = tmp_path / "orphan-reply.json"
    report = TikTokCommentBackfill(
        conn,
        client,
        limits=_limits(max_total_comments=1, page_size=2),
        checkpoint_path=checkpoint,
        sleep=lambda _seconds: None,
    ).run()

    assert report.status == "partial"
    assert report.stop_reason == "max_total_comments"
    assert report.comments_accepted == 1
    assert client.reply_calls == []
    assert json.loads(checkpoint.read_text())["reply_queue"] == []
    assert [row[0] for row in conn.execute("SELECT source_id FROM comment").fetchall()] == ["10001"]


def test_completed_reply_root_is_not_requeued_from_duplicate_top_page(conn, tmp_path):
    _seed_video(conn, VIDEO_ID)
    root = _comment("10001", reply_total=1)
    client = FakePages(
        {
            (VIDEO_ID, 0): {"comments": [root], "cursor": 20, "has_more": 1},
            (VIDEO_ID, 20): {"comments": [root], "cursor": 40, "has_more": 0},
        },
        replies={(VIDEO_ID, "10001", 0): {"comments": [], "cursor": 0, "has_more": 0}},
    )
    checkpoint = tmp_path / "duplicate-root.json"
    report = TikTokCommentBackfill(
        conn,
        client,
        limits=_limits(),
        checkpoint_path=checkpoint,
        sleep=lambda _seconds: None,
    ).run()

    assert report.status == "succeeded"
    assert client.calls == [(VIDEO_ID, 0, 20), (VIDEO_ID, 20, 20)]
    assert client.reply_calls == [(VIDEO_ID, "10001", 0, 20)]
    state = json.loads(checkpoint.read_text())
    assert state["reply_queue"] == []
    assert report.reply_pages == 1


def test_pacing_interval_persists_across_restart(conn, tmp_path):
    _seed_video(conn, VIDEO_ID)
    checkpoint = tmp_path / "pace.json"
    first_pages = {
        (VIDEO_ID, 0): {"comments": [_comment("10001")], "cursor": 20, "has_more": 1},
    }

    class FailAtSecond:
        def __init__(self):
            self.calls = []

        def fetch_page(self, video_id, cursor, count):
            self.calls.append(cursor)
            if cursor == 20:
                raise TimeoutError("timed out")
            return first_pages[(video_id, cursor)]

    TikTokCommentBackfill(
        conn,
        FailAtSecond(),
        limits=_limits(max_retries=0),
        checkpoint_path=checkpoint,
        sleep=lambda _seconds: None,
    ).run()

    slept = []
    resumed_client = FakePages(
        {(VIDEO_ID, 20): {"comments": [_comment("10002")], "cursor": 40, "has_more": 0}}
    )
    TikTokCommentBackfill(
        conn,
        resumed_client,
        limits=_limits(max_retries=0),
        checkpoint_path=checkpoint,
        sleep=slept.append,
    ).run()
    assert slept and slept[0] > 0.0
    assert slept[0] <= 1.0


def test_single_lock_bound_to_db_not_checkpoint(conn, tmp_path):
    _seed_video(conn, VIDEO_ID)
    first = TikTokCommentBackfill(conn, FakePages({}), checkpoint_path=tmp_path / "one.json")
    second = TikTokCommentBackfill(conn, FakePages({}), checkpoint_path=tmp_path / "two.json")
    assert first._lock_path == second._lock_path
    held = first._acquire_lock()
    try:
        with pytest.raises(ActiveBackfillExists):
            second.run()
    finally:
        import fcntl

        fcntl.flock(held.fileno(), fcntl.LOCK_UN)
        held.close()


def test_403_detected_by_status_even_with_benign_phrase(conn, tmp_path):
    _seed_video(conn, VIDEO_ID)
    client = FakePages(
        {}, failure=urllib.error.HTTPError("https://tiktok.invalid", 403, "please wait", {}, None)
    )
    report = TikTokCommentBackfill(
        conn,
        client,
        limits=_limits(max_retries=2),
        checkpoint_path=tmp_path / "blocked2.json",
        sleep=lambda _seconds: None,
    ).run()
    assert report.status == "failed"
    assert report.stop_reason == "blocked"
    assert len(client.calls) == 1


def test_incomplete_read_is_retried_once_then_succeeds(conn, tmp_path):
    _seed_video(conn, VIDEO_ID)

    class IncompleteReadOnce:
        def __init__(self):
            self.calls = []
            self.failed = False

        def fetch_page(self, video_id, cursor, count, **kwargs):
            self.calls.append((video_id, cursor, count))
            if not self.failed:
                self.failed = True
                raise http.client.IncompleteRead(b"partial", 102851)
            return {
                "status_code": 0,
                "comments": [_comment("c1")],
                "cursor": 20,
                "has_more": 0,
            }

        def fetch_reply_page(self, video_id, parent_id, cursor, count, **kwargs):
            raise AssertionError("no reply requests expected")

    client = IncompleteReadOnce()
    slept = []

    def sleep(seconds):
        slept.append(seconds)

    report = TikTokCommentBackfill(
        conn,
        client,
        limits=_limits(max_retries=2, retry_base_seconds=1.0),
        checkpoint_path=tmp_path / "incomplete-read.json",
        sleep=sleep,
    ).run()

    assert report.status == "succeeded"
    assert report.api_attempts == 2
    assert report.api_pages == 1
    assert report.comments_accepted == 1
    assert report.errors == []
    assert client.calls == [(VIDEO_ID, 0, 20), (VIDEO_ID, 0, 20)]
    # Retry backoff honored; the pacing interval is applied as well.
    assert 1.0 in slept
    assert conn.execute("SELECT COUNT(*) FROM comment").fetchone()[0] == 1


def test_transient_transport_errors_are_bounded_by_max_retries(conn, tmp_path):
    _seed_video(conn, VIDEO_ID)

    class DisconnectOnce:
        def __init__(self):
            self.calls = []
            self.failed = False

        def fetch_page(self, video_id, cursor, count, **kwargs):
            self.calls.append((video_id, cursor, count))
            if not self.failed:
                self.failed = True
                raise http.client.RemoteDisconnected("Remote end closed connection without response")
            return {"status_code": 0, "comments": [_comment("c1")], "cursor": 20, "has_more": 0}

        def fetch_reply_page(self, video_id, parent_id, cursor, count, **kwargs):
            raise AssertionError("no reply requests expected")

    report = TikTokCommentBackfill(
        conn,
        DisconnectOnce(),
        limits=_limits(max_retries=1, retry_base_seconds=0),
        checkpoint_path=tmp_path / "disconnect-once.json",
        sleep=lambda _seconds: None,
    ).run()

    assert report.status == "succeeded"
    assert report.api_attempts == 2
    assert report.comments_accepted == 1

    class AlwaysIncomplete:
        def __init__(self):
            self.calls = []

        def fetch_page(self, video_id, cursor, count, **kwargs):
            self.calls.append((video_id, cursor, count))
            raise http.client.IncompleteRead(b"partial", 100)

        def fetch_reply_page(self, video_id, parent_id, cursor, count, **kwargs):
            raise AssertionError("no reply requests expected")

    bounded = AlwaysIncomplete()
    failed = TikTokCommentBackfill(
        conn,
        bounded,
        limits=_limits(max_retries=2, retry_base_seconds=0),
        checkpoint_path=tmp_path / "incomplete-always.json",
        sleep=lambda _seconds: None,
    ).run()

    assert failed.status == "failed"
    assert failed.stop_reason == "request_failed"
    assert len(bounded.calls) == 3  # 1 initial attempt + max_retries=2
    assert "IncompleteRead" in failed.errors[-1]


def test_cli_comment_backfill_has_no_proxy_argument():
    from agents_tiktok.__main__ import build_parser

    with pytest.raises(SystemExit):
        build_parser().parse_args(
            ["comment-backfill", "--live", "--proxy", "http://127.0.0.1:3128"]
        )


def test_cli_requires_explicit_live_flag():
    from agents_tiktok.__main__ import build_parser

    with pytest.raises(SystemExit):
        build_parser().parse_args(["comment-backfill"])
    args = build_parser().parse_args(["comment-backfill", "--live"])
    assert args.live is True


def test_overfilled_page_is_capped_before_bulk_lookup_exceeds_sqlite_variable_limit(
    conn, tmp_path
):
    _seed_video(conn, VIDEO_ID)
    conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 21)
    comments = [_comment(f"overfilled-{index}") for index in range(25)]
    client = FakePages({(VIDEO_ID, 0): {"comments": comments, "cursor": 20, "has_more": 0}})

    report = TikTokCommentBackfill(
        conn,
        client,
        limits=_limits(page_size=20),
        checkpoint_path=tmp_path / "overfilled-page.json",
        sleep=lambda _seconds: None,
    ).run()

    assert report.status == "succeeded"
    assert client.calls == [(VIDEO_ID, 0, 20)]
    assert report.comments_accepted == 20
    assert conn.execute("SELECT COUNT(*) FROM comment").fetchone()[0] == 20
    assert conn.execute("SELECT COUNT(*) FROM evidence WHERE object_type='comment'").fetchone()[0] == 20


def test_page_ingestion_batches_new_comments_and_preserves_existing_upserts(
    conn, tmp_path, monkeypatch
):
    _seed_video(conn, VIDEO_ID)
    repo = Repository(conn)
    prior_run = repo.start_run("tiktok", "fixture", "very_deep")
    video_id = conn.execute(
        "SELECT id FROM video WHERE source = ? AND source_id = ?", ("tiktok", VIDEO_ID)
    ).fetchone()[0]
    prior = repo.upsert_comment(
        video_id,
        CommentRecord(source_id="existing", text="old text", author="old", like_count=1, raw={"old": True}),
    )
    repo.add_evidence(
        run_id=prior_run,
        object_type="comment",
        object_id=prior.object_id,
        source="tiktok",
        source_url=f"https://www.tiktok.com/@_/video/{VIDEO_ID}",
        quote="old text",
        locator="comment:existing",
    )

    page = {
        "comments": [_comment("existing"), _comment("new-1"), _comment("new-2")],
        "cursor": 20,
        "has_more": 0,
    }
    original_upsert_comment = Repository.upsert_comment
    upserted_source_ids = []

    def track_existing_upsert(repository, stored_video_id, comment):
        upserted_source_ids.append(comment.source_id)
        return original_upsert_comment(repository, stored_video_id, comment)

    monkeypatch.setattr(Repository, "upsert_comment", track_existing_upsert)
    client = FakePages({(VIDEO_ID, 0): page})
    report = TikTokCommentBackfill(
        conn,
        client,
        limits=_limits(),
        checkpoint_path=tmp_path / "bulk-page.json",
        sleep=lambda _seconds: None,
    ).run()

    assert report.status == "succeeded"
    assert report.comments_accepted == 3
    assert report.comments_inserted == 2
    assert report.comments_updated == 1
    assert report.comments_unchanged == 0
    assert report.evidence_created == 4  # video + all three comments for this run
    assert upserted_source_ids == ["existing"]

    rows = {
        row["source_id"]: row
        for row in conn.execute("SELECT source_id, text, like_count, raw_json FROM comment").fetchall()
    }
    assert rows["existing"]["text"] == "comment existing"
    assert json.loads(rows["existing"]["raw_json"])["opaque"] == {"kept": True}
    assert set(rows) == {"existing", "new-1", "new-2"}
    current_evidence = conn.execute(
        "SELECT object_type, source, source_url, locator FROM evidence WHERE run_id = ? ORDER BY id",
        (report.run_id,),
    ).fetchall()
    assert len(current_evidence) == 4
    assert sum(row["object_type"] == "video" for row in current_evidence) == 1
    assert all(row["source"] == "tiktok" and VIDEO_ID in row["source_url"] for row in current_evidence)

def test_resume_old_checkpoint_without_payload_failure_fields(conn, tmp_path):
    _seed_video(conn, VIDEO_ID)
    checkpoint = tmp_path / "legacy-checkpoint.json"
    client = FakePages(
        {
            (VIDEO_ID, 0): {
                "comments": [_comment("legacy-resume")],
                "cursor": 20,
                "has_more": 0,
            }
        },
        failure=urllib.error.HTTPError("https://tiktok.invalid", 403, "blocked", Message(), None),
    )
    limits = _limits()
    first_report = TikTokCommentBackfill(
        conn,
        client,
        limits=limits,
        checkpoint_path=checkpoint,
        sleep=lambda _seconds: None,
    ).run()
    assert first_report.status == "failed"

    # Model a checkpoint written before payload-failure fields were introduced.
    legacy = json.loads(checkpoint.read_text())
    for key in ("invalid_pages", "failed_videos", "failed_replies", "payload_failures"):
        legacy.pop(key, None)
    checkpoint.write_text(json.dumps(legacy))
    assert "invalid_pages" not in json.loads(checkpoint.read_text())

    report = TikTokCommentBackfill(
        conn,
        client,
        limits=limits,
        checkpoint_path=checkpoint,
        sleep=lambda _seconds: None,
    ).run()

    assert report.status == "succeeded"
    assert report.comments_accepted == 1
    assert report.invalid_pages == 0
    assert report.failed_videos == []
    assert report.failed_replies == []
    assert report.payload_failures == []
    assert client.calls == [(VIDEO_ID, 0, 20), (VIDEO_ID, 0, 20)]
    assert [row[0] for row in conn.execute("SELECT source_id FROM comment").fetchall()] == [
        "legacy-resume"
    ]
    saved = json.loads(checkpoint.read_text())
    assert saved["invalid_pages"] == 0
    assert saved["payload_failures"] == []



def test_non_list_top_level_comments_skip_video_and_continue_with_partial_provenance(conn, tmp_path):
    later_video_id = "7106594312292453676"
    _seed_video(conn, VIDEO_ID)
    _seed_video(conn, later_video_id)
    client = FakePages(
        {
            (VIDEO_ID, 0): {"comments": {"unexpected": "object"}, "cursor": 20, "has_more": 1},
            (later_video_id, 0): {
                "comments": [_comment("20001")],
                "cursor": 20,
                "has_more": 0,
            },
        }
    )
    checkpoint = tmp_path / "malformed-top.json"

    report = TikTokCommentBackfill(
        conn,
        client,
        limits=_limits(),
        checkpoint_path=checkpoint,
        sleep=lambda _seconds: None,
    ).run()

    assert report.status == "partial"
    assert report.stop_reason == "videos_exhausted"
    assert report.api_pages == 2
    assert report.comments_accepted == 1
    assert report.invalid_pages == 1
    assert report.failed_videos == [VIDEO_ID]
    assert report.failed_replies == []
    assert report.payload_failures == [
        {
            "kind": "top",
            "video_id": VIDEO_ID,
            "parent_id": None,
            "cursor": 0,
            "reason": "comments field was not a list",
        }
    ]
    assert "comments field was not a list" in report.errors[0]
    assert client.calls == [(VIDEO_ID, 0, 20), (later_video_id, 0, 20)]
    assert [row[0] for row in conn.execute("SELECT source_id FROM comment").fetchall()] == ["20001"]
    run = Repository(conn).get_run(report.run_id)
    assert run is not None
    assert run["status"] == "partial"
    assert run["meta"]["backfill_summary"]["summary"]["invalid_pages"] == 1
    assert run["meta"]["backfill_summary"]["summary"]["failed_videos"] == [VIDEO_ID]
    saved = json.loads(checkpoint.read_text())
    assert saved["status"] == "complete"
    assert saved["payload_failures"] == report.payload_failures


def test_non_list_reply_comments_skip_thread_and_continue_queued_work(conn, tmp_path):
    later_video_id = "7106594312292453676"
    _seed_video(conn, VIDEO_ID)
    _seed_video(conn, later_video_id)
    client = FakePages(
        {
            (VIDEO_ID, 0): {
                "comments": [_comment("30001", reply_total=1), _comment("30002", reply_total=1)],
                "cursor": 20,
                "has_more": 0,
            },
            (later_video_id, 0): {
                "comments": [_comment("30003")],
                "cursor": 20,
                "has_more": 0,
            },
        },
        replies={
            (VIDEO_ID, "30001", 0): {"comments": "not-a-list", "cursor": 20, "has_more": 1},
            (VIDEO_ID, "30002", 0): {
                "comments": [_comment("r-30002", parent="30002")],
                "cursor": 20,
                "has_more": 0,
            },
        },
    )

    report = TikTokCommentBackfill(
        conn,
        client,
        limits=_limits(),
        checkpoint_path=tmp_path / "malformed-reply.json",
        sleep=lambda _seconds: None,
    ).run()

    assert report.status == "partial"
    assert report.api_pages == 4
    assert report.comments_accepted == 4
    assert report.invalid_pages == 1
    assert report.failed_videos == []
    assert report.failed_replies == [{"video_id": VIDEO_ID, "parent_id": "30001", "cursor": 0}]
    assert report.payload_failures == [
        {
            "kind": "reply",
            "video_id": VIDEO_ID,
            "parent_id": "30001",
            "cursor": 0,
            "reason": "comments field was not a list",
        }
    ]
    assert client.reply_calls == [(VIDEO_ID, "30001", 0, 20), (VIDEO_ID, "30002", 0, 20)]
    ids = {row[0] for row in conn.execute("SELECT source_id FROM comment").fetchall()}
    assert ids == {"30001", "30002", "r-30002", "30003"}
    run = Repository(conn).get_run(report.run_id)
    assert run is not None
    assert run["status"] == "partial"
    assert run["meta"]["backfill_summary"]["summary"]["failed_replies"] == report.failed_replies
