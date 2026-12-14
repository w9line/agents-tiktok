# Decisions

Recorded so later work does not re-litigate them silently.

## D1 — Live collection is explicit, bounded and attributable

The initial repository shipped only `FixtureTransport`; that remains the
offline deterministic transport. A separately implemented, opt-in
`TikTokBrowserAdapter` uses Tokscrape `0.5.1` for public browser-signed search
and top-level comments. Its dependency is optional. Every run records actual
page cursors, counts, limits and errors; neither successful bounded samples nor
search-engine/API results imply complete coverage.

## D2 — Evidence is a generic table, not columns on rows

`evidence(object_type, object_id, ...)` lets a finding cite a video, a comment,
or (later) an author or transcript span without schema churn. Uniqueness on
`(object_type, object_id, run_id)` makes re-running a job idempotent while
keeping per-run provenance (you can see *which* run observed a thing).

## D3 — Batches are the transaction unit

`Repository.ingest_batch` wraps a whole collector page in one
`BEGIN IMMEDIATE ... COMMIT`. A failure rolls the entire page back, so a
half-written page can never be queried. Job-level failure policy is separate:
already-committed pages stay, and the run is marked `partial` with the error
recorded. Both behaviours have tests.

## D4 — Content hashing excludes volatile fields

`VideoRecord.hash()` / `CommentRecord.hash()` cover meaningful fields only.
Like counts and fetch timestamps do not mark a record as changed, so
re-observation does not spam "updated" states; `like_count` is refreshed in
place on the unchanged path.

## D5 — Findings must cite evidence

`add_finding` rejects a finding without evidence ids and rejects unknown ids,
inside the same transaction as the `finding_evidence` insert. This makes
unsourced claims unrepresentable in the schema's normal use.

## D6 — Standard library only at runtime

`http.server` + `sqlite3` keep the deployment surface small (one container,
one volume). If the API outgrows it, the handler factory is isolated enough to
port to FastAPI without touching the repository layer.

## D7 — Search profiles are bounded, never "complete"

`quick` / `wide` / `very_deep` cap pages, page size and comments per video.
`job_report` returns an explicit `coverage_note` stating that counts are what
was stored, not proof of complete coverage.

## D8 — MCP is stdio and reflects the adapter's actual capabilities

The MCP server implements JSON-RPC 2.0 over newline-delimited stdio without
adding a runtime dependency. Its tools call the existing job, repository and
result layers. The MCP CLI requires an explicit `--live` or `--fixture` choice;
`--live` uses the bounded browser/search-index fallback and its proxy/Chromium
configuration. The selected adapter determines persisted run provenance and the
reported caveat; an unclassifiable injected adapter is `unknown`, never silently
fixture or live. Tool descriptions and responses must not imply complete corpus
coverage.

## D9 — Search-index discovery is a distinct, bounded fallback

`IndexDiscoveryAdapter` queries configurable public search-index backends (Bing,
DuckDuckGo, and Brave by default), at most one SERP per backend and no more than 20
canonical TikTok video URLs per query. It validates `@user/video/<id>` URLs,
unpacks known search-result redirect links without following TikTok redirects,
and deduplicates canonical URLs while retaining per-index provenance. A blocked or
unrecognized response is `unavailable`, never `empty`; multiple indexes with
partial availability produce `partial`. Any returned indexed video URLs make the
overall discovery/job status `partial`, even if each SERP parsed successfully,
because indexed hits are not verified TikTok pages and may be stale/incomplete.
Brave HTTP 429 is recorded as `rate_limited`; that provider is not retried, while
other configured backends/fallback adapters remain eligible. Search-index
discovery is not native TikTok search or evidence of complete/current coverage,
and a per-backend challenge (e.g. DuckDuckGo HTTP 202) is recorded as
`unavailable` — it is never surfaced as a live success.

## D10 — Discovery routing is bounded and provider-neutral

`DiscoveryAdapterRouter` accepts up to eight named adapters and defaults to one
retry per adapter (hard maximum five). It retries common transient network
exceptions and explicit no-data failures; invalid provider responses fall
through immediately. A search-index HTTP 429 is explicitly non-retryable for that
backend, preventing an immediate repeat request. A zero-result response is trusted only when it reports at
least one fetched page. Refusals (including a TikTok browser HTTP 403) are not
zero-result successes; they fail over immediately. Failures are retained as
ordered per-adapter attempts, including observed pages. Failed attempts with
unknown page counts report zero rather than guessing; successful fallback is
marked `partial` in the job and its failed-provider pages are included in run
coverage. The explicit `--live` CLI route builds browser-first and public
search-index-second adapters. Fixture, MCP and standalone discover routes are
not globally switched.

## D11 — Periodic searches are SQLite-backed collection schedules

A saved search stores its query, profile, cadence, next due time and exact
adapter provenance. Only one enabled schedule for a case-insensitive query,
profile, source kind and interval is permitted. Scheduled occurrences use an
atomic SQLite transaction and a unique occurrence key before entering the
existing bounded worker queue; missed times coalesce rather than backfilling a
burst. Limits are 50 saved searches, 60 seconds–30 days per interval, eight due
dispatches per scheduler poll, and the worker's existing queue, concurrency and
timeout bounds. Queue state and run history survive process restart. A queued
job can resume on restart; a job already running at abrupt process loss is not
reclaimed by the existing runner. Schedules only collect and report; no
notifications, posts or other external actions are attached.
