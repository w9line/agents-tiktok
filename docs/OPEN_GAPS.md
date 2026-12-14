# Open gaps

Ordered by what blocks the most value.

1. **TikTok video search/discovery.** Not implemented or claimed working. The
   live adapter accepts a known numeric video ID and collects only comments and
   replies. A future search collector needs its own read-only spike, coverage
   observations and bounded pagination tests.
2. **Live comment endpoint stability and coverage.** The source branch reports a
   small live smoke for the public comment-list and reply-list routes; it was
   not repeated during this integration. The routes are unofficial and may
   change, rate-limit or return incomplete results; profiles cap pages, comment
   counts, reply threads and requests. Persisted cursors/errors describe
   observed coverage, not all TikTok comments.
3. **Research API eligibility.** TikTok Research API access is restricted to
   approved research use. Whether this service qualifies is unresolved; do not
   assume it.
4. **Job/model wiring and analysis validation.** GigaChat and explicit Jev
   adapters now exist and have isolated fake-transport tests, but `run_job`
   does not invoke them or persist per-comment decisions. The required pipeline
   still needs per-comment decisions with video + parent context, no lossy
   embedding prefilter, raw comments retained regardless of score,
   `insufficient_context` abstention, threshold calibration on a separate split
   and evaluation on an untouched test split.
5. **Jev vs GigaChat experiment.** Not run. Needs the real LiteLLM alias and
   the typed Jev endpoint discovered first; `/chat/completions` must not be
   assumed.
6. **Live search and external job orchestration.** Async MCP and HTTP execution,
   persisted status/results, cancellation, bounded queue/concurrency and timeouts
   are implemented for the current fixture-backed adapter. This does not enable
   live keyword/video search: discovery remains unimplemented. A process-local
   worker pool is not a distributed queue; restart recovery of queued rows is
   supported when the service starts, but a worker lost mid-run is not
   automatically resumed. Live comment collection is available only through
   the separate bounded CLI for a known video ID.
7. **UI evidence and browser verification.** The UI and explicit evidence
   graph are implemented. The graph only presents stored API relationships
   (run/result membership, parent comments, returned citations), and is capped
   at 120 nodes; it must not imply inferred semantic links. Current checks are
   fixture/API proxy tests, not browser end-to-end testing or live-data
   validation. Verify evidence drill-down and graph behavior in a real browser.
8. **Schedules / daily reports.** `collection_run` already records timing and
   status, so scheduling can be added without schema change.
9. **Docker deployment.** Local runtime/test images built successfully; the
   container suite passed in network-isolated containers. The image remains
   fixture-backed. No service has been deployed to or started on target host
   `192.168.0.51`; `192.168.0.50` is the LiteLLM endpoint and must not be used
   for app hosting.
10. **Private remote + push.** Not verified. Local history only.
