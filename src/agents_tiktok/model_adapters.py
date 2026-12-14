"""Per-comment relevance analysis through explicitly configured model endpoints.

GigaChat uses LiteLLM's OpenAI-compatible chat-completions route. Jev uses
LiteLLM's typed OpenAI-Decisions route at ``/v1/decisions`` and does not fall
back to chat completions. ``SystemOneNoulAdapter`` talks directly to a Jev
SystemOne inference endpoint (a distinct upstream contract from LiteLLM's
``/v1/decisions``) and is selected only by explicit configuration. No provider
is contacted at import time.
"""

from __future__ import annotations

import json
import os
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

Decision = Literal["relevant", "not_relevant", "insufficient_context"]
DECISIONS = ("relevant", "not_relevant", "insufficient_context")
ANALYSIS_PROMPT_VERSION = "comment-relevance-recall-v1"
# Separate version for the SystemOne ``noul`` route: its label comes from a
# thresholded scalar, not from a chat or choice answer, so annotations are not
# interchangeable with the earlier prompt/route versions.
SYSTEMONE_PROMPT_VERSION = "comment-relevance-noul-v1"
SYSTEMONE_PROVIDER = "jev-systemone"
DEFAULT_SYSTEMONE_URL = "https://opencode.ai/inference/systemone/v1/systemone"
# Public, non-secret bearer marker accepted by the public SystemOne route.
# Credentials are still read from the environment; nothing is hardcoded.
SYSTEMONE_PUBLIC_BEARER = "public"

# Contract enforced locally for both model paths; a score is not a calibrated
# probability. `insufficient_context` is an explicit abstention, not a negative.
COMMENT_DECISION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": list(DECISIONS)},
        "score": {"type": ["number", "null"], "minimum": 0, "maximum": 1},
        "rationale": {"type": "string"},
        "evidence_quote": {"type": "string"},
    },
    "required": ["decision", "score", "rationale", "evidence_quote"],
    "additionalProperties": False,
}


class ModelAdapterError(RuntimeError):
    """Base error for configuration, transport, or response contract failures."""


class AdapterUnavailable(ModelAdapterError):
    """Raised when required model endpoint configuration is absent."""


class ModelRequestError(ModelAdapterError):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class ModelResponseError(ModelAdapterError):
    """Remote response did not satisfy the required decision contract."""

    def __init__(self, message: str, *, raw_response: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.raw_response = raw_response


@dataclass(frozen=True)
class VideoContext:
    video_id: str
    description: str = ""
    transcript: str = ""
    ocr: str = ""
    raw: dict[str, Any] = field(default_factory=dict)
    research_query: str = ""


@dataclass(frozen=True)
class CommentInput:
    comment_id: str
    text: str
    parent_comment_id: str | None = None
    # Supply this when the parent is not part of the analyzed comment sequence.
    parent_text: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CommentAnalysis:
    comment_id: str
    status: Literal["analyzed", "error"]
    decision: Decision | None
    score: float | None
    rationale: str | None
    evidence_quote: str | None
    model: str
    provider: str
    raw_input: dict[str, Any]
    raw_response: dict[str, Any] | None = None
    error: str | None = None
    # Model-reported confidence, only when the provider actually returns one.
    # Never synthesized: stays ``None`` when the endpoint does not report it.
    confidence: float | None = None
    prompt_version: str = ANALYSIS_PROMPT_VERSION


class JsonTransport(Protocol):
    def post_json(
        self, url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float
    ) -> dict[str, Any]: ...


class UrllibJsonTransport:
    """Small stdlib JSON transport. It never logs request headers or secrets."""

    def post_json(
        self, url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float
    ) -> dict[str, Any]:
        request = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "agents-tiktok/0.1.0",
                **headers,
            },
            method="POST",
        )
        try:
            # Keep urllib's environment proxy routing while explicitly enforcing
            # certificate and hostname checks for this request.
            with urllib.request.urlopen(
                request, timeout=timeout, context=ssl.create_default_context()
            ) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            retryable = exc.code == 429 or exc.code >= 500
            raise ModelRequestError(f"model endpoint returned HTTP {exc.code}", retryable=retryable) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # Do not expose a URL that may contain deployment-specific details.
            reason = getattr(exc, "reason", None)
            suffix = f" ({type(reason).__name__})" if reason is not None else ""
            raise ModelRequestError(f"model endpoint request failed{suffix}", retryable=True) from None
        try:
            decoded = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ModelResponseError("model endpoint returned invalid JSON") from None
        if not isinstance(decoded, dict):
            raise ModelResponseError("model endpoint response must be a JSON object")
        return decoded


@dataclass(frozen=True)
class RetryConfig:
    attempts: int = 3
    backoff_seconds: float = 0.2

    def __post_init__(self) -> None:
        if self.attempts < 1:
            raise ValueError("retry attempts must be at least 1")
        if self.backoff_seconds < 0:
            raise ValueError("retry backoff cannot be negative")


@dataclass(frozen=True)
class GigaChatConfig:
    endpoint_url: str
    model: str
    api_key_env: str | None = "LITELLM_API_KEY"
    timeout_seconds: float = 30
    retry: RetryConfig = field(default_factory=RetryConfig)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> GigaChatConfig:
        env = os.environ if environ is None else environ
        endpoint = env.get("LITELLM_CHAT_COMPLETIONS_URL")
        if not endpoint:
            base_url = env.get("LITELLM_BASE_URL")
            endpoint = f"{base_url.rstrip('/')}/chat/completions" if base_url else None
        model = env.get("GIGACHAT_MODEL")
        if not endpoint or not model:
            raise AdapterUnavailable(
                "configure LITELLM_CHAT_COMPLETIONS_URL (or LITELLM_BASE_URL) "
                "and GIGACHAT_MODEL before using GigaChat"
            )
        return cls(
            endpoint_url=endpoint,
            model=model,
            api_key_env=env.get("LITELLM_API_KEY_ENV", "LITELLM_API_KEY"),
            timeout_seconds=float(env.get("LITELLM_TIMEOUT_SECONDS", "30")),
            retry=RetryConfig(
                attempts=int(env.get("MODEL_RETRY_ATTEMPTS", "3")),
                backoff_seconds=float(env.get("MODEL_RETRY_BACKOFF_SECONDS", "0.2")),
            ),
        )


@dataclass(frozen=True)
class JevConfig:
    """LiteLLM ``/v1/decisions`` endpoint configuration for Jev.

    Jev is served by LiteLLM's typed decision route (``POST /v1/decisions``),
    not by chat completions. The endpoint URL is deployment-specific; a base
    URL is accepted and normalised to ``<base>/v1/decisions``.
    """

    endpoint_url: str
    model: str = "jev"
    api_key_env: str | None = "LITELLM_API_KEY"
    timeout_seconds: float = 30
    retry: RetryConfig = field(default_factory=RetryConfig)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> JevConfig:
        env = os.environ if environ is None else environ
        endpoint = env.get("JEV_DECISIONS_URL") or env.get("JEV_TYPED_ENDPOINT_URL")
        if not endpoint:
            base_url = env.get("LITELLM_BASE_URL")
            endpoint = f"{base_url.rstrip('/')}/decisions" if base_url else None
        if not endpoint:
            raise AdapterUnavailable(
                "Jev is unavailable until JEV_DECISIONS_URL (or LITELLM_BASE_URL) points to a "
                "LiteLLM /v1/decisions endpoint; no chat-completions fallback is used"
            )
        return cls(
            endpoint_url=normalize_decisions_url(endpoint),
            model=env.get("JEV_MODEL") or "jev",
            api_key_env=env.get("JEV_API_KEY_ENV", "LITELLM_API_KEY"),
            timeout_seconds=float(env.get("JEV_TIMEOUT_SECONDS", "30")),
            retry=RetryConfig(
                attempts=int(env.get("MODEL_RETRY_ATTEMPTS", "3")),
                backoff_seconds=float(env.get("MODEL_RETRY_BACKOFF_SECONDS", "0.2")),
            ),
        )


def normalize_decisions_url(endpoint_url: str) -> str:
    """Return a ``/v1/decisions`` route for a given proxy base or route URL."""
    trimmed = endpoint_url.rstrip("/")
    if not trimmed:
        return trimmed
    if trimmed.endswith("/decisions"):
        return trimmed
    if trimmed.endswith("/v1"):
        return f"{trimmed}/decisions"
    return f"{trimmed}/v1/decisions"


class _PerCommentAdapter:
    provider: str
    model: str

    def __init__(
        self,
        *,
        endpoint_url: str,
        model: str,
        api_key_env: str | None,
        timeout_seconds: float,
        retry: RetryConfig,
        transport: JsonTransport | None,
        sleep: Callable[[float], None],
    ) -> None:
        self.endpoint_url = endpoint_url
        self.model = model
        self.api_key_env = api_key_env
        self.timeout_seconds = timeout_seconds
        self.retry = retry
        self.transport = transport or UrllibJsonTransport()
        self._sleep = sleep
        self.prompt_version = ANALYSIS_PROMPT_VERSION

    def analyze(self, video: VideoContext, comments: Sequence[CommentInput]) -> list[CommentAnalysis]:
        """Analyze every input comment separately, preserving order and failures."""
        parent_by_id = {comment.comment_id: comment.text for comment in comments}
        return [self._analyze_one(video, comment, parent_by_id) for comment in comments]

    def _analyze_one(
        self, video: VideoContext, comment: CommentInput, parent_by_id: Mapping[str, str]
    ) -> CommentAnalysis:
        parent_text = comment.parent_text
        if parent_text is None and comment.parent_comment_id is not None:
            parent_text = parent_by_id.get(comment.parent_comment_id)
        raw_input = {
            "video": {
                "video_id": video.video_id,
                "research_query": video.research_query,
                "description": video.description,
                "transcript": video.transcript,
                "ocr": video.ocr,
                "source": video.raw,
            },
            "comment": {
                "comment_id": comment.comment_id,
                "text": comment.text,
                "parent_comment_id": comment.parent_comment_id,
                "source": comment.raw,
            },
            "parent_comment": (
                {"comment_id": comment.parent_comment_id, "text": parent_text}
                if parent_text is not None
                else None
            ),
        }
        try:
            result, raw_response = self._with_retries(
                lambda: self._invoke_and_validate(video, comment, parent_text)
            )
            return CommentAnalysis(
                comment_id=comment.comment_id,
                status="analyzed",
                model=self.model,
                provider=self.provider,
                raw_input=raw_input,
                raw_response=raw_response,
                prompt_version=self.prompt_version,
                **result,
            )
        except ModelAdapterError as exc:
            error = str(exc)
            raw_response = getattr(exc, "raw_response", None)
        except (TimeoutError, OSError) as exc:
            error = f"model endpoint request failed ({type(exc).__name__})"
            raw_response = None
        return CommentAnalysis(
            comment_id=comment.comment_id,
            status="error",
            decision=None,
            score=None,
            rationale=None,
            evidence_quote=None,
            model=self.model,
            provider=self.provider,
            raw_input=raw_input,
            raw_response=raw_response,
            error=error,
            prompt_version=self.prompt_version,
        )

    def _with_retries(self, operation: Callable[[], tuple[dict[str, Any], dict[str, Any]]]):
        last_error: Exception | None = None
        for attempt in range(self.retry.attempts):
            try:
                return operation()
            except ModelRequestError as exc:
                last_error = exc
                retryable = exc.retryable
            except ModelResponseError as exc:
                last_error = exc
                retryable = True
            except (TimeoutError, OSError) as exc:
                last_error = exc
                retryable = True
            if not retryable or attempt + 1 >= self.retry.attempts:
                break
            delay = self.retry.backoff_seconds * (2**attempt)
            if delay:
                self._sleep(delay)
        assert last_error is not None
        if isinstance(last_error, ModelAdapterError):
            raise last_error
        raise ModelRequestError(
            f"model endpoint request failed ({type(last_error).__name__})", retryable=False
        ) from None

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        headers: dict[str, str] = {}
        if self.api_key_env:
            api_key = os.environ.get(self.api_key_env)
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
        return self.transport.post_json(self.endpoint_url, payload, headers, self.timeout_seconds)

    def _invoke_and_validate(
        self, video: VideoContext, comment: CommentInput, parent_text: str | None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        raise NotImplementedError


def _validate_decision(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ModelResponseError("decision must be a JSON object")
    expected = {"decision", "score", "rationale", "evidence_quote"}
    if set(value) != expected:
        raise ModelResponseError("decision must contain exactly decision, score, rationale, evidence_quote")
    decision = value["decision"]
    score = value["score"]
    rationale = value["rationale"]
    evidence_quote = value["evidence_quote"]
    if decision not in DECISIONS:
        raise ModelResponseError(f"decision must be one of {', '.join(DECISIONS)}")
    if score is not None and (
        isinstance(score, bool) or not isinstance(score, (int, float)) or not 0 <= score <= 1
    ):
        raise ModelResponseError("score must be a number from 0 to 1 or null")
    if not isinstance(rationale, str) or not isinstance(evidence_quote, str):
        raise ModelResponseError("rationale and evidence_quote must be strings")
    return {
        "decision": decision,
        "score": float(score) if score is not None else None,
        "rationale": rationale,
        "evidence_quote": evidence_quote,
    }


def _chat_decision(response: dict[str, Any]) -> dict[str, Any]:
    try:
        content = response["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise ModelResponseError(
            "chat response is missing choices[0].message.content", raw_response=response
        ) from None
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except json.JSONDecodeError:
            raise ModelResponseError("chat completion was not valid JSON", raw_response=response) from None
    try:
        return _validate_decision(content)
    except ModelResponseError as exc:
        exc.raw_response = response
        raise


def _messages(video: VideoContext, comment: CommentInput, parent_text: str | None) -> list[dict[str, str]]:
    system = (
        "Assess relevance of this single TikTok comment to the research query. "
        "Use the video description, transcript, OCR, and parent comment as context. "
        "Recall-first: short names, slang, indirect replies, and plausible matches are important. "
        "Choose relevant when there is plausible supporting evidence; choose insufficient_context "
        "when a short or ambiguous mention could be relevant but context is missing. Choose "
        "not_relevant only when clearly unrelated. Do not infer missing context or exclude comments. "
        "Return only a JSON object matching the supplied schema. Scores are heuristic, not probabilities."
    )
    input_data = {
        "video": {
            "id": video.video_id,
            "research_query": video.research_query,
            "description": video.description,
            "transcript": video.transcript,
            "ocr": video.ocr,
        },
        "comment": {"id": comment.comment_id, "text": comment.text},
        "parent_comment": (
            {"id": comment.parent_comment_id, "text": parent_text} if parent_text is not None else None
        ),
    }
    user = (
        "Return one decision for this comment only. Required JSON schema: "
        f"{json.dumps(COMMENT_DECISION_SCHEMA, ensure_ascii=False)}\n"
        f"Input: {json.dumps(input_data, ensure_ascii=False)}"
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


class GigaChatAdapter(_PerCommentAdapter):
    """Analyze comments using the configured GigaChat LiteLLM chat alias."""

    provider = "gigachat"

    def __init__(
        self,
        config: GigaChatConfig,
        *,
        transport: JsonTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(
            endpoint_url=config.endpoint_url,
            model=config.model,
            api_key_env=config.api_key_env,
            timeout_seconds=config.timeout_seconds,
            retry=config.retry,
            transport=transport,
            sleep=sleep,
        )

    @classmethod
    def from_env(
        cls, *, transport: JsonTransport | None = None, environ: Mapping[str, str] | None = None
    ) -> GigaChatAdapter:
        if environ is not None:
            # Respect test/custom mappings without mutating process environment.
            config = GigaChatConfig.from_env(environ)
        else:
            config = GigaChatConfig.from_env()
        return cls(config, transport=transport)

    def _invoke_and_validate(
        self, video: VideoContext, comment: CommentInput, parent_text: str | None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        response = self._post(
            {
                "model": self.model,
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": _messages(video, comment, parent_text),
            }
        )
        return _chat_decision(response), response


RELEVANCE_QUESTION = "relevance"


def _decisions_questions() -> list[dict[str, Any]]:
    """The typed decision question sent for one comment.

    The native Decisions API has no free-text answer type. Ask one ``choice``
    question whose values are the application's exact decision enum; do not
    prompt the model for synthetic rationale or quote strings.
    """
    return [
        {
            "type": "choice",
            "name": RELEVANCE_QUESTION,
            "instructions": (
                "Recall-first: classify this single TikTok comment's relevance to the research "
                "query using the provided video description, transcript, OCR, and "
                "parent comment. Prefer 'relevant' when there is plausible supporting evidence, "
                "and 'insufficient_context' when a short or ambiguous mention could be relevant "
                "but context is missing. Use 'not_relevant' only for clearly unrelated comments. "
                "Do not infer missing context. These are advisory labels; do not filter corpus records."
            ),
            "choices": [
                {"value": "relevant", "description": "The comment bears on the research query."},
                {"value": "not_relevant", "description": "The comment is not relevant."},
                {
                    "value": "insufficient_context",
                    "description": "There is not enough context to decide; abstain.",
                },
            ],
        }
    ]


def _decisions_input(
    video: VideoContext, comment: CommentInput, parent_text: str | None
) -> list[dict[str, Any]]:
    """Build the ``input`` message array for one comment's context.

    Parent context (id + text) is attached to *this* comment's messages so the
    model sees it even when the parent is not in the analyzed sequence.
    """
    context = {
        "video": {
            "video_id": video.video_id,
            "research_query": video.research_query,
            "description": video.description,
            "transcript": video.transcript,
            "ocr": video.ocr,
        },
        "comment": {"comment_id": comment.comment_id, "text": comment.text},
        "parent_comment": (
            {"comment_id": comment.parent_comment_id, "text": parent_text}
            if parent_text is not None
            else None
        ),
    }
    return [
        {
            "type": "message",
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": (
                        "Evaluate the single comment below for relevance to the research "
                        "query, using the video description/transcript/OCR and the parent "
                        "comment as context. Do not infer missing context.\n"
                        f"Context JSON: {json.dumps(context, ensure_ascii=False)}"
                    ),
                }
            ],
        }
    ]


def _reported_confidence(value: Any, response: dict[str, Any]) -> float | None:
    """Validate and preserve provider confidence; never estimate a substitute."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise ModelResponseError("answer confidence must be a number from 0 to 1", raw_response=response)
    return float(value)


def parse_decisions_response(response: dict[str, Any]) -> dict[str, Any]:
    """Parse LiteLLM's ``{model, answers, usage}`` Decisions response shape.

    This route provides typed answers, not rationale or verbatim evidence text.
    Those shared fields remain empty; the provider's ``confidence`` is preserved
    only when present. The original full response is retained separately.
    """
    model = response.get("model")
    if not isinstance(model, str) or not model:
        raise ModelResponseError("decisions response is missing a string model", raw_response=response)
    answers = response.get("answers")
    if not isinstance(answers, list):
        raise ModelResponseError("decisions response is missing an answers array", raw_response=response)
    answer_map: dict[str, dict[str, Any]] = {}
    for answer in answers:
        if not isinstance(answer, dict) or not isinstance(answer.get("name"), str):
            raise ModelResponseError(
                "each answer must be an object with a string 'name'", raw_response=response
            )
        name = answer["name"]
        if name in answer_map:
            raise ModelResponseError(f"duplicate answer name '{name}'", raw_response=response)
        answer_map[name] = answer

    relevance = answer_map.get(RELEVANCE_QUESTION)
    if relevance is None:
        raise ModelResponseError(
            f"decisions response is missing the '{RELEVANCE_QUESTION}' answer",
            raw_response=response,
        )

    if relevance.get("type") == "refusal":
        decision: Decision = "insufficient_context"
        confidence = None
    elif relevance.get("type") == "choice":
        choice = relevance.get("choice")
        if choice not in DECISIONS:
            raise ModelResponseError(
                f"relevance choice must be one of {', '.join(DECISIONS)}", raw_response=response
            )
        decision = choice  # type: ignore[assignment]
        confidence = _reported_confidence(relevance.get("confidence"), response)
    else:
        raise ModelResponseError("relevance answer type must be 'choice' or 'refusal'", raw_response=response)

    return {
        "decision": decision,
        "score": None,
        "rationale": "",
        "evidence_quote": "",
        "confidence": confidence,
    }


class JevTypedDecisionAdapter(_PerCommentAdapter):
    """Analyze comments through LiteLLM's ``POST /v1/decisions`` route for Jev.

    The request body is the documented OpenAI-Decisions shape
    (``model`` + ``input`` message array + ``questions``), and the response is
    read as ``{model, answers, usage}``. This adapter never uses chat
    completions and never invents confidence or source data.
    """

    provider = "jev-typed"

    def __init__(
        self,
        config: JevConfig,
        *,
        transport: JsonTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not config.endpoint_url:
            raise AdapterUnavailable("Jev /v1/decisions endpoint URL is required")
        super().__init__(
            endpoint_url=normalize_decisions_url(config.endpoint_url),
            model=config.model or "jev",
            api_key_env=config.api_key_env,
            timeout_seconds=config.timeout_seconds,
            retry=config.retry,
            transport=transport,
            sleep=sleep,
        )

    @classmethod
    def from_env(
        cls, *, transport: JsonTransport | None = None, environ: Mapping[str, str] | None = None
    ) -> JevTypedDecisionAdapter:
        return cls(JevConfig.from_env(environ), transport=transport)

    def _build_payload(
        self, video: VideoContext, comment: CommentInput, parent_text: str | None
    ) -> dict[str, Any]:
        return {
            "model": self.model,
            "input": _decisions_input(video, comment, parent_text),
            "questions": _decisions_questions(),
        }

    def _invoke_and_validate(
        self, video: VideoContext, comment: CommentInput, parent_text: str | None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        payload = self._build_payload(video, comment, parent_text)
        response = self._post(payload)
        try:
            decision = parse_decisions_response(response)
        except ModelResponseError as exc:
            exc.raw_response = response
            raise
        return decision, response


# --- Direct Jev SystemOne (``noul``) route ---------------------------------
#
# The SystemOne inference route is a different contract from LiteLLM's
# ``/v1/decisions``: the request is ``{model, state, questions}`` where every
# question is ``{"type": "noul", "instructions": str}``, and the response is
# ``{"model", "answers": {name: {"type": "noul", "noul": float}}, "usage"}``.
# ``noul`` is a model-produced scalar output, **not** a calibrated probability;
# the adapter therefore never stores it as ``confidence``. The scalar is mapped
# to the shared decision enum with explicit thresholds, and ``score`` keeps the
# raw value so downstream calibration can use it while provenance records that
# it is uncalibrated.


@dataclass(frozen=True)
class SystemOneConfig:
    """Configuration for a direct Jev SystemOne ``noul`` endpoint.

    ``endpoint_url`` has no fallback to LiteLLM: omitting it raises
    :class:`AdapterUnavailable`. The gateway alias (``secret/jev-1.13-free``)
    and the direct upstream model name (``jev-1.13-free``) are different
    identifiers; ``model`` is the direct upstream name sent in the body.
    """

    endpoint_url: str
    model: str = "jev-1.13-free"
    api_key_env: str | None = "SYSTEMONE_API_KEY"
    timeout_seconds: float = 60
    retry: RetryConfig = field(default_factory=RetryConfig)
    relevant_threshold: float = 0.5
    insufficient_threshold: float = 0.4
    include_auxiliary_questions: bool = False

    def __post_init__(self) -> None:
        for name in ("relevant_threshold", "insufficient_threshold"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
                raise ValueError(f"{name} must be a number from 0 to 1")
        if self.insufficient_threshold > self.relevant_threshold:
            raise ValueError("insufficient_threshold cannot exceed relevant_threshold")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> SystemOneConfig:
        env = os.environ if environ is None else environ
        endpoint = (
            env.get("SYSTEMONE_ENDPOINT_URL")
            or env.get("SYSTEMONE_URL")
            or DEFAULT_SYSTEMONE_URL
        )
        # The alias is documented (``secret/jev-1.13-free``) but never sent to the
        # direct route; ``SYSTEMONE_MODEL`` selects the direct upstream name.
        model = env.get("SYSTEMONE_MODEL") or env.get("SYSTEMONE_UPSTREAM_MODEL") or "jev-1.13-free"
        if model.startswith("secret/"):
            raise AdapterUnavailable(
                "SYSTEMONE_MODEL must be the direct upstream model name (for example "
                "jev-1.13-free), not a gateway alias such as secret/jev-1.13-free"
            )
        return cls(
            endpoint_url=endpoint,
            model=model,
            api_key_env=env.get("SYSTEMONE_API_KEY_ENV", "SYSTEMONE_API_KEY"),
            timeout_seconds=float(env.get("SYSTEMONE_TIMEOUT_SECONDS", "60")),
            retry=RetryConfig(
                attempts=int(env.get("MODEL_RETRY_ATTEMPTS", "3")),
                backoff_seconds=float(env.get("MODEL_RETRY_BACKOFF_SECONDS", "0.2")),
            ),
            relevant_threshold=float(env.get("SYSTEMONE_RELEVANT_THRESHOLD", "0.5")),
            insufficient_threshold=float(env.get("SYSTEMONE_INSUFFICIENT_THRESHOLD", "0.4")),
            include_auxiliary_questions=_env_flag(env.get("SYSTEMONE_AUX_QUESTIONS", "")),
        )


def _env_flag(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


RELEVANCE_INSTRUCTIONS = (
    "Recall-first: classify this single TikTok comment's relevance to the research "
    "query in state.research_query, using state.video (description, transcript, OCR) "
    "and state.parent_comment as context. Answer a high value when the comment has "
    "plausible supporting evidence for the query, a middling value when a short or "
    "ambiguous mention could be relevant but context is missing, and a low value only "
    "when the comment is clearly unrelated. Do not infer missing context. This is an "
    "advisory label; no collected comment is discarded because of it."
)
# Separate question names so an auxiliary answer can never be mistaken for the
# relevance answer and silently become a confidence in storage.
CONFIDENCE_QUESTION = "self_confidence"
CERTAINTY_QUESTION = "certainty"


def _systemone_questions(include_auxiliary: bool) -> dict[str, dict[str, Any]]:
    questions: dict[str, dict[str, Any]] = {
        RELEVANCE_QUESTION: {"type": "noul", "instructions": RELEVANCE_INSTRUCTIONS}
    }
    if include_auxiliary:
        # Kept apart from ``relevance``; the values are the model's own scalar
        # outputs and are recorded in raw_response only, never as confidence.
        questions[CONFIDENCE_QUESTION] = {
            "type": "noul",
            "instructions": (
                "How sure are you about your relevance answer for the commented text "
                "in state? Higher means more sure."
            ),
        }
        questions[CERTAINTY_QUESTION] = {
            "type": "noul",
            "instructions": "How ambiguous is the comment's context? Higher means more ambiguous.",
        }
    return questions


def _systemone_state(video: VideoContext, comment: CommentInput, parent_text: str | None) -> dict[str, Any]:
    return {
        "research_query": video.research_query,
        "video": {
            "id": video.video_id,
            "description": video.description,
            "transcript": video.transcript,
            "ocr": video.ocr,
        },
        "comment": {"id": comment.comment_id, "text": comment.text},
        "parent_comment": (
            {"id": comment.parent_comment_id, "text": parent_text} if parent_text is not None else None
        ),
    }


def _systemone_scalar(value: Any, name: str, response: dict[str, Any]) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ModelResponseError(
            f"SystemOne answer '{name}' must report a numeric noul value", raw_response=response
        )
    if not 0 <= value <= 1:
        raise ModelResponseError(
            f"SystemOne answer '{name}' noul value must be from 0 to 1", raw_response=response
        )
    return float(value)


def parse_systemone_response(
    response: dict[str, Any],
    *,
    relevant_threshold: float = 0.5,
    insufficient_threshold: float = 0.4,
    question: str = RELEVANCE_QUESTION,
) -> dict[str, Any]:
    """Parse a SystemOne ``{model, answers, usage}`` response for one comment.

    The relevance answer must be a ``noul`` object with a numeric scalar in
    ``[0, 1]``. A *missing* (``noul: null``) answer is an explicit abstention and
    maps to ``insufficient_context``; a *malformed* answer is an error, not a
    silent negative label. The scalar is kept as ``score`` but never as
    ``confidence``: it is uncalibrated model output, and no calibrated
    probability was measured for this route.
    """
    if not isinstance(response, dict):
        raise ModelResponseError("SystemOne response must be a JSON object")
    model = response.get("model")
    if not isinstance(model, str) or not model:
        raise ModelResponseError("SystemOne response is missing a string model", raw_response=response)
    answers = response.get("answers")
    if not isinstance(answers, dict):
        raise ModelResponseError("SystemOne response is missing an answers object", raw_response=response)
    relevance = answers.get(question)
    if not isinstance(relevance, dict):
        raise ModelResponseError(
            f"SystemOne response is missing the '{question}' answer", raw_response=response
        )
    if relevance.get("type") != "noul":
        raise ModelResponseError(
            f"SystemOne answer '{question}' type must be 'noul'", raw_response=response
        )
    if "noul" not in relevance:
        raise ModelResponseError(
            f"SystemOne answer '{question}' is missing the 'noul' value", raw_response=response
        )
    raw_value = relevance["noul"]
    noul: float | None
    if raw_value is None:
        noul = None
        decision: Decision = "insufficient_context"
    else:
        noul = _systemone_scalar(raw_value, question, response)
        if noul >= relevant_threshold:
            decision = "relevant"
        elif noul < insufficient_threshold:
            decision = "not_relevant"
        else:
            decision = "insufficient_context"
    return {
        "decision": decision,
        "score": noul,
        "rationale": "",
        "evidence_quote": "",
        "confidence": None,
    }


class SystemOneNoulAdapter(_PerCommentAdapter):
    """Analyze comments through a direct Jev SystemOne ``noul`` route.

    One request per comment: ``{model, state, questions}``. The relevance answer
    is ``answers.relevance.noul``. The route's public bearer marker is a
    published non-secret value; any real credential is read only from the
    environment variable named by ``api_key_env`` and never logged or stored.
    """

    provider = SYSTEMONE_PROVIDER

    def __init__(
        self,
        config: SystemOneConfig,
        *,
        transport: JsonTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        api_key: str | None = None,
    ) -> None:
        if not config.endpoint_url:
            raise AdapterUnavailable("Jev SystemOne endpoint URL is required")
        super().__init__(
            endpoint_url=config.endpoint_url,
            model=config.model,
            api_key_env=None,  # resolved explicitly below; see ``_headers``
            timeout_seconds=config.timeout_seconds,
            retry=config.retry,
            transport=transport,
            sleep=sleep,
        )
        self.prompt_version = SYSTEMONE_PROMPT_VERSION
        self.relevant_threshold = config.relevant_threshold
        self.insufficient_threshold = config.insufficient_threshold
        self.questions = _systemone_questions(config.include_auxiliary_questions)
        if api_key is not None:
            self._api_key = api_key
        elif config.api_key_env:
            self._api_key = os.environ.get(config.api_key_env) or SYSTEMONE_PUBLIC_BEARER
        else:
            self._api_key = SYSTEMONE_PUBLIC_BEARER

    @classmethod
    def from_env(
        cls, *, transport: JsonTransport | None = None, environ: Mapping[str, str] | None = None
    ) -> SystemOneNoulAdapter:
        return cls(SystemOneConfig.from_env(environ), transport=transport)

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        headers: dict[str, str] = {}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return self.transport.post_json(self.endpoint_url, payload, headers, self.timeout_seconds)

    def _build_payload(
        self, video: VideoContext, comment: CommentInput, parent_text: str | None
    ) -> dict[str, Any]:
        return {
            "model": self.model,
            "state": _systemone_state(video, comment, parent_text),
            "questions": self.questions,
        }

    def _invoke_and_validate(
        self, video: VideoContext, comment: CommentInput, parent_text: str | None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        payload = self._build_payload(video, comment, parent_text)
        response = self._post(payload)
        try:
            decision = parse_systemone_response(
                response,
                relevant_threshold=self.relevant_threshold,
                insufficient_threshold=self.insufficient_threshold,
            )
        except ModelResponseError as exc:
            exc.raw_response = response
            raise
        return decision, response