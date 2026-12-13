# Model adapters

The model adapters analyze **one comment per model request**. Each request includes the video description, transcript and OCR when available, plus the parent comment (from the supplied comment sequence or `CommentInput.parent_text`). The result list preserves input order and contains an entry for every comment, including failed calls. Results retain the original video/comment payloads and the raw model response (including a final invalid output); collection storage remains responsible for preserving the raw source records independently of model outcomes.

## Shared result contract

Each successful decision has exactly these fields:

```json
{
  "decision": "relevant | not_relevant | insufficient_context",
  "score": 0.0,
  "rationale": "string",
  "evidence_quote": "string"
}
```

`score` can be `null`; otherwise it must be in `[0, 1]`. It is a model heuristic, **not** a calibrated probability. `insufficient_context` is an abstention. Invalid responses do not silently become negative labels: after bounded retries the per-comment result has `status: "error"`, a readable error, and its original input context.

## GigaChat through LiteLLM chat completions

Set `LITELLM_BASE_URL` to an OpenAI-compatible API prefix (e.g. one ending in `/v1`) or set `LITELLM_CHAT_COMPLETIONS_URL` to the full route. Set `GIGACHAT_MODEL` to an alias actually configured in that LiteLLM deployment. The API key is optional for gateways without auth; when needed, put it in the environment variable named by `LITELLM_API_KEY_ENV` (default: `LITELLM_API_KEY`). Do not put keys in source, config files, fixtures or git.

Optional settings: `LITELLM_TIMEOUT_SECONDS` (30), `MODEL_RETRY_ATTEMPTS` (3), `MODEL_RETRY_BACKOFF_SECONDS` (0.2). Only transient network errors, HTTP 429/5xx, and malformed/nonconforming model output are retried; other HTTP failures are surfaced immediately.

```python
from agents_tiktok.model_adapters import GigaChatAdapter, VideoContext, CommentInput

adapter = GigaChatAdapter.from_env()
results = adapter.analyze(
    VideoContext(video_id="video-id", description="...", transcript="...", ocr="..."),
    [CommentInput(comment_id="comment-id", text="...", raw={"source": "payload"})],
)
```

## Jev typed decision endpoint

Jev is intentionally **not** implemented as a chat model. Set `JEV_TYPED_ENDPOINT_URL` only when the deployment owner has supplied a working typed-decision endpoint. No default Jev endpoint, model alias, chat-completions fallback, or claim of availability is assumed. `JEV_DECISION_SCHEMA` (default `comment_relevance.v1`) identifies the deployment's typed schema, and optional `JEV_MODEL` selects an explicitly configured alias. Authentication uses the environment variable named by `JEV_API_KEY_ENV` (default `LITELLM_API_KEY`); Jev can override the retry/timeout settings with `JEV_TIMEOUT_SECONDS`, while shared retry values remain as above.

The configured endpoint must accept a JSON POST with `decision_schema`, the local `schema`, and `input` fields, and return a direct JSON object satisfying the shared result contract. This is an explicit integration contract for a deployment-specific endpoint, **not** a claim that standard LiteLLM exposes such a route. The endpoint URL and supported schema must be verified with the gateway operator before enabling it. If `JEV_TYPED_ENDPOINT_URL` is absent, `JevTypedDecisionAdapter.from_env()` raises `AdapterUnavailable` rather than pretending Jev is usable.

## Verification boundaries

Unit tests use fake JSON transports and fixtures; they make no external requests. A configured URL/alias is not proof of model availability. Before production use, make a minimal authorized request, verify the actual alias/typed endpoint and response contract, then compare both models on the same manually reviewed comment corpus. Preserve raw comments regardless of the model decision.
