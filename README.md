# agents-tiktok

Provenance-first research corpus for **agent-accessible** TikTok search.

> **Status: storage, API and configurable model-analysis foundation.** Nothing in this repository has
> been run against live TikTok. There is no live collector, no signature
> bypass, and no claim that the bundled payload shape matches any current
> TikTok endpoint. Source collection remains fixture-backed; model adapters are
> separate and only contact explicitly configured LiteLLM endpoints
> (see [docs/MODEL_ADAPTERS.md](docs/MODEL_ADAPTERS.md)). Live collection is an
> explicit open task (see [docs/OPEN_GAPS.md](docs/OPEN_GAPS.md)).

## What exists today

| Area | State |
| --- | --- |
| SQLite schema with `collection_run`, `video`, `comment`, `evidence`, `finding` | implemented |
| Transactional batch ingest and deduplication | implemented + tested |
| Evidence rows with source URL, quote, locator, capture time | implemented + tested |
| Bounded job profiles (quick / wide / very_deep) and HTTP API | implemented + tested |
| MCP stdio tools: search, job status/results, corpus, evidence | implemented + tested; fixture-backed and synchronous |
| Per-comment GigaChat and Jev decision adapters | implemented + adapter-tested; not wired into jobs |
| Browser UI and provenance/evidence graph | implemented; local evidence links only, see [UI notes](ui/README.md) |
| Docker image and isolated container checks | implemented; fixture-only; see [deployment](docs/DEPLOYMENT.md) |
| Live TikTok collector | **not implemented** |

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

# serve the API (fixture-backed)
.venv/bin/python -m agents_tiktok --db data/corpus.sqlite3 serve \
    --port 8080 --fixture tests/fixtures/tiktok_search.json

curl -s -X POST localhost:8080/jobs -d '{"query":"delivery app","profile":"wide"}'
curl -s localhost:8080/jobs/1/results | jq .

# launch the MCP stdio server from a local fixture (for an MCP client)
.venv/bin/python -m agents_tiktok --db data/corpus.sqlite3 \
    mcp --fixture tests/fixtures/tiktok_search.json
```

The MCP server implements JSON-RPC 2.0 over newline-delimited stdio and exposes
`start_search`, `get_job_status`, `get_job_results`, `get_corpus`, and
`get_evidence`. `start_search` calls the existing job runner synchronously; it
does not enqueue background work. The CLI requires a local fixture and does
not access live TikTok. Results report stored coverage only.

## Tests

```bash
NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost .venv/bin/python -m pytest -q
```

The suite is fully offline: no DNS, no network sockets to external hosts, the
API tests bind to `127.0.0.1:0`.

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
