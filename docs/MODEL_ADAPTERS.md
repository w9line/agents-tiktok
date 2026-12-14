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

## Jev via LiteLLM `/v1/decisions`

Jev uses LiteLLM's documented OpenAI-Decisions endpoint, **not** chat completions. Set `JEV_DECISIONS_URL` to the full `/v1/decisions` route, or set `LITELLM_BASE_URL` to a prefix ending in `/v1`; `JEV_TYPED_ENDPOINT_URL` remains accepted as a compatibility alias for `JEV_DECISIONS_URL`. Set `JEV_MODEL` to an alias configured in the gateway (default `jev`). Authentication uses `JEV_API_KEY_ENV` (default `LITELLM_API_KEY`); Jev can override the retry/timeout settings with `JEV_TIMEOUT_SECONDS`, while shared retry values remain as above. When neither URL nor base URL is configured, `JevTypedDecisionAdapter.from_env()` raises `AdapterUnavailable`.

Each comment is sent separately as the standard `{model, input, questions}` request. `input` is a user message with `input_text` containing the video, comment and that comment's parent context; `questions` contains one `choice` question with values `relevant`, `not_relevant`, and `insufficient_context`. The adapter parses LiteLLM's `{model, answers, usage}` response by answer name and keeps the complete response. `confidence` is exposed only when the returned answer supplies a valid confidence in `[0, 1]`; it is never estimated from probabilities. The shared `score`, `rationale`, and `evidence_quote` remain unset/empty because `/v1/decisions` returns typed answers, not a free-form score/rationale/verbatim quote. A `refusal` answer maps to `insufficient_context`.

References: [LiteLLM `/v1/decisions` format](https://docs.litellm.ai/docs/decisions/openai_format) and [route overview](https://docs.litellm.ai/docs/decisions). Tests use fake JSON transports and make no external requests. A configured URL/alias is not proof of model availability; live availability requires a separate authorized request.

## Verification boundaries

Unit tests use fake JSON transports and fixtures; they make no external requests. A configured URL/alias is not proof of model availability. Before production use, make a minimal authorized request, verify the actual alias/typed endpoint and response contract, then compare both models on the same manually reviewed comment corpus. Preserve raw comments regardless of the model decision.
