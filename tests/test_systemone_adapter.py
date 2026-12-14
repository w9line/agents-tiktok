"""SystemOne (direct Jev ``noul``) adapter contract tests.

No external requests: every test uses a fake JSON transport and synthetic text.
"""

import ssl

import pytest

from agents_tiktok.model_adapters import (
    RELEVANCE_QUESTION,
    SYSTEMONE_PROMPT_VERSION,
    AdapterUnavailable,
    CommentInput,
    ModelRequestError,
    RetryConfig,
    SystemOneConfig,
    SystemOneNoulAdapter,
    UrllibJsonTransport,
    VideoContext,
    parse_systemone_response,
)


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


def systemone_response(
    value: float | None = 0.82, model="jev-1.13-free", name=RELEVANCE_QUESTION, extra=None
):
    answers = {name: {"type": "noul", "noul": value}}
    if extra:
        answers.update(extra)
    return {
        "model": model,
        "answers": answers,
        "usage": {
            "input_tokens": 290,
            "output_tokens": 22,
            "cost": 0,
            "opencode": {"billing_source": "free", "list_cost": 0},
        },
    }


def make_adapter(transport, **overrides):
    config_kwargs = {
        "endpoint_url": "https://systemone.test/inference/systemone/v1/systemone",
        "retry": RetryConfig(attempts=1, backoff_seconds=0),
    }
    config_kwargs.update(overrides)
    return SystemOneNoulAdapter(SystemOneConfig(**config_kwargs), transport=transport, sleep=lambda _: None)


def test_urllib_transport_uses_verified_tls_context(monkeypatch):
    captured = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return b"{}"

    def fake_urlopen(request, *, timeout, context):
        captured.update(request=request, timeout=timeout, context=context)
        return Response()

    monkeypatch.setattr("agents_tiktok.model_adapters.urllib.request.urlopen", fake_urlopen)

    response = UrllibJsonTransport().post_json(
        "https://systemone.test/inference/systemone/v1/systemone", {}, {}, 4
    )

    assert response == {}
    assert captured["request"].full_url == "https://systemone.test/inference/systemone/v1/systemone"
    assert captured["timeout"] == 4
    assert captured["context"].verify_mode == ssl.CERT_REQUIRED
    assert captured["context"].check_hostname is True


def test_systemone_posts_documented_contract_and_keeps_parent_context():
    response = systemone_response()
    transport = FakeTransport(response, response)
    adapter = make_adapter(transport)
    video = VideoContext(
        "v1",
        description="Video description",
        transcript="transcript",
        ocr="OCR",
        research_query="free ai router apis",
    )
    comments = [
        CommentInput("parent", "which router is free?"),
        CommentInput("reply", "router X, synthetic", parent_comment_id="parent", raw={"source": "raw"}),
    ]

    results = adapter.analyze(video, comments)

    assert [r.status for r in results] == ["analyzed", "analyzed"]
    assert [r.decision for r in results] == ["relevant", "relevant"]
    assert results[0].score == 0.82 and results[0].confidence is None
    assert results[0].provider == "jev-systemone"
    assert results[0].model == "jev-1.13-free"
    assert results[0].prompt_version == SYSTEMONE_PROMPT_VERSION
    assert results[0].prompt_version != "comment-relevance-recall-v1"
    assert results[1].raw_input["parent_comment"] == {"comment_id": "parent", "text": "which router is free?"}
    assert results[1].raw_input["comment"]["source"] == {"source": "raw"}
    assert results[1].raw_response == response

    assert len(transport.calls) == 2  # one request per comment
    url, payload, headers, timeout = transport.calls[1]
    assert url == "https://systemone.test/inference/systemone/v1/systemone"
    assert set(payload) == {"model", "state", "questions"}
    assert payload["model"] == "jev-1.13-free"  # direct name, never the secret/ alias
    assert payload["state"]["research_query"] == "free ai router apis"
    assert payload["state"]["parent_comment"] == {"id": "parent", "text": "which router is free?"}
    assert payload["state"]["comment"] == {"id": "reply", "text": "router X, synthetic"}
    assert payload["state"]["video"]["transcript"] == "transcript"
    assert list(payload["questions"]) == [RELEVANCE_QUESTION]
    question = payload["questions"][RELEVANCE_QUESTION]
    assert question["type"] == "noul"
    assert "Recall-first" in question["instructions"]
    assert headers == {"Authorization": "Bearer public"}  # public marker, not a secret
    assert timeout == 60


def test_systemone_optional_credential_is_sent_as_bearer_without_being_stored(monkeypatch):
    transport = FakeTransport(systemone_response())
    monkeypatch.setenv("SYSTEMONE_API_KEY", "test-token")
    adapter = make_adapter(transport)

    result = adapter.analyze(VideoContext("v"), [CommentInput("c", "synthetic")])[0]

    assert transport.calls[0][2] == {"Authorization": "Bearer test-token"}
    assert "test-token" not in str(result.raw_input)
    assert "test-token" not in str(result.raw_response)
    assert "test-token" not in str(result.error)


@pytest.mark.parametrize(
    "value, expected_decision",
    [
        (1.0, "relevant"),
        (0.5, "relevant"),
        (0.49, "insufficient_context"),
        (0.4, "insufficient_context"),
        (0.39, "not_relevant"),
        (0.0, "not_relevant"),
    ],
)
def test_systemone_thresholds_map_scalar_to_decision(value, expected_decision):
    parsed = parse_systemone_response(systemone_response(value))
    assert parsed["decision"] == expected_decision
    assert parsed["score"] == value
    assert parsed["confidence"] is None
    assert parsed["rationale"] == "" and parsed["evidence_quote"] == ""


def test_systemone_null_noul_is_abstention_not_negative():
    parsed = parse_systemone_response(systemone_response(None))
    assert parsed["decision"] == "insufficient_context"
    assert parsed["score"] is None
    assert parsed["confidence"] is None


def test_systemone_auxiliary_answers_never_become_confidence():
    """The second scalar of the same response is a separate question, not confidence."""
    transport = FakeTransport(
        systemone_response(
            0.82, extra={"self_confidence": {"type": "noul", "noul": 0.43}}
        )
    )
    adapter = make_adapter(transport, include_auxiliary_questions=True)
    result = adapter.analyze(VideoContext("v"), [CommentInput("c", "synthetic")])[0]

    assert result.status == "analyzed"
    assert result.score == 0.82
    assert result.confidence is None
    assert result.raw_response["answers"]["self_confidence"]["noul"] == 0.43
    assert set(transport.calls[0][1]["questions"]) == {"relevance", "self_confidence", "certainty"}


@pytest.mark.parametrize(
    "bad_response, expected_error",
    [
        ({"answers": {RELEVANCE_QUESTION: {"type": "noul", "noul": 0.5}}}, "string model"),
        ({"model": "jev"}, "answers object"),
        ({"model": "jev", "answers": []}, "answers object"),
        ({"model": "jev", "answers": {}}, "missing the 'relevance' answer"),
        ({"model": "jev", "answers": {"relevance": {"type": "noul", "noul": "high"}}}, "numeric noul"),
        ({"model": "jev", "answers": {"relevance": {"type": "noul", "noul": 1.4}}}, "from 0 to 1"),
        ({"model": "jev", "answers": {"relevance": {"type": "noul", "noul": True}}}, "numeric noul"),
        ({"model": "jev", "answers": {"relevance": {"type": "choice", "noul": 0.5}}}, "must be 'noul'"),
        (
            {"model": "jev", "answers": {"relevance": {"type": "noul"}}},
            "missing the 'noul' value",
        ),
    ],
)
def test_systemone_malformed_responses_are_errors_and_keep_raw_context(bad_response, expected_error):
    transport = FakeTransport(bad_response)
    adapter = make_adapter(transport)

    result = adapter.analyze(
        VideoContext("v1"), [CommentInput("c1", "original comment", raw={"keep": True})]
    )[0]

    assert result.status == "error"
    assert expected_error in result.error
    assert result.decision is None
    assert result.raw_response == bad_response
    assert result.raw_input["comment"]["source"] == {"keep": True}
    assert len(transport.calls) == 1


def test_systemone_retries_transient_failure_then_succeeds():
    transport = FakeTransport(ModelRequestError("temporary", retryable=True), systemone_response(0.9))
    adapter = make_adapter(transport, retry=RetryConfig(attempts=2, backoff_seconds=0))

    result = adapter.analyze(VideoContext("v"), [CommentInput("c", "synthetic")])[0]

    assert result.status == "analyzed" and result.score == 0.9
    assert len(transport.calls) == 2


def test_systemone_config_defaults_to_working_route_and_rejects_gateway_alias():
    default_config = SystemOneConfig.from_env({})
    assert default_config.endpoint_url == "https://opencode.ai/inference/systemone/v1/systemone"
    assert default_config.model == "jev-1.13-free"
    assert default_config.api_key_env == "SYSTEMONE_API_KEY"
    with pytest.raises(AdapterUnavailable, match="direct upstream model name"):
        SystemOneConfig.from_env(
            {
                "SYSTEMONE_ENDPOINT_URL": "https://systemone.test/v1/systemone",
                "SYSTEMONE_MODEL": "secret/jev-1.13-free",
            }
        )
    with pytest.raises(AdapterUnavailable, match="endpoint URL is required"):
        SystemOneNoulAdapter(SystemOneConfig(endpoint_url=""))


def test_systemone_config_from_env_defaults_to_direct_model_name():
    config = SystemOneConfig.from_env(
        {"SYSTEMONE_ENDPOINT_URL": "https://systemone.test/v1/systemone"}
    )
    assert config.model == "jev-1.13-free"
    assert config.api_key_env == "SYSTEMONE_API_KEY"
    assert config.include_auxiliary_questions is False
    with pytest.raises(ValueError, match="cannot exceed"):
        SystemOneConfig(endpoint_url="https://x.test", relevant_threshold=0.3, insufficient_threshold=0.6)
    with pytest.raises(ValueError, match="from 0 to 1"):
        SystemOneConfig(endpoint_url="https://x.test", relevant_threshold=1.5)
