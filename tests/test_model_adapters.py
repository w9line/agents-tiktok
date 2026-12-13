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


def test_jev_uses_explicit_typed_endpoint_contract_not_chat_completions():
    typed = {
        "decision": "not_relevant",
        "score": 0.1,
        "rationale": "No relevant evidence.",
        "evidence_quote": "",
    }
    transport = FakeTransport(typed)
    adapter = JevTypedDecisionAdapter(
        JevConfig(
            endpoint_url="https://jev-gateway.test/typed/decision",
            decision_schema="relevance.v2",
            model="jev-prod-alias",
            api_key_env=None,
        ),
        transport=transport,
        sleep=lambda _: None,
    )
    result = adapter.analyze(
        VideoContext("v1", description="Video description"),
        [CommentInput("c1", "Unrelated comment")],
    )[0]

    assert result.status == "analyzed"
    assert result.provider == "jev-typed"
    assert result.model == "jev-prod-alias"
    assert result.decision == "not_relevant"
    url, payload, _, _ = transport.calls[0]
    assert url == "https://jev-gateway.test/typed/decision"
    assert payload["decision_schema"] == "relevance.v2"
    assert payload["schema"]["required"] == ["decision", "score", "rationale", "evidence_quote"]
    assert payload["input"]["video"]["description"] == "Video description"
    assert "messages" not in payload
    assert "chat/completions" not in url


def test_jev_is_unavailable_without_explicit_typed_endpoint_configuration():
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
