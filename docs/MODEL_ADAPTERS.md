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

## Jev SystemOne direct ``noul`` route

Set `COMMENT_ANALYSIS_PROVIDER=systemone` to use the direct Jev SystemOne client. The default endpoint is `https://opencode.ai/inference/systemone/v1/systemone`; override it with `SYSTEMONE_ENDPOINT_URL` (or `SYSTEMONE_URL`). The upstream request body uses `model: "jev-1.13-free"` by default, configurable via `SYSTEMONE_MODEL`. **Do not send the LiteLLM gateway alias `secret/jev-1.13-free` as the direct model name.** This adapter is separate from the `jev` provider's LiteLLM `/v1/decisions` API.

The direct request is `{ "model": "jev-1.13-free", "state": {...}, "questions": {"relevance": {"type": "noul", "instructions": "..."}} }`. `state` carries the research query, video description/transcript/OCR, comment and parent comment. The response is `{ "model": "jev-1.13-free", "answers": {"relevance": {"type": "noul", "noul": 0.45}}, "usage": {...} }`. The `noul` scalar is retained as the shared `score`, **not** `confidence` and **not a calibrated probability**. Configurable local decision thresholds default to relevant `>= 0.5`, not-relevant `< 0.4`, and `insufficient_context` in between; these are operational cutoffs, not calibrated thresholds. A null `noul` maps to the abstention `insufficient_context` with both score and confidence null. Malformed responses remain per-comment errors with raw payload preserved. The complete raw response is saved; usage, reasoning, and auxiliary scalar answers are not mistaken for relevance or confidence.

The published public route accepts `Authorization: Bearer public`; no real key is required. If a deployment uses a credential, put it in `SYSTEMONE_API_KEY` (or set `SYSTEMONE_API_KEY_ENV` to another environment-variable name). Credentials are neither logged nor stored. `SYSTEMONE_TIMEOUT_SECONDS` defaults to 60; retry attempts/backoff use `MODEL_RETRY_ATTEMPTS` (3) and `MODEL_RETRY_BACKOFF_SECONDS` (0.2). Set `SYSTEMONE_RELEVANT_THRESHOLD`, `SYSTEMONE_INSUFFICIENT_THRESHOLD`, and optionally `SYSTEMONE_AUX_QUESTIONS=true` to customize thresholds or request separately named self-confidence/ambiguity noul values. Auxiliary values are retained only in the raw response and never assigned to the confidence column.

## Jev via LiteLLM `/v1/decisions`

Jev uses LiteLLM's documented OpenAI-Decisions endpoint, **not** chat completions. Set `JEV_DECISIONS_URL` to the full `/v1/decisions` route, or set `LITELLM_BASE_URL` to a prefix ending in `/v1`; `JEV_TYPED_ENDPOINT_URL` remains accepted as a compatibility alias for `JEV_DECISIONS_URL`. Set `JEV_MODEL` to an alias configured in the gateway (default `jev`). Authentication uses `JEV_API_KEY_ENV` (default `LITELLM_API_KEY`); Jev can override the retry/timeout settings with `JEV_TIMEOUT_SECONDS`, while shared retry values remain as above. When neither URL nor base URL is configured, `JevTypedDecisionAdapter.from_env()` raises `AdapterUnavailable`.

Each comment is sent separately as the standard `{model, input, questions}` request. `input` is a user message with `input_text` containing the research query, video, comment and that comment's parent context; `questions` contains one `choice` question with values `relevant`, `not_relevant`, and `insufficient_context`. The adapter parses LiteLLM's `{model, answers, usage}` response by answer name and keeps the complete response. `confidence` is exposed only when the returned answer supplies a valid confidence in `[0, 1]`; it is never estimated from probabilities. The shared `score`, `rationale`, and `evidence_quote` remain unset/empty because `/v1/decisions` returns typed answers, not a free-form score/rationale/verbatim quote. A `refusal` answer maps to `insufficient_context`.

## Optional job-pipeline analysis

Analysis runs only when `COMMENT_ANALYSIS_PROVIDER` is explicitly set to `jev`, `systemone`, or `gigachat`. `jev` uses LiteLLM's `/v1/decisions` contract; `systemone` uses the direct Jev SystemOne `noul` contract described above; they are separate endpoints and model identifiers. Selecting a provider sends each collected comment and its available video/parent context to the configured endpoint; verify its data-handling policy and usage costs before enabling it. Credentials are read only from environment variables, never persisted with the annotation. The same job persists every collected comment first, then analyzes every unique comment for that run in bounded local chunks (`COMMENT_ANALYSIS_BATCH_SIZE`, default `20`, allowed `1..128`). The current Jev/SystemOne and GigaChat contracts issue **one model request per comment**; chunking bounds in-process work and keeps parent lookup across chunk boundaries, it does not turn them into a single remote batch request. The research query, video description/transcript/OCR, comment and available parent text are supplied to each decision. No embedding prefilter or score threshold drops records.

Each stored annotation is separate from the source corpus in `comment_analysis`, keyed to the run and comment, with the exact source `evidence` row ID, provider/model identifier, provider-specific prompt version (`comment-relevance-recall-v1` or `comment-relevance-noul-v1`), original normalized/raw input, raw response, decision, any provider-reported confidence, and per-comment error. For SystemOne, the raw `noul` scalar is stored in `score` and the raw payload; it is uncalibrated model output, never a calibrated probability or confidence. `source_evidence_id` points to the collected comment record; model-written rationale and quote are preserved as model output, not independently verified citations. `/jobs/<id>/results` and MCP `get_job_results` return every collected comment with its evidence IDs and zero or more annotations. A model configuration, transport, or response failure is recorded per comment and does not roll back collected videos/comments or change a successful collection status; `collection_run.meta.comment_analysis` reports `disabled`, `complete`, `partial`, or `failed`, counts, and bounded errors. With no provider selected, model requests are not made and metadata reports `disabled`.

The prompt is recall-first: it prefers `relevant` for plausible evidence and `insufficient_context` for ambiguous short mentions, reserving `not_relevant` for clearly unrelated comments. These are **advisory classifications only**: no comment is filtered from results or corpus based on any label. Scores are heuristic, not calibrated probabilities; Jev's confidence is preserved only when actually returned and is not calibration. Set `COMMENT_ANALYSIS_JOB_TIMEOUT_SECONDS` to a positive finite number to override the async job timeout; when analysis is opted in and it is unset, the runner uses a 30-minute deadline (otherwise 30 seconds). A deadline can leave some analysis incomplete, but source comments already committed remain stored.

This wiring does not establish classifier quality or live provider availability. The available pilot reported recall of 5/11 with five failed requests after prompt changes; that small result is a warning, not a quality claim. No Jev-vs-GigaChat comparison, calibration split, or untouched test-set evaluation has been completed. Keep all comments and human-review negatives until a fixed manually labeled evaluation justifies any threshold.

References: [LiteLLM `/v1/decisions` format](https://docs.litellm.ai/docs/decisions/openai_format) and [route overview](https://docs.litellm.ai/docs/decisions). Tests use fake JSON transports and make no external requests. A configured URL/alias is not proof of model availability; live availability requires a separate authorized request.

## Verification boundaries

Unit tests use fake JSON transports and fixtures; they make no external requests. A configured URL/alias is not proof of model availability. Before production use, make a minimal authorized request, verify the actual alias/typed endpoint and response contract, then compare both models on the same manually reviewed comment corpus. Preserve raw comments regardless of the model decision.
