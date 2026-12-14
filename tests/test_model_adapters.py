import json

import pytest

from agents_tiktok.model_adapters import (
    AdapterUnavailable,
    CommentInput,
    GigaChatAdapter,
    GigaChatConfig,
    JevConfig,
    JevTypedDecisionAdapter,
    ModelRequestError,
    RetryConfig,
    VideoContext,
)


def chat_response(decision="relevant", score=0.82):
    body = {
        "decision": decision,
        "score": score,
        "rationale": "The reply names a relevant service.",
        "evidence_quote": "QuickCart",
    }
    return {"id": "fixture-completion", "choices": [{"message": {"content": json.dumps(body)}}]}


class FakeTransport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def post_json(self, url, payload, headers, timeout):
        self.calls.append((url, payload, headers, timeout))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def test_gigachat_analyzes_each_comment_with_video_and_parent_context_and_keeps_raw():
    transport = FakeTransport(chat_response(), chat_response("insufficient_context", None))
    adapter = GigaChatAdapter(
        GigaChatConfig("https://litellm.test/v1/chat/completions", "internal/gigachat", api_key_env=None),
        transport=transport,
        sleep=lambda _: None,
    )
    video = VideoContext(
        video_id="v1",
        description="How I order lunch",
        transcript="Try QuickCart today",
        ocr="QuickCart app",
        raw={"source_payload": "video-original"},
        research_query="delivery apps that people recommend",
    )
    comments = [
        CommentInput("c-parent", "QuickCart", raw={"source_payload": "parent-original"}),
        CommentInput(
            "c-reply", "Is it good?", parent_comment_id="c-parent", raw={"source_payload": "reply-original"}
        ),
    ]

    results = adapter.analyze(video, comments)

    assert [r.comment_id for r in results] == ["c-parent", "c-reply"]
    assert [r.status for r in results] == ["analyzed", "analyzed"]
    assert [r.decision for r in results] == ["relevant", "insufficient_context"]
    assert [r.score for r in results] == [0.82, None]
    assert results[0].raw_input["comment"]["source"] == {"source_payload": "parent-original"}
    assert results[1].raw_input["parent_comment"] == {"comment_id": "c-parent", "text": "QuickCart"}
    assert results[1].raw_input["video"]["source"] == {"source_payload": "video-original"}
    assert results[0].raw_response["id"] == "fixture-completion"

    assert len(transport.calls) == 2  # one request per comment, not one batch score
    for url, payload, headers, _ in transport.calls:
        assert url == "https://litellm.test/v1/chat/completions"
        assert payload["model"] == "internal/gigachat"
        assert payload["response_format"] == {"type": "json_object"}
        assert "Authorization" not in headers
        assert "How I order lunch" in payload["messages"][1]["content"]
        assert "delivery apps that people recommend" in payload["messages"][1]["content"]
        assert "Recall-first" in payload["messages"][0]["content"]
    assert "QuickCart" in transport.calls[1][1]["messages"][1]["content"]


def test_model_retries_transient_errors_and_validates_response_schema():
    transport = FakeTransport(
        ModelRequestError("temporary server failure", retryable=True),
        {"choices": [{"message": {"content": '{"decision":"relevant"}'}}]},
        chat_response(),
    )
    adapter = GigaChatAdapter(
        GigaChatConfig(
            "https://litellm.test/v1/chat/completions",
            "giga-alias",
            api_key_env=None,
            retry=RetryConfig(attempts=3, backoff_seconds=0),
        ),
        transport=transport,
        sleep=lambda _: None,
    )
    result = adapter.analyze(VideoContext("v"), [CommentInput("c", "Raw comment", raw={"x": 1})])[0]

    assert result.status == "analyzed"
    assert len(transport.calls) == 3  # retries the transient error and invalid model output
    assert result.raw_input["comment"]["source"] == {"x": 1}


def test_non_retryable_http_error_is_returned_for_comment_without_dropping_raw_input():
    transport = FakeTransport(ModelRequestError("model endpoint returned HTTP 401", retryable=False))
    adapter = GigaChatAdapter(
        GigaChatConfig(
            "https://litellm.test/v1/chat/completions",
            "giga-alias",
            api_key_env=None,
            retry=RetryConfig(attempts=4, backoff_seconds=0),
        ),
        transport=transport,
        sleep=lambda _: None,
    )
    result = adapter.analyze(VideoContext("v"), [CommentInput("c", "keep me", raw={"id": "src"})])[0]

    assert result.status == "error"
    assert result.error == "model endpoint returned HTTP 401"
    assert result.decision is None
    assert result.raw_input["comment"]["source"] == {"id": "src"}
    assert len(transport.calls) == 1


def decisions_response(choice="not_relevant", confidence=0.91, include_confidence=True):
    answer = {
        "type": "choice",
        "name": "relevance",
        "choice": choice,
        "probabilities": [
            {"value": "relevant", "probability": 0.02},
            {"value": "not_relevant", "probability": 0.91},
            {"value": "insufficient_context", "probability": 0.07},
        ],
    }
    if include_confidence:
        answer["confidence"] = confidence
    return {
        "model": "jev-1.14.0",
        "answers": [answer],
        "usage": {
            "input_tokens": 401,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens": 0,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 401,
        },
    }


def test_jev_uses_litellm_decisions_contract_and_preserves_parent_context():
    response = decisions_response()
    transport = FakeTransport(response, response)
    adapter = JevTypedDecisionAdapter(
        JevConfig(
            endpoint_url="https://jev-gateway.test/v1/decisions",
            model="jev-prod-alias",
            api_key_env=None,
            retry=RetryConfig(attempts=1, backoff_seconds=0),
        ),
        transport=transport,
        sleep=lambda _: None,
    )
    video = VideoContext(
        "v1",
        description="Video description",
        transcript="transcript",
        ocr="OCR",
        research_query="delivery apps",
    )
    comments = [
        CommentInput("parent", "Original parent text"),
        CommentInput("reply", "Unrelated comment", parent_comment_id="parent", raw={"source": "raw"}),
    ]

    results = adapter.analyze(video, comments)

    assert [r.status for r in results] == ["analyzed", "analyzed"]
    assert [r.decision for r in results] == ["not_relevant", "not_relevant"]
    assert results[1].score is None  # decisions API did not return this score
    assert results[1].confidence == 0.91  # preserve returned confidence, not fabricated
    assert results[1].rationale == "" and results[1].evidence_quote == ""
    assert results[1].raw_input["parent_comment"] == {
        "comment_id": "parent",
        "text": "Original parent text",
    }
    assert results[1].raw_input["comment"]["source"] == {"source": "raw"}
    assert results[1].raw_response == response

    assert len(transport.calls) == 2  # one request per comment
    url, payload, headers, _ = transport.calls[1]
    assert url == "https://jev-gateway.test/v1/decisions"
    assert payload["model"] == "jev-prod-alias"
    assert set(payload) == {"model", "input", "questions"}
    assert len(payload["questions"]) == 1
    question = payload["questions"][0]
    assert question["type"] == "choice"
    assert question["name"] == "relevance"
    assert question["instructions"]
    assert [choice["value"] for choice in question["choices"]] == [
        "relevant",
        "not_relevant",
        "insufficient_context",
    ]
    assert payload["input"][0]["type"] == "message"
    assert payload["input"][0]["role"] == "user"
    context_text = payload["input"][0]["content"][0]["text"]
    assert '"comment_id": "parent"' in context_text
    assert "Original parent text" in context_text
    assert "Video description" in context_text and "transcript" in context_text and "OCR" in context_text
    assert "delivery apps" in context_text
    assert "Recall-first" in question["instructions"]
    assert headers == {}
    assert "chat/completions" not in url


def test_jev_decisions_can_use_litellm_base_url_or_explicit_url():
    from_env = JevConfig.from_env({"LITELLM_BASE_URL": "https://models.test/v1/"})
    explicit = JevConfig.from_env({"JEV_DECISIONS_URL": "https://models.test/v1/decisions"})
    assert from_env.endpoint_url == "https://models.test/v1/decisions"
    assert explicit.endpoint_url == "https://models.test/v1/decisions"
    assert JevConfig.from_env({"JEV_DECISIONS_URL": "https://models.test"}).endpoint_url == (
        "https://models.test/v1/decisions"
    )


def test_jev_preserves_null_confidence_and_maps_refusal_to_abstention():
    transport = FakeTransport(
        decisions_response("relevant", include_confidence=False),
        {"model": "jev", "answers": [{"type": "refusal", "name": "relevance"}], "usage": {}},
    )
    adapter = JevTypedDecisionAdapter(
        JevConfig(
            "https://models.test/v1/decisions",
            api_key_env=None,
            retry=RetryConfig(attempts=1, backoff_seconds=0),
        ),
        transport=transport,
        sleep=lambda _: None,
    )
    results = adapter.analyze(VideoContext("v"), [CommentInput("c1", "text"), CommentInput("c2", "text")])
    assert results[0].decision == "relevant"
    assert results[0].confidence is None
    assert results[0].score is None
    assert results[1].decision == "insufficient_context"
    assert results[1].confidence is None


@pytest.mark.parametrize(
    "bad_response, expected_error",
    [
        ({"answers": []}, "string model"),
        ({"model": "jev"}, "answers array"),
        ({"model": "jev", "answers": []}, "missing the 'relevance' answer"),
        (
            {"model": "jev", "answers": [{"type": "choice", "name": "relevance", "choice": "maybe"}]},
            "relevance choice",
        ),
        (
            {
                "model": "jev",
                "answers": [
                    {
                        "type": "choice",
                        "name": "relevance",
                        "choice": "relevant",
                        "confidence": 1.5,
                    }
                ],
            },
            "confidence",
        ),
        (
            {
                "model": "jev",
                "answers": [
                    {"type": "choice", "name": "relevance", "choice": "relevant"},
                    {"type": "choice", "name": "relevance", "choice": "not_relevant"},
                ],
            },
            "duplicate answer name",
        ),
        (
            {"model": "jev", "answers": [{"type": "predicate", "name": "relevance", "probability": 0.9}]},
            "answer type",
        ),
    ],
)
def test_jev_invalid_decisions_responses_are_errors_and_keep_raw_context(bad_response, expected_error):
    transport = FakeTransport(bad_response)
    adapter = JevTypedDecisionAdapter(
        JevConfig(
            "https://models.test/v1/decisions",
            api_key_env=None,
            retry=RetryConfig(attempts=1, backoff_seconds=0),
        ),
        transport=transport,
        sleep=lambda _: None,
    )
    result = adapter.analyze(
        VideoContext("v1"), [CommentInput("c1", "original comment", raw={"keep": True})]
    )[0]
    assert result.status == "error"
    assert expected_error in result.error
    assert result.raw_response == bad_response
    assert result.raw_input["comment"]["source"] == {"keep": True}
    assert len(transport.calls) == 1


def test_jev_is_unavailable_without_explicit_decisions_endpoint_configuration():
    with pytest.raises(AdapterUnavailable, match="no chat-completions fallback"):
        JevTypedDecisionAdapter.from_env(environ={})
    with pytest.raises(AdapterUnavailable, match="no chat-completions fallback"):
        JevConfig.from_env({})


def test_gigachat_config_requires_endpoint_and_alias_but_supports_configured_base_url():
    with pytest.raises(AdapterUnavailable, match="GIGACHAT_MODEL"):
        GigaChatConfig.from_env({})
    config = GigaChatConfig.from_env(
        {"LITELLM_BASE_URL": "https://models.test/v1/", "GIGACHAT_MODEL": "team/giga"}
    )
    assert config.endpoint_url == "https://models.test/v1/chat/completions"
    assert config.model == "team/giga"


def test_invalid_decision_keeps_error_and_input_for_that_comment():
    transport = FakeTransport(chat_response("maybe", 0.5))
    adapter = GigaChatAdapter(
        GigaChatConfig(
            "https://litellm.test/v1/chat/completions",
            "giga-alias",
            api_key_env=None,
            retry=RetryConfig(attempts=1, backoff_seconds=0),
        ),
        transport=transport,
        sleep=lambda _: None,
    )
    result = adapter.analyze(VideoContext("v"), [CommentInput("c", "keep", raw={"raw": True})])[0]

    assert result.status == "error"
    assert "decision must be one of" in result.error
    assert result.raw_input["comment"]["source"] == {"raw": True}
    assert result.raw_response["choices"][0]["message"]["content"] == json.dumps(
        {
            "decision": "maybe",
            "score": 0.5,
            "rationale": "The reply names a relevant service.",
            "evidence_quote": "QuickCart",
        }
    )
