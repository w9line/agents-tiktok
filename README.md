# agents-tiktok

Provenance-first research corpus for **agent-accessible** TikTok search.

> **Status: storage/API foundation plus bounded search-index discovery.** The
> `discover` command queries public search indexes and validates TikTok video
> URLs; it is not native TikTok search, does not verify video pages, and cannot
> promise complete or fresh coverage. Live smoke results and index errors are
> recorded in [docs/INDEX_DISCOVERY_SMOKE.md](docs/INDEX_DISCOVERY_SMOKE.md).
> No native live TikTok collector or comment collector is implemented.

## What exists today

| Area | State |
| --- | --- |
| SQLite schema with `collection_run`, `video`, `comment`, `evidence`, `finding` | implemented |
| Transactional batch ingest (all-or-nothing per batch) | implemented + tested |
| Deduplication on `(source, source_id)` / `(video_id, source_id)` | implemented + tested |
| Evidence rows with source URL, quote, locator, capture time | implemented + tested |
| Async-style jobs with bounded profiles (quick / wide / very_deep) | implemented + tested |
| HTTP API: jobs, results, evidence drill-down | implemented + tested |
| Search-index video discovery (Bing, DuckDuckGo) | implemented; bounded; live status/errors recorded |
| Native live TikTok collector | **not implemented** |
| MCP server, web UI, meaning graph, schedules | not implemented |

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

# discover indexed TikTok video URLs (no native TikTok search or completeness claim)
.venv/bin/python -m agents_tiktok discover "delivery app" --backend bing --limit 10
.venv/bin/python -m agents_tiktok discover "delivery app" \\
    --backend bing --backend duckduckgo --limit 10 --timeout 12

# serve the API (fixture-backed)
.venv/bin/python -m agents_tiktok --db data/corpus.sqlite3 serve \
    --port 8080 --fixture tests/fixtures/tiktok_search.json

curl -s -X POST localhost:8080/jobs -d '{"query":"delivery app","profile":"wide"}'
curl -s localhost:8080/jobs/1/results | jq .
```

## Tests

```bash
.venv/bin/python -m pytest -q
```

The suite is fully offline: no DNS, no network sockets to external hosts, the
API tests bind to `127.0.0.1:0`. Discovery tests inject response fixtures; they
do not replace or pretend to be live searches. `discover` emits `ok`, `empty`,
`partial`, or `unavailable` per report, includes HTTP status/reason/counts per
index, and exits 1 for total unavailability or 3 for partial results. The live
smoke is tracked separately in `docs/INDEX_DISCOVERY_SMOKE.md`.

## Provenance model

* Every ingested video and comment gets an `evidence` row recording the run
  that observed it, the source, the exact URL, the verbatim quote and a
  locator (`video:<id>` / `comment:<id>`).
* Derived statements live in `finding` and must cite at least one evidence id.
  `claim_type` keeps `confirmed`, `personal_report`, `hearsay` and `unknown`
  separate, so an unverified loophole claim can be stored without being
  laundered into a fact.
* Raw payloads are kept as JSON on the row, so a later re-parse does not
  depend on the original collector still existing.

## Layout

```
src/agents_tiktok/
  db.py          schema, connection, explicit transaction helper
  models.py      record dataclasses + content hashing
  repository.py  upserts, dedup, evidence, findings, ingest_batch
  sources.py     adapter protocol, bounded profiles, fixture transport
  discovery.py   configurable public-index backends + explicit error/status reports
  jobs.py        job execution and per-run reports
  api.py         stdlib HTTP API
  __main__.py    CLI
tests/           offline pytest suite + fixture payload
docs/            decisions and open gaps
```
