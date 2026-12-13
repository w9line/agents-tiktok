# agents-tiktok

Provenance-first research corpus for **agent-accessible** TikTok search.

> **Status: bounded public comment collection is implemented.** For a supplied
> TikTok video ID, `collect-video` reads the public comment-list and reply-list
> endpoints, stores raw comment payloads and parent IDs, and records cursors,
> page counts and errors. Access is unofficial and can change or be unavailable;
> profiles are bounded and do not claim complete comment coverage. A bounded
> discovery-adapter router is implemented, but no live TikTok search provider is
> bundled or claimed to work.

## What exists today

| Area | State |
| --- | --- |
| SQLite schema with `collection_run`, `video`, `comment`, `evidence`, `finding` | implemented |
| Transactional batch ingest (all-or-nothing per batch) | implemented + tested |
| Deduplication on `(source, source_id)` / `(video_id, source_id)` | implemented + tested |
| Evidence rows with source URL, quote, locator, capture time | implemented + tested |
| Async-style jobs with bounded profiles (quick / wide / very_deep) | implemented + tested |
| HTTP API: jobs, results, evidence drill-down | implemented + tested |
| Bounded live comment/reply collection for a supplied video ID | implemented + live-smoke tested |
| Bounded failover/retries across injected discovery adapters | implemented + offline tested; no live provider bundled |
| TikTok video search/discovery provider | **not implemented** |
| MCP server, web UI, meaning graph, schedules | not implemented |

`DiscoveryAdapterRouter` wraps application-supplied adapters and can be passed
where a `SourceAdapter` is accepted (for example to `run_job` or the API's
adapter factory). It records attempts and fallback status; no real discovery
provider is bundled yet.

## Quick start

```bash
uv venv .venv
uv pip install -e '.[dev]' --python .venv/bin/python

# create the schema
.venv/bin/python -m agents_tiktok --db data/corpus.sqlite3 init

# run an offline job from the bundled fixture
.venv/bin/python -m agents_tiktok --db data/corpus.sqlite3 \
    run "delivery app" --profile wide --fixture tests/fixtures/tiktok_search.json

# inspect what was stored for that run
.venv/bin/python -m agents_tiktok --db data/corpus.sqlite3 status 1

# bounded live comments for a known video (no search is performed)
.venv/bin/python -m agents_tiktok --db data/corpus.sqlite3 collect-video 7106594312292453675 --profile quick

# optional route through an explicitly chosen HTTP(S) proxy; alternatively set
# TIKTOK_PROXY_URL in the environment. The command prints only job counts/status.
.venv/bin/python -m agents_tiktok --db data/corpus.sqlite3 collect-video 7106594312292453675 --profile wide --proxy http://127.0.0.1:10808

# inspect the stored run, including page cursors and errors (use run_id from output)
.venv/bin/python -m agents_tiktok --db data/corpus.sqlite3 status 2

# serve the fixture-backed API
.venv/bin/python -m agents_tiktok --db data/corpus.sqlite3 serve --port 8080 --fixture tests/fixtures/tiktok_search.json

curl -s -X POST localhost:8080/jobs -d '{"query":"delivery app","profile":"wide"}'
curl -s localhost:8080/jobs/1/results | jq .
```

The `collect-video` command fetches only the known video's comments and replies;
it does not perform discovery/search. Network traffic may use the explicitly
configured proxy or standard proxy environment. The collector uses bounded
profiles, in-memory cookies, request timeouts and limited transient retries.

## Tests

```bash
.venv/bin/python -m pytest -q
```

Unit/API tests are offline and use fixtures; the live check is a separate,
limited smoke test against one known public video. API tests bind to
`127.0.0.1:0`.

## Provenance model

* Every ingested video and comment gets an `evidence` row recording the run
  that observed it, the source, the exact URL, the verbatim quote and a
  locator (`video:<id>` / `comment:<id>`).
* Derived statements live in `finding` and must cite at least one evidence id.
  `claim_type` keeps `confirmed`, `personal_report`, `hearsay` and `unknown`
  separate, so an unverified loophole claim can be stored without being
  laundered into a fact.
* Raw payloads are kept as JSON on the row, so a later re-parse does not
  depend on the original collector still existing. Collection-run metadata
  stores safe cursor/page traces and errors, but not request secrets.

## Layout

```
src/agents_tiktok/
  db.py          schema, connection, explicit transaction helper
  models.py      record dataclasses + content hashing
  repository.py  upserts, dedup, evidence, findings, ingest_batch
  sources.py     fixture adapter + bounded TikTok comment/reply adapter
  discovery.py   bounded router for injected discovery adapters
  jobs.py        job execution and per-run reports
  api.py         stdlib HTTP API
  __main__.py    CLI
 tests/          offline pytest suite + fixture payload
 docs/           decisions and open gaps
```
