"""Storage tests: dedup, transactional ingest, evidence, findings."""

from __future__ import annotations

import pytest

from agents_tiktok.models import (
    CollectionBatch,
    CommentRecord,
    FindingRecord,
    VideoRecord,
    VideoWithComments,
)
from agents_tiktok.repository import Repository


def _video(sid="v1", desc="hello"):
    return VideoRecord(
        source="tiktok",
        source_id=sid,
        url=f"https://www.tiktok.com/@a/video/{sid}",
        author="a",
        description=desc,
        raw={"id": sid},
    )


def _comment(cid="c1", text="works"):
    return CommentRecord(source_id=cid, text=text, author="u", like_count=1, raw={"id": cid})


def test_video_upsert_is_idempotent(repo):
    v = _video()
    first = repo.upsert_video(v)
    second = repo.upsert_video(v)
    assert first.action == "inserted"
    assert second.action == "unchanged"
    assert first.object_id == second.object_id


def test_video_update_detected_by_hash(repo):
    repo.upsert_video(_video(desc="old"))
    res = repo.upsert_video(_video(desc="new"))
    assert res.action == "updated"
    row = repo.get_video(res.object_id)
    assert row["description"] == "new"


def test_comment_dedup_per_video(repo):
    vid = repo.upsert_video(_video()).object_id
    a = repo.upsert_comment(vid, _comment("c1"))
    b = repo.upsert_comment(vid, _comment("c1"))
    assert a.action == "inserted" and b.action == "unchanged"
    assert a.object_id == b.object_id


def test_comment_like_count_refresh_does_not_count_as_update(repo):
    vid = repo.upsert_video(_video()).object_id
    repo.upsert_comment(vid, _comment("c1"))
    res = repo.upsert_comment(vid, CommentRecord(source_id="c1", text="works", author="u", like_count=99))
    assert res.action == "unchanged"
    assert repo.list_comments(vid)[0]["like_count"] == 99


def test_same_comment_id_on_different_videos_is_distinct(repo):
    v1 = repo.upsert_video(_video("v1")).object_id
    v2 = repo.upsert_video(_video("v2")).object_id
    c1 = repo.upsert_comment(v1, _comment("dup"))
    c2 = repo.upsert_comment(v2, _comment("dup"))
    assert c1.action == "inserted" and c2.action == "inserted"
    assert c1.object_id != c2.object_id


def test_ingest_creates_evidence_with_url_and_quote(repo):
    run = repo.start_run("tiktok", "q", "quick")
    item = VideoWithComments(_video(), (_comment("c1", "works in Kazan"),))
    stats = repo.ingest_batch(run, CollectionBatch(videos=(item,), pages_fetched=1))
    assert stats.videos_inserted == 1
    assert stats.comments_inserted == 1
    assert stats.evidence_created == 2

    vid = repo.get_video(1)
    assert vid["evidence"][0]["source_url"] == _video().url
    comment_ev = repo.evidence_for("comment", 1)
    assert comment_ev[0]["quote"] == "works in Kazan"
    assert comment_ev[0]["locator"] == "comment:c1"


def test_evidence_not_duplicated_for_same_run(repo):
    run = repo.start_run("tiktok", "q", "quick")
    item = VideoWithComments(_video(), (_comment("c1"),))
    batch = CollectionBatch(videos=(item,), pages_fetched=1)
    repo.ingest_batch(run, batch)
    stats = repo.ingest_batch(run, batch)
    assert stats.evidence_created == 0
    assert len(repo.evidence_for("video", 1)) == 1


def test_ingest_batch_rolls_back_entirely_on_failure(repo, monkeypatch):
    run = repo.start_run("tiktok", "q", "quick")
    good = VideoWithComments(_video("v1"), (_comment("c1"), _comment("c2")))
    bad = VideoWithComments(_video("v2"), (_comment("c3"),))

    original = Repository.upsert_comment
    calls = {"n": 0}

    def flaky(self, video_id, comment):
        calls["n"] += 1
        if calls["n"] == 3:  # fail on the third comment, after two writes
            raise RuntimeError("simulated store failure")
        return original(self, video_id, comment)

    monkeypatch.setattr(Repository, "upsert_comment", flaky)
    with pytest.raises(RuntimeError):
        repo.ingest_batch(run, CollectionBatch(videos=(good, bad), pages_fetched=1))

    assert repo.counts()["video"] == 0
    assert repo.counts()["comment"] == 0
    assert repo.counts()["evidence"] == 0


def test_run_lifecycle(repo):
    run = repo.start_run("tiktok", "query", "wide", meta={"note": "fixture"})
    assert repo.get_run(run)["status"] == "running"
    repo.finish_run(run, "partial", pages_fetched=2, error="boom")
    row = repo.get_run(run)
    assert row["status"] == "partial"
    assert row["pages_fetched"] == 2
    assert row["error"] == "boom"
    assert row["meta"]["note"] == "fixture"
    assert row["finished_at"] is not None


def test_finish_run_rejects_bad_status(repo):
    run = repo.start_run("tiktok", "q", "quick")
    with pytest.raises(ValueError):
        repo.finish_run(run, "done")


def test_finding_requires_evidence(repo):
    run = repo.start_run("tiktok", "q", "quick")
    item = VideoWithComments(_video(), (_comment("c1"),))
    repo.ingest_batch(run, CollectionBatch(videos=(item,)))
    ev_id = repo.evidence_for("comment", 1)[0]["id"]

    with pytest.raises(ValueError):
        repo.add_finding(run, FindingRecord(topic="app", statement="x", claim_type="hearsay"))

    fid = repo.add_finding(
        run,
        FindingRecord(
            topic="app",
            statement="A commenter reports the app fails in St Petersburg",
            claim_type="hearsay",
            evidence_ids=(ev_id,),
        ),
    )
    findings = repo.list_findings("app")
    assert findings[0]["id"] == fid
    assert findings[0]["claim_type"] == "hearsay"
    assert findings[0]["evidence"][0]["id"] == ev_id


def test_finding_rejects_unknown_evidence(repo):
    with pytest.raises(ValueError):
        repo.add_finding(
            None, FindingRecord(topic="t", statement="s", claim_type="confirmed", evidence_ids=(999,))
        )


def test_search_comments_joins_video_source(repo):
    run = repo.start_run("tiktok", "q", "quick")
    repo.ingest_batch(
        run, CollectionBatch(videos=(VideoWithComments(_video(), (_comment("c1", "Kazan works"),)),))
    )
    hits = repo.search_comments("Kazan")
    assert len(hits) == 1
    assert hits[0]["video_source_id"] == "v1"
    assert hits[0]["video_url"].startswith("https://www.tiktok.com/")
