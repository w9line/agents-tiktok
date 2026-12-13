# Open gaps

Ordered by what blocks the most value.

1. **TikTok video search/discovery provider.** A bounded, provider-neutral
   failover/retry router is implemented, but no live TikTok search adapter is
   bundled, verified or claimed to work. The existing live adapter accepts a
   known numeric video ID and collects only comments and replies. A future
   search provider still needs a read-only spike, coverage observations and
   bounded pagination tests.
2. **Live comment endpoint stability and coverage.** The current public
   comment-list and reply-list routes were verified with a small live smoke
   test. They are unofficial and may change, rate-limit or return incomplete
   results; profiles cap pages, comment counts, reply threads and requests.
   Persisted cursors/errors describe observed coverage, not all TikTok comments.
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
