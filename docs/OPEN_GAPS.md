# Open gaps

Ordered by what blocks the most value.

1. **Native TikTok search/comment collection (blocking downstream live work).**
   No native TikTok request has been made from this project. A separate bounded
   search-index fallback now exists; its three-query VPN smoke returned zero
   validated video URLs (Bing HTTP 200/no matching TikTok video links; DDG HTTP
   202 challenge on all three). See `INDEX_DISCOVERY_SMOKE.md`. Index discovery
   is not native TikTok search, and its empty/partial outcomes do not establish
   anything about TikTok's own search coverage.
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
6. **MCP server.** Agents currently reach results over HTTP only.
7. **Web UI + meaning graph** with node→evidence drill-down.
8. **Schedules / daily reports.** `collection_run` already records timing and
   status, so scheduling can be added without schema change.
9. **Deployment.** Target host `192.168.0.51` (Docker). Container was not
   built or run in this stage; `192.168.0.50` is the LiteLLM endpoint and must
   not be used for app hosting.
10. **Private remote + push.** Not verified. Local history only.
