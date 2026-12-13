# Decisions

Recorded so later work does not re-litigate them silently.

## D1 — No live access is claimed

The project started while external GitHub and TikTok access were unavailable.
Rather than invent observed behaviour, the collector boundary is a `Transport`
callable. `FixtureTransport` (local JSON) is the only implementation. Any
future live collector plugs in there and must record real pages, cursors,
errors and unavailable fields before any coverage claim is made.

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
result layers. The bundled CLI requires a local fixture; `start_search` runs
synchronously because there is no queue or live collector. Tool descriptions
and responses must not imply live TikTok access, background execution or
complete corpus coverage.

## D9 — Search-index discovery is a distinct, bounded fallback

`IndexDiscoveryAdapter` queries configurable public search-index backends (Bing
and DuckDuckGo by default), at most one SERP per backend and no more than 20
canonical TikTok video URLs per query. It validates `@user/video/<id>` URLs,
unpacks known search-result redirect links without following TikTok redirects,
and deduplicates canonical URLs while retaining index provenance. A blocked or
unrecognized response is `unavailable`, never `empty`; multiple indexes with
partial availability produce `partial`. Search-index discovery is not native
TikTok search, video-page verification, or evidence of complete/current
coverage, and a per-backend challenge (e.g. DuckDuckGo HTTP 202) is recorded as
`unavailable` — it is never surfaced as a live success.
