from __future__ import annotations

from agents_tiktok.api import _run_results
from agents_tiktok.jobs import job_report, run_job
from agents_tiktok.model_adapters import SYSTEMONE_PROMPT_VERSION, CommentAnalysis
from agents_tiktok.models import (
    CollectionBatch,
    CommentRecord,
    VideoRecord,
    VideoWithComments,
)


class FixtureAdapter:
    name = "fixture-analysis-test"
    provenance_kind = "fixture"
    provenance_strategy = "synthetic_test"

    def search(self, query, profile):
        comments = (
            CommentRecord("root", "TinyShop", raw={"source": "raw-root"}),
            CommentRecord("reply1", "works?", parent_source_id="root", raw={"source": "raw-reply1"}),
            CommentRecord("reply2", "idk", parent_source_id="reply1", raw={"source": "raw-reply2"}),
            CommentRecord(
                "orphan-reply", "also short", parent_source_id="absent", raw={"source": "raw-orphan"}
            ),
        )
        return [
            CollectionBatch(
                videos=(
                    VideoWithComments(
                        VideoRecord(
                            source="tiktok",
                            source_id="video-1",
                            url="https://www.tiktok.com/@author/video/video-1",
                            description="A review of TinyShop",
                            raw={"transcript": "I used TinyShop", "ocr": "TinyShop"},
                        ),
                        comments,
                    ),
                ),
                pages_fetched=1,
            )
        ]


class RecordingAnalyzer:
    provider = "synthetic"
    model = "test-model-v1"
    prompt_version = "comment-relevance-recall-v1"

    def __init__(self):
        self.calls = []

    def analyze(self, video, comments):
        self.calls.append((video, list(comments)))
        return [
            CommentAnalysis(
                comment_id=comment.comment_id,
                status="analyzed",
                decision="not_relevant" if comment.comment_id == "root" else "insufficient_context",
                score=None,
                rationale="synthetic test result",
                evidence_quote="",
                model=self.model,
                provider=self.provider,
                raw_input={
                    "video": {"video_id": video.video_id, "query": video.research_query},
                    "comment": {"comment_id": comment.comment_id, "text": comment.text},
                    "parent_comment": (
                        {"comment_id": comment.parent_comment_id, "text": comment.parent_text}
                        if comment.parent_text is not None
                        else None
                    ),
                },
                raw_response={"decision": "synthetic"},
                prompt_version=self.prompt_version,
            )
            for comment in comments
        ]


def test_job_analyzes_every_comment_without_filtering_and_links_source_evidence(conn):
    analyzer = RecordingAnalyzer()
    outcome = run_job(
        conn,
        FixtureAdapter(),
        query="TinyShop app feedback",
        profile="quick",
        analysis_adapter=analyzer,
        analysis_batch_size=2,
    )

    assert outcome.status == "succeeded"
    assert len(analyzer.calls) == 2
    assert [len(comments) for _, comments in analyzer.calls] == [2, 2]
    assert [comment.comment_id for _, comments in analyzer.calls for comment in comments] == [
        "root",
        "reply1",
        "reply2",
        "orphan-reply",
    ]
    assert analyzer.calls[0][0].research_query == "TinyShop app feedback"
    assert analyzer.calls[1][1][0].parent_text == "works?"
    assert analyzer.calls[1][1][1].parent_text is None

    rows = conn.execute(
        "SELECT ca.*, c.source_id, e.object_id AS evidence_object_id, e.run_id AS evidence_run_id "
        "FROM comment_analysis ca JOIN comment c ON c.id = ca.comment_id "
        "JOIN evidence e ON e.id = ca.source_evidence_id WHERE ca.run_id = ? ORDER BY c.id",
        (outcome.run_id,),
    ).fetchall()
    assert len(rows) == 4
    assert {row["source_id"] for row in rows} == {"root", "reply1", "reply2", "orphan-reply"}
    assert {row["decision"] for row in rows} == {"not_relevant", "insufficient_context"}
    assert all(row["status"] == "analyzed" for row in rows)
    assert all(row["evidence_object_id"] == row["comment_id"] for row in rows)
    assert all(row["evidence_run_id"] == outcome.run_id for row in rows)
    assert all(row["model"] == "test-model-v1" for row in rows)
    assert all(row["prompt_version"] == "comment-relevance-recall-v1" for row in rows)

    report = job_report(conn, outcome.run_id)
    assert report["run"]["meta"]["comment_analysis"]["status"] == "complete"
    assert report["run"]["meta"]["comment_analysis"]["comments_total"] == 4
    result_comments = _run_results(conn, outcome.run_id)["videos"][0]["comments"]
    assert len(result_comments) == 4
    assert all(len(comment["analysis"]) == 1 for comment in result_comments)
    assert all(comment["evidence_ids"] for comment in result_comments)
    assert {comment["text"] for comment in result_comments} == {
        "TinyShop",
        "works?",
        "idk",
        "also short",
    }


def test_model_analysis_failure_is_recorded_but_keeps_all_collected_comments(conn):
    class FailingAnalyzer(RecordingAnalyzer):
        def analyze(self, video, comments):
            self.calls.append((video, list(comments)))
            raise RuntimeError("synthetic model outage")

    analyzer = FailingAnalyzer()
    outcome = run_job(
        conn,
        FixtureAdapter(),
        query="TinyShop",
        analysis_adapter=analyzer,
        analysis_batch_size=2,
    )

    assert outcome.status == "succeeded"
    assert conn.execute("SELECT COUNT(*) FROM comment WHERE video_id = 1").fetchone()[0] == 4
    rows = conn.execute(
        "SELECT status, error, source_evidence_id FROM comment_analysis WHERE run_id = ?",
        (outcome.run_id,),
    ).fetchall()
    assert len(rows) == 4
    assert all(row["status"] == "error" for row in rows)
    assert all("synthetic model outage" in row["error"] for row in rows)
    assert all(row["source_evidence_id"] is not None for row in rows)
    meta = job_report(conn, outcome.run_id)["run"]["meta"]["comment_analysis"]
    assert meta["status"] == "failed"
    assert meta["comments_error"] == 4
    assert len(_run_results(conn, outcome.run_id)["videos"][0]["comments"]) == 4




def test_cancel_between_analysis_chunks_keeps_committed_corpus_and_reports_pending(conn):
    analyzer = RecordingAnalyzer()
    outcome = run_job(
        conn,
        FixtureAdapter(),
        query="TinyShop",
        analysis_adapter=analyzer,
        analysis_batch_size=2,
        cancelled=lambda: bool(analyzer.calls),
    )

    assert outcome.status == "cancelled"
    assert conn.execute("SELECT COUNT(*) FROM comment WHERE video_id = 1").fetchone()[0] == 4
    analysis_count = conn.execute(
        "SELECT COUNT(*) FROM comment_analysis WHERE run_id = ?", (outcome.run_id,)
    ).fetchone()[0]
    assert analysis_count == 2
    analysis = job_report(conn, outcome.run_id)["run"]["meta"]["comment_analysis"]
    assert analysis["status"] == "partial"
    assert analysis["comments_collected"] == 4
    assert analysis["comments_total"] == 2
    assert analysis["comments_pending"] == 2
    assert len(_run_results(conn, outcome.run_id)["videos"][0]["comments"]) == 4


def test_selected_but_unconfigured_model_records_errors_without_failing_collection(conn, monkeypatch):
    monkeypatch.setenv("COMMENT_ANALYSIS_PROVIDER", "jev")
    monkeypatch.delenv("JEV_DECISIONS_URL", raising=False)
    monkeypatch.delenv("JEV_TYPED_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("LITELLM_BASE_URL", raising=False)

    outcome = run_job(conn, FixtureAdapter(), query="TinyShop")

    assert outcome.status == "succeeded"
    assert conn.execute("SELECT COUNT(*) FROM comment WHERE video_id = 1").fetchone()[0] == 4
    rows = conn.execute(
        "SELECT provider, model, prompt_version, status, error, source_evidence_id "
        "FROM comment_analysis WHERE run_id = ?",
        (outcome.run_id,),
    ).fetchall()
    assert len(rows) == 4
    assert all(row["provider"] == "jev-typed" for row in rows)
    assert all(row["model"] == "jev" for row in rows)
    assert all(row["prompt_version"] == "comment-relevance-recall-v1" for row in rows)
    assert all(row["status"] == "error" for row in rows)
    assert all("/v1/decisions" in row["error"] for row in rows)
    assert all(row["source_evidence_id"] is not None for row in rows)
    assert job_report(conn, outcome.run_id)["run"]["meta"]["comment_analysis"]["status"] == "failed"


def test_systemone_provider_is_wired_to_job_storage_and_distinct_prompt_version(conn, monkeypatch):
    from agents_tiktok.jobs import SystemOneNoulAdapter

    class FakeSystemOne(RecordingAnalyzer):
        provider = "jev-systemone"
        model = "jev-1.13-free"
        prompt_version = SYSTEMONE_PROMPT_VERSION

    analyzer = FakeSystemOne()
    monkeypatch.setenv("COMMENT_ANALYSIS_PROVIDER", "systemone")
    monkeypatch.setattr(SystemOneNoulAdapter, "from_env", lambda: analyzer)

    outcome = run_job(conn, FixtureAdapter(), query="synthetic direct inference adapter")

    assert outcome.status == "succeeded"
    rows = conn.execute(
        "SELECT provider, model, prompt_version, confidence, decision "
        "FROM comment_analysis WHERE run_id = ?",
        (outcome.run_id,),
    ).fetchall()
    assert len(rows) == 4
    assert all(row["provider"] == "jev-systemone" for row in rows)
    assert all(row["model"] == "jev-1.13-free" for row in rows)
    assert all(row["prompt_version"] == SYSTEMONE_PROMPT_VERSION for row in rows)
    assert all(row["confidence"] is None for row in rows)
    meta = job_report(conn, outcome.run_id)["run"]["meta"]["comment_analysis"]
    assert meta["provider"] == "jev-systemone"
    assert meta["model"] == "jev-1.13-free"
    assert meta["prompt_version"] == SYSTEMONE_PROMPT_VERSION


def test_analysis_is_disabled_unless_provider_is_explicitly_selected(conn, monkeypatch):
    monkeypatch.delenv("COMMENT_ANALYSIS_PROVIDER", raising=False)
    # Endpoint/model configuration alone must not opt collection into inference.
    monkeypatch.setenv("SYSTEMONE_ENDPOINT_URL", "https://systemone.test/v1/systemone")
    monkeypatch.setenv("SYSTEMONE_MODEL", "jev-1.13-free")

    outcome = run_job(conn, FixtureAdapter(), query="TinyShop")

    assert outcome.status == "succeeded"
    assert conn.execute("SELECT COUNT(*) FROM comment WHERE video_id = 1").fetchone()[0] == 4
    analysis_count = conn.execute(
        "SELECT COUNT(*) FROM comment_analysis WHERE run_id = ?", (outcome.run_id,)
    ).fetchone()[0]
    assert analysis_count == 0
    assert job_report(conn, outcome.run_id)["run"]["meta"]["comment_analysis"]["status"] == "disabled"
