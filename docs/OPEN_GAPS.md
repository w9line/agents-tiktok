# Open gaps

Ordered by what blocks the most value.

1. **Live collector reliability and coverage.** The Tokscrape `0.5.1` browser
   adapter is integrated and has been exercised against TikTok using public,
   unauthenticated search and comment requests. Retrieval is intermittent:
   empty API responses and connection closures have been observed. Keep these
   as explicit errors, retain successful partial results, and record pages,
   cursors, limits and timestamps. Do not promise complete search or comments.
2. **Collector hardening.** Tokscrape supplies search and top-level comment
   pagination; replies are not collected. Re-run bounded live smoke checks
   across distinct queries and verify the actual returned IDs/URLs/comments
   before making any coverage statement.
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
6. **MCP server.** Agents currently reach results over HTTP only.
7. **Web UI + meaning graph** with node→evidence drill-down.
8. **Schedules / daily reports.** `collection_run` already records timing and
   status, so scheduling can be added without schema change.
9. **Deployment.** Target host `192.168.0.51` (Docker). Container was not
   built or run in this stage; `192.168.0.50` is the LiteLLM endpoint and must
   not be used for app hosting.
10. **Private remote + push.** Not verified. Local history only.
