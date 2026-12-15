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


def test_jev_provider_runs_through_job_wiring_with_injected_transport(conn, monkeypatch):
    from agents_tiktok.model_adapters import JevTypedDecisionAdapter, ModelRequestError

    class FakeJevTransport:
        def __init__(self):
            self.calls = []
            self.responses = [
                {
                    "model": "jev-1.14.0",
                    "answers": [
                        {
                            "type": "choice",
                            "name": "relevance",
                            "choice": "relevant",
                            "confidence": 0.93,
                        }
                    ],
                    "usage": {"total_tokens": 100},
                },
                {
                    "model": "jev-1.14.0",
                    "answers": [{"type": "refusal", "name": "relevance"}],
                    "usage": {"total_tokens": 80},
                },
                ModelRequestError("model endpoint returned HTTP 503", retryable=False),
                {
                    "model": "jev-1.14.0",
                    "answers": [
                        {
                            "type": "choice",
                            "name": "relevance",
                            "choice": "not_relevant",
                            "confidence": 0.87,
                        }
                    ],
                    "usage": {"total_tokens": 90},
                },
            ]

        def post_json(self, url, payload, headers, timeout):
            self.calls.append((url, payload, headers, timeout))
            response = self.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response

    transport = FakeJevTransport()
    real_from_env = JevTypedDecisionAdapter.from_env.__func__

    def from_env_with_fake_transport(cls, *, transport=None, environ=None):
        assert transport is None
        return real_from_env(cls, transport=fake_transport, environ=environ)

    fake_transport = transport
    monkeypatch.setenv("COMMENT_ANALYSIS_PROVIDER", "jev")
    monkeypatch.setenv("JEV_DECISIONS_URL", "https://jev-gateway.test/v1/decisions")
    monkeypatch.setenv("JEV_MODEL", "jev-prod-alias")
    monkeypatch.setenv("JEV_API_KEY_ENV", "UNUSED_TEST_JEV_KEY")
    monkeypatch.delenv("UNUSED_TEST_JEV_KEY", raising=False)
    monkeypatch.setenv("MODEL_RETRY_ATTEMPTS", "1")
    monkeypatch.setenv("MODEL_RETRY_BACKOFF_SECONDS", "0")
    monkeypatch.setattr(JevTypedDecisionAdapter, "from_env", classmethod(from_env_with_fake_transport))

    outcome = run_job(conn, FixtureAdapter(), query="TinyShop app feedback")

    assert outcome.status == "succeeded"
    assert len(transport.calls) == 4
    rows = conn.execute(
        "SELECT ca.*, c.source_id, e.object_id AS evidence_object_id, e.run_id AS evidence_run_id, "
        "e.object_type AS evidence_object_type "
        "FROM comment_analysis ca JOIN comment c ON c.id = ca.comment_id "
        "JOIN evidence e ON e.id = ca.source_evidence_id WHERE ca.run_id = ? ORDER BY c.id",
        (outcome.run_id,),
    ).fetchall()
    assert len(rows) == 4
    assert {row["source_id"] for row in rows} == {"root", "reply1", "reply2", "orphan-reply"}
    assert all(row["provider"] == "jev-typed" for row in rows)
    assert all(row["model"] == "jev-prod-alias" for row in rows)
    assert all(row["prompt_version"] == "comment-relevance-recall-v1" for row in rows)
    assert all(row["evidence_object_id"] == row["comment_id"] for row in rows)
    assert all(row["evidence_run_id"] == outcome.run_id for row in rows)
    assert all(row["evidence_object_type"] == "comment" for row in rows)
    by_source = {row["source_id"]: row for row in rows}
    assert by_source["root"]["status"] == "analyzed"
    assert by_source["root"]["decision"] == "relevant"
    assert by_source["root"]["confidence"] == 0.93
    assert by_source["root"]["raw_response_json"] is not None
    assert by_source["root"]["raw_input_json"] is not None
    assert "TinyShop app feedback" in by_source["root"]["raw_input_json"]
    assert by_source["reply1"]["status"] == "analyzed"
    assert by_source["reply1"]["decision"] == "insufficient_context"
    assert by_source["reply1"]["confidence"] is None
    assert by_source["reply2"]["status"] == "error"
    assert by_source["reply2"]["decision"] is None
    assert "HTTP 503" in by_source["reply2"]["error"]
    assert by_source["reply2"]["raw_response_json"] is None
    assert by_source["orphan-reply"]["status"] == "analyzed"
    assert by_source["orphan-reply"]["decision"] == "not_relevant"
    assert by_source["orphan-reply"]["confidence"] == 0.87

    for url, payload, headers, _ in transport.calls:
        assert url == "https://jev-gateway.test/v1/decisions"
        assert payload["model"] == "jev-prod-alias"
        assert set(payload) == {"model", "input", "questions"}
        assert headers == {}

    meta = job_report(conn, outcome.run_id)["run"]["meta"]["comment_analysis"]
    assert meta["status"] == "partial"
    assert meta["provider"] == "jev-typed"
    assert meta["model"] == "jev-prod-alias"
    assert meta["prompt_version"] == "comment-relevance-recall-v1"
    assert meta["comments_total"] == 4
    assert meta["comments_analyzed"] == 3
    assert meta["comments_error"] == 1
    result_comments = _run_results(conn, outcome.run_id)["videos"][0]["comments"]
    assert len(result_comments) == 4
    assert all(len(comment["analysis"]) == 1 for comment in result_comments)
    assert all(comment["evidence_ids"] for comment in result_comments)
    result_by_text = {comment["text"]: comment for comment in result_comments}
    assert result_by_text["TinyShop"]["analysis"][0]["decision"] == "relevant"
    assert result_by_text["works?"]["analysis"][0]["decision"] == "insufficient_context"
    assert result_by_text["idk"]["analysis"][0]["status"] == "error"
    assert result_by_text["also short"]["analysis"][0]["decision"] == "not_relevant"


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
