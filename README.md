# agents-tiktok

Provenance-first research corpus for **agent-accessible** TikTok search.

> **Status: bounded public comment collection plus bounded search-index discovery.** For
> a supplied TikTok video ID, `collect-video` can fetch comments/replies through
> unofficial public endpoints with bounded pages, stored raw payloads, parent
> IDs and cursor/error traces. The `discover` command queries public search
> indexes and validates TikTok video URLs; it is not native TikTok search, does
> not verify video pages, and cannot promise complete or fresh coverage. Live
> index smoke results and errors are recorded in
> [docs/INDEX_DISCOVERY_SMOKE.md](docs/INDEX_DISCOVERY_SMOKE.md). Search/serve/MCP
> remain fixture-backed; model adapters are separate and not wired into `run_job`
> (see [model configuration](docs/MODEL_ADAPTERS.md) and [open gaps](docs/OPEN_GAPS.md)).

## What exists today

| Area | State |
| --- | --- |
| SQLite schema with `collection_run`, `video`, `comment`, `evidence`, `finding` | implemented |
| Transactional batch ingest and deduplication | implemented + tested |
| Evidence rows with source URL, quote, locator, capture time | implemented + tested |
| Bounded job profiles (quick / wide / very_deep) and HTTP API | implemented + tested |
| Bounded live comment/reply collection for a supplied video ID | implemented; unofficial endpoints, incomplete coverage is possible |
| Search-index video discovery (Bing, DuckDuckGo) | implemented; bounded; failures/challenges reported explicitly |
| Native TikTok video search | **not implemented** |
| MCP stdio tools: search, job status/results, corpus, evidence | implemented + tested; fixture-backed and synchronous |
| Per-comment GigaChat and Jev decision adapters | implemented + adapter-tested; not wired into jobs |
| Browser UI and provenance/evidence graph | implemented; local evidence links only, see [UI notes](ui/README.md) |
| Docker image and isolated container checks | implemented; default API is fixture-backed; see [deployment](docs/DEPLOYMENT.md) |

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

# discover indexed TikTok video URLs (not native TikTok search or completeness)
.venv/bin/python -m agents_tiktok discover "delivery app" --backend bing --limit 10
.venv/bin/python -m agents_tiktok discover "delivery app" \
    --backend bing --backend duckduckgo --limit 10 --timeout 12

# serve the fixture-backed API
.venv/bin/python -m agents_tiktok --db data/corpus.sqlite3 serve \
    --port 8080 --fixture tests/fixtures/tiktok_search.json

curl -s -X POST localhost:8080/jobs -d '{"query":"delivery app","profile":"wide"}'
curl -s localhost:8080/jobs/1/results | jq .

# launch the MCP stdio server from a local fixture (for an MCP client)
.venv/bin/python -m agents_tiktok --db data/corpus.sqlite3 \
    mcp --fixture tests/fixtures/tiktok_search.json
```

The `collect-video` command fetches only the known video's comments and replies;
it does not perform discovery/search. It uses bounded profiles, request
timeouts and limited transient retries; the endpoint is unofficial and may
return incomplete data. Network traffic may use the explicitly configured
proxy or standard proxy environment.

The MCP server implements JSON-RPC 2.0 over newline-delimited stdio and exposes
`start_search`, `get_job_status`, `get_job_results`, `get_corpus`, and
`get_evidence`. `start_search` calls the fixture-backed job runner synchronously;
it does not enqueue background work. Search via `run`, HTTP `serve`, and MCP
still replay only a local fixture.

## Tests

```bash
NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost .venv/bin/python -m pytest -q
```

Automated tests use local fixtures and fake comment-endpoint and index-backend
responses; they do not make live TikTok requests. Discovery tests do not replace
or pretend to be live searches. `discover` emits `ok`, `empty`, `partial`, or
`unavailable` per report, includes HTTP status/reason/counts per index, and exits
1 for total unavailability or 3 for partial results. The live smoke is tracked
separately in `docs/INDEX_DISCOVERY_SMOKE.md`. API tests bind to `127.0.0.1:0`.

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
  discovery.py   configurable public-index backends + explicit error/status reports
  jobs.py        job execution and per-run reports
  api.py         stdlib HTTP API
  mcp_server.py  MCP stdio tools over the same local job/corpus layers
  model_adapters.py  per-comment GigaChat and explicit Jev typed adapters
  __main__.py    CLI
tests/           offline pytest suite + fixture payload
docs/            decisions, model adapters, deployment and open gaps
```

## Docker

For the isolated Docker build, offline container tests, and host deployment instructions, see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md). The default Compose host bind is loopback-only (`127.0.0.1:18080`); the image is fixture-backed and does not provide live TikTok collection.
