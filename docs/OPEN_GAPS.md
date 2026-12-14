# Open gaps

Ordered by what blocks the most value.

1. **Native TikTok discovery and overall coverage.** The bounded search-index
   fallback and optional live Tokscrape browser adapter are implemented, but
   indexed URLs are not native-search results and neither route guarantees
   completeness. The browser-first CLI `--live` route uses the discovery router
   and a public index fallback. TikTok HTTP 403 refusals are distinct from a
   valid empty response and cause immediate fallback; run metadata retains
   attempts/pages and a successful fallback is marked partial. Index challenges
   and malformed responses remain explicit failures, not zero-result success.
   See `INDEX_DISCOVERY_SMOKE.md`; recheck unique video IDs/URLs and comments
   across queries.
2. **Live comment endpoint stability and coverage.** Public comment/reply routes
   and Tokscrape top-level comment collection are unofficial and may change,
   rate-limit, or return incomplete data. Profiles cap pages and item counts;
   browser collection does not fetch replies. Persisted cursors/errors describe
   observed coverage, not all TikTok comments.
3. **Collector hardening.** Tokscrape `0.5.1` provides bounded search and
   top-level comment pagination. Continue bounded live smoke checks across
   distinct queries and verify actual IDs, URLs, and comments before making
   coverage claims.
4. **Research API eligibility.** TikTok Research API access is restricted to
   approved research use. Whether this service qualifies is unresolved; do not
   assume it.
5. **Job/model wiring and analysis validation.** Optional `COMMENT_ANALYSIS_PROVIDER=jev|systemone|gigachat` is wired through `run_job`: after each committed collection batch it sends all unique comments in bounded local chunks with video/query/available parent context and stores advisory per-comment outputs separately, linked to run evidence. No encoder prefilter or score threshold drops source records. Adapter/job behavior is covered by synthetic tests, and a direct synthetic Jev SystemOne inference was verified against the live `noul` route. The SystemOne scalar is stored as the model's uncalibrated score, never as calibrated probability/confidence. No fixed manually labeled corpus, threshold-calibration split, untouched test split or quality comparison has been completed.
6. **Jev vs GigaChat experiment.** Not run. The direct Jev SystemOne endpoint/model `jev-1.13-free` was live-verified with synthetic input; this does not establish classifier quality. The separate LiteLLM `/v1/decisions` path and its gateway alias remain unverified. The earlier pilot metrics were not a controlled comparison.
7. **Async MCP / job execution.** Async MCP and HTTP execution, persisted
   status/results, cancellation, bounded queue/concurrency and timeouts are
   implemented. MCP and HTTP jobs record selected adapter provenance; MCP has
   explicit live/fixture modes, while fixture HTTP mode remains fixture-backed.
   HTTP `serve --live` and MCP `mcp --live` use the configured live
   browser/index-fallback adapter. The pool is process-local, not a distributed
   queue; queued rows are picked up when the service starts, but a worker lost
   mid-run is not automatically resumed. A timed-out call may keep its bounded
   worker slot occupied until the adapter returns. Live comment collection is
   also available for a known video ID through the separate bounded CLI.
8. **UI evidence and browser verification.** The UI and explicit evidence
   graph are implemented. The graph only presents stored API relationships
   (run/result membership, parent comments, returned citations), and is capped
   at 120 nodes; it must not imply inferred semantic links. Current checks are
   fixture/API proxy tests, not browser end-to-end testing or live-data
   validation. Verify evidence drill-down and graph behavior in a real browser.
9. **Daily reports.** Saved periodic searches and a bounded MCP run-history
   report are implemented. The service stores schedules and next-run times in
   SQLite, coalesces missed intervals into one run after downtime, and links
   each occurrence to its collection run. Only the exact stored adapter
   provenance is allowed to dispatch; a differing adapter leaves the schedule
   pending and reports a mismatch. Automatic reports/notifications outside the
   MCP read tools are not implemented. Run-journal retention/pruning is also
   not implemented, so long-lived deployments should monitor SQLite file size.
10. **Docker deployment.** Local runtime/test images built successfully; the
   container suite passed in network-isolated containers. The image remains
   fixture-backed. No service has been deployed to or started on target host
   `192.168.0.51`; `192.168.0.50` is the LiteLLM endpoint and must not be used
   for app hosting.
11. **Private remote + push.** Not verified. Local history only.
