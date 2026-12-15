# MCP research-result citations

MCP results omit explicit author fields and raw collector/model payloads; source URLs are retained for citations and may contain a public TikTok handle.

## `get_job_results`

The response contains the backward-compatible top-level `run_id`, a compact `run`, a `collection` summary and `videos`. The collection summary includes `run_id`, query/profile, source, status, adapter provenance, fetched-page and evidence counts, plus the non-completeness caveat. Each video has the stored database `id`, source ID, TikTok URL, collection status, provenance, evidence IDs and citations. Each comment has its stored ID, source comment ID, optional parent source ID, verbatim `quote` and backward-compatible `text` (both carry the same stored comment text), evidence IDs, citations and any safe analysis annotations.

A citation contains `evidence_id`, object/run IDs, source, source URL, an exact stored quote when safe, locator, capture time, collection status and the producing run's provenance. Imported index-candidate citations omit quotes so snippets cannot be mistaken for observed TikTok content. `verification_status` distinguishes index-only observations from captured source text; a captured comment's words are not independent verification of its claim. Model annotations carry `model_output_not_independently_verified`.

When a video has imported index-candidate metadata, its description is always withheld, its video-level citations are marked unverified and carry no quote, and its provenance is reported as an index candidate even if the observation list is malformed. Only up to five well-formed observations are exposed under `unverified_index_observations`: bounded scalar title/snippet/query values, a credential-free HTTPS result URL, the TikTok candidate URL and related index evidence IDs. These snippets are never promoted to descriptions or observed-TikTok citation quotes.

## Other read tools

`get_corpus` returns matching comments with video/comment IDs, exact `quote` and backward-compatible `text` fields plus up to five provenance-bearing citations. Derived findings retain their `claim_type` and include citation objects with verification status. `get_evidence` adds the linked video/comment identifiers and up to 20 newest citations; `evidence_truncated` signals when more exist. `get_job_status` keeps its job lifecycle and coverage fields but returns only an allowlisted, sanitized job snapshot and compact run summary.

The result format reports stored observations only. Collection status and page counts do not imply complete TikTok or comment coverage. Index snippets and user/model claims remain unverified unless independently checked.
