from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta

from agents_tiktok.async_runner import recover_stale_scale_jobs
from agents_tiktok.db import connect, init_db
from agents_tiktok.jobs import job_report, resume_job, run_job
from agents_tiktok.repository import Repository
from agents_tiktok.scale import ScaleCollectionAdapter, _scale_limits


class SyntheticTikTokPages:
    """Offline source that follows Tokscrape's 12/50 cursor page shapes."""

    def __init__(
        self,
        *,
        videos: int,
        comments_per_video: int,
        observations: dict,
        fail_once: dict | None = None,
    ) -> None:
        self.videos = videos
        self.comments_per_video = comments_per_video
        self.observations = observations
        self.fail_once = fail_once

    async def search_page(self, query: str, cursor: int, search_id: str | None, count: int) -> dict:
        self.observations["search"].append((cursor, count))
        stop = min(cursor + count, self.videos)
        entries = [
            {
                "item": {
                    "id": f"v{index:03d}",
                    "desc": f"synthetic video {index}",
                    "createTime": 1_700_000_000,
                    "author": {"uniqueId": "synthetic_author"},
                }
            }
            for index in range(cursor, stop)
        ]
        return {
            "status_code": 0,
            "data": entries,
            "cursor": stop,
            "has_more": stop < self.videos,
            "log_pb": {"impr_id": search_id or "synthetic-search"},
        }

    async def comment_page(self, video_id: str, cursor: int, count: int) -> dict:
        self.observations["comments"].append((video_id, cursor, count))
        if (
            self.fail_once is not None
            and not self.fail_once["failed"]
            and video_id == self.fail_once["video_id"]
            and cursor == self.fail_once["cursor"]
        ):
            self.fail_once["failed"] = True
            raise RuntimeError("simulated process interruption")
        stop = min(cursor + count, self.comments_per_video)
        comments = [
            {"cid": f"c{index:04d}", "text": f"synthetic comment {index}"}
            for index in range(cursor, stop)
        ]
        return {
            "status_code": 0,
            "comments": comments,
            "cursor": stop,
            "has_more": stop < self.comments_per_video,
        }

    async def close(self) -> None:
        return None


def _adapter(observations: dict, *, videos: int, comments_per_video: int, fail_once=None):
    return ScaleCollectionAdapter(
        lambda: SyntheticTikTokPages(
            videos=videos,
            comments_per_video=comments_per_video,
            observations=observations,
            fail_once=fail_once,
        ),
        min_request_interval=0,
        max_retries=0,
        retry_base_seconds=0,
    )


def test_very_deep_safe_caps_match_verified_tokscrape_pagination():
    limits = _scale_limits("very_deep")
    assert limits == {
        "max_videos": 240,
        "search_page_size": 12,
        "max_search_pages": 20,
        "comment_page_size": 50,
        "max_comments_per_video": 1000,
        "max_comment_pages_per_video": 20,
        "max_total_comments": 30000,
        "max_request_pages": 620,
        "max_elapsed_seconds": 1800,
    }


def test_synthetic_10k_comments_resume_across_sqlite_reopen_without_loss(tmp_path):
    """Synthetic-only throughput/restart benchmark; no network or TikTok account."""
    db_path = tmp_path / "synthetic-scale.sqlite3"
    conn = connect(db_path)
    init_db(conn)
    observations = {"search": [], "comments": []}
    fail_once = {"failed": False, "video_id": "v039", "cursor": 50}
    adapter = _adapter(
        observations,
        videos=100,
        comments_per_video=100,
        fail_once=fail_once,
    )

    started = time.perf_counter()
    first = run_job(conn, adapter, query="synthetic-only", profile="very_deep")
    assert first.status == "partial"
    first_report = job_report(conn, first.run_id)
    first_run = first_report["run"]
    checkpoint = first_run["meta"]["scale_checkpoint"]
    assert first_run["meta"]["scale_last_failed_page"] == {
        "kind": "comments",
        "video_id": "v039",
        "cursor_in": 50,
    }
    assert checkpoint["total_comments"] == 3950
    assert conn.execute("SELECT COUNT(*) FROM comment").fetchone()[0] == 3950
    conn.close()

    # A fresh connection and source adapter simulate a process restart.
    conn = connect(db_path)
    init_db(conn)
    resumed = resume_job(conn, adapter, run_id=first.run_id)
    elapsed = time.perf_counter() - started
    assert resumed.status == "succeeded"
    assert resumed.run_id == first.run_id
    assert conn.execute("SELECT COUNT(*) FROM video").fetchone()[0] == 100
    assert conn.execute("SELECT COUNT(*) FROM comment").fetchone()[0] == 10000
    assert conn.execute("SELECT COUNT(*) FROM evidence WHERE object_type='comment'").fetchone()[0] == 10000
    per_video = conn.execute(
        "SELECT MIN(n), MAX(n) FROM (SELECT COUNT(DISTINCT c.source_id) n "
        "FROM comment c GROUP BY c.video_id)"
    ).fetchone()
    assert tuple(per_video) == (100, 100)
    # The first resumed request continues at the last durable cursor.
    assert observations["comments"][80] == ("v039", 50, 50)
    report = job_report(conn, first.run_id)
    assert report["run"]["pages_fetched"] == 209
    assert report["run"]["meta"]["scale_checkpoint"]["total_comments"] == 10000
    assert report["run"]["meta"]["scale_progress"]["api_attempts"] == 210
    assert not report["run"]["meta"]["batch_errors"]
    print(
        json.dumps(
            {
                "mode": "synthetic-only",
                "videos": 100,
                "comments": 10000,
                "successful_api_pages": 209,
                "api_attempts_including_simulated_interruption": 210,
                "elapsed_seconds": round(elapsed, 3),
                "synthetic_comments_per_second": round(10000 / elapsed, 1),
                "real_tiktok_requests": 0,
            },
            sort_keys=True,
        )
    )
    conn.close()


def test_scale_caps_are_reducible_and_no_extra_video_or_comment_page_is_fetched():
    observations = {"search": [], "comments": []}
    adapter = ScaleCollectionAdapter(
        lambda: SyntheticTikTokPages(
            videos=10,
            comments_per_video=10,
            observations=observations,
        ),
        min_request_interval=0,
        max_retries=0,
        retry_base_seconds=0,
        video_cap=3,
        comment_cap_per_video=2,
    )
    batches = list(adapter.iter_batches("synthetic", "very_deep"))
    videos = [video for batch in batches for video in batch.videos]
    assert len({video.video.source_id for video in videos}) == 3
    assert sum(len(video.comments) for video in videos) == 6
    assert len(observations["search"]) == 1
    assert len(observations["comments"]) == 3
    limits = batches[0].meta["limits"]
    assert limits["max_videos"] == 3
    assert limits["max_comments_per_video"] == 2
    assert limits["max_total_comments"] == 6


def test_stale_scale_job_recovery_is_bounded_and_only_requeues_old_heartbeats(conn):
    repo = Repository(conn)
    stale = repo.start_run(
        "tiktok",
        "synthetic",
        "very_deep",
        meta={"scale_checkpoint": {"version": 1, "phase": "comments"}, "batches_committed": 4},
    )
    fresh = repo.start_run("tiktok", "fresh", "very_deep", meta={})
    old = (datetime.now(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    conn.execute(
        "UPDATE collection_run SET worker_id='dead-worker', heartbeat_at=? WHERE id=?",
        (old, stale),
    )
    conn.execute(
        "UPDATE collection_run SET worker_id='live-worker', heartbeat_at=? WHERE id=?",
        (datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), fresh),
    )
    recovered = recover_stale_scale_jobs(conn)
    assert recovered == [stale]
    stale_run = repo.get_run(stale)
    assert stale_run["status"] == "queued"
    assert stale_run["meta"]["scale_restart_recoveries"] == 1
    assert repo.get_run(fresh)["status"] == "running"


def test_configured_live_pacer_enforces_one_second_between_synthetic_pages():
    timestamps = []

    class TimedEmptySource:
        async def search_page(self, query, cursor, search_id, count):
            timestamps.append(time.monotonic())
            next_cursor = cursor + count
            return {
                "status_code": 0,
                "data": [{"non_video_result": True}],
                "cursor": next_cursor,
                "has_more": cursor == 0,
            }

        async def comment_page(self, video_id, cursor, count):
            raise AssertionError("non-video search entries must not trigger comment requests")

        async def close(self):
            return None

    adapter = ScaleCollectionAdapter(lambda: TimedEmptySource())
    batches = list(adapter.iter_batches("synthetic-rate-test", "very_deep"))
    assert len(batches) == 2
    assert len(timestamps) == 2
    assert timestamps[1] - timestamps[0] >= 0.95
    limits = batches[0].meta["limits"]
    assert limits["min_request_interval_seconds"] == 1.0
    assert limits["max_retries_per_page"] == 2
    assert limits["max_request_attempts"] == 1860


def test_transient_rate_limit_retries_are_bounded_and_block_is_not_retried():
    observations = {"search": [], "comments": []}
    calls = {"count": 0}

    class RetrySource(SyntheticTikTokPages):
        async def search_page(self, query, cursor, search_id, count):
            calls["count"] += 1
            if calls["count"] < 3:
                raise RuntimeError("HTTP 429 from /api/search/")
            return await super().search_page(query, cursor, search_id, count)

    retrying = ScaleCollectionAdapter(
        lambda: RetrySource(videos=0, comments_per_video=0, observations=observations),
        min_request_interval=0,
        max_retries=2,
        retry_base_seconds=0,
    )
    retry_conn = connect(":memory:")
    init_db(retry_conn)
    result = run_job(retry_conn, retrying, query="synthetic-retry", profile="very_deep")
    assert result.status == "succeeded"
    assert calls["count"] == 3
    retry_conn.close()

    blocked_calls = {"count": 0}

    class BlockedSource(SyntheticTikTokPages):
        async def search_page(self, query, cursor, search_id, count):
            blocked_calls["count"] += 1
            raise RuntimeError("HTTP 403 TikTok refused request")

    blocked = ScaleCollectionAdapter(
        lambda: BlockedSource(videos=0, comments_per_video=0, observations=observations),
        min_request_interval=0,
        max_retries=2,
        retry_base_seconds=0,
    )
    blocked_conn = connect(":memory:")
    init_db(blocked_conn)
    failed = run_job(blocked_conn, blocked, query="synthetic-block", profile="very_deep")
    assert failed.status == "failed"
    assert blocked_calls["count"] == 1
    blocked_conn.close()
