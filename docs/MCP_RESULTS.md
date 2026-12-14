# MCP research-result citations

MCP results omit explicit author fields and raw collector/model payloads; source URLs are retained for citations and may contain a public TikTok handle.

## `get_job_results`

The response contains the backward-compatible top-level `run_id`, a compact `run`, a `collection` summary and `videos`. The collection summary includes `run_id`, query/profile, source, status, adapter provenance, fetched-page and evidence counts, plus the non-completeness caveat. Each video has the stored database `id`, source ID, TikTok URL, collection status, provenance, evidence IDs and citations. Each comment has its stored ID, source comment ID, optional parent source ID, verbatim `quote`, evidence IDs, citations and any safe analysis annotations.

A citation contains `evidence_id`, object/run IDs, source, source URL, exact stored quote, locator, capture time, collection status and the producing run's provenance. `verification_status` distinguishes index-only observations from captured source text; a captured comment's words are not independent verification of its claim. Model annotations carry `model_output_not_independently_verified`.

When a video came from an imported web-index candidate, `description` is withheld and `unverified_index_observations` carries only the index title/snippet, search query, retrieval source, result URL, TikTok candidate URL and related evidence IDs. It is explicitly marked `unverified_search_index_excerpt`; it is not represented as a verified TikTok caption or content observation.

## Other read tools

`get_corpus` returns matching comments with video/comment IDs, exact quote and up to five provenance-bearing citations. Derived findings retain their `claim_type` and include citation objects with verification status. `get_evidence` adds the linked video/comment identifiers and up to 20 newest citations; `evidence_truncated` signals when more exist. `get_job_status` keeps its job lifecycle and coverage fields but returns only a compact run summary rather than the collector's full metadata.

The result format reports stored observations only. Collection status and page counts do not imply complete TikTok or comment coverage. Index snippets and user/model claims remain unverified unless independently checked.
