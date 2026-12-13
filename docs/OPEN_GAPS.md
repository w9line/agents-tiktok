# Open gaps

Ordered by what blocks the most value.

1. **Live collection spike (blocking everything downstream).** External network
   access was unavailable. No request has been made to TikTok from this
   project. Required before any coverage statement: several queries, pages and
   cursors actually observed, timing, error rates, fields that came back
   empty, and whether an empty body was an HTTP-success shell (per the project
   skill, that is "no results", not proof of a signature requirement).
2. **Collector behind `Transport`.** The payload shape in `sources.py`
   (`{"videos": [{..., "comments": [...]}]}`) is this project's own
   normalised shape, *not* a documented TikTok response.
3. **Research API eligibility.** TikTok Research API access is restricted to
   approved research use. Whether this service qualifies is unresolved; do not
   assume it.
4. **Comment analysis pipeline.** Not started. Requirements already fixed:
   per-comment decisions with video + parent context, no lossy embedding
   prefilter, raw comments retained regardless of score, `insufficient_context`
   zone, threshold tuned on a separate calibration split and evaluated on an
   untouched test split.
5. **Jev vs GigaChat experiment.** Not run. Needs the real LiteLLM alias and
   the typed Jev endpoint discovered first; `/chat/completions` must not be
   assumed.
6. **MCP background jobs / live collector.** The stdio MCP server now exposes
   synchronous fixture-backed search, job status/results, corpus and evidence
   tools. `start_search` blocks while the current adapter runs; it does not
   enqueue a worker. There is still no live TikTok collector or asynchronous
   job queue.
7. **Web UI + meaning graph** with node→evidence drill-down.
8. **Schedules / daily reports.** `collection_run` already records timing and
   status, so scheduling can be added without schema change.
9. **Deployment.** Target host `192.168.0.51` (Docker). Container was not
   built or run in this stage; `192.168.0.50` is the LiteLLM endpoint and must
   not be used for app hosting.
10. **Private remote + push.** Not verified. Local history only.
