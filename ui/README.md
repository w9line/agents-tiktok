# Corpus register UI

A small, dependency-free frontend for the agents-tiktok HTTP API. It presents
stored collection runs, saved schedules and their run journal, task reports and
stored records, cited findings, and an interactive SVG graph. Graph links are
built from record IDs and evidence rows returned by the API; no topic similarity
or findings are invented by the UI.

## Run locally

Start the API in a separate terminal with an explicit source selection. A local
fixture is convenient for offline UI testing; use `--live` when the live adapter
and its optional dependencies are configured:

```sh
# one-time setup from the repository root
uv venv .venv
uv pip install -e '.[dev]' --python .venv/bin/python

.venv/bin/python -m agents_tiktok --db data/ui-demo.sqlite3 init
.venv/bin/python -m agents_tiktok --db data/ui-demo.sqlite3 serve \
  --port 8080 --fixture tests/fixtures/tiktok_search.json
```

Then from the repository root:

```sh
python3 ui/server.py --port 8000 --api http://127.0.0.1:8080
```

Open <http://127.0.0.1:8000/>. The UI server serves the static files and
proxies same-origin `/api/*` requests to the configured backend. This is a
local development bridge because the backend currently does not emit CORS
headers. In production, serve these static files behind a same-origin reverse
proxy that routes `/api/*` to the backend. Do not expose the development server
as a public production service.

## API contract used

The backend routes consumed by the interface are:

- `GET /health`
- `GET /jobs?limit=100`
- `GET /jobs/{id}` (run report plus asynchronous runner status)
- `DELETE /jobs/{id}` (cooperative cancel request)
- `GET /jobs/{id}/results`
- `GET /evidence/comment/{id}` (only to display citations actually recorded)
- `GET /findings`
- `POST /jobs` with `{ "query": string, "profile": "quick" | "wide" | "very_deep" }`
- `GET /schedules?limit=50`
- `POST /schedules` with `{ "query", "profile", "interval_seconds", "enabled" }`
- `POST /schedules/{id}/enabled` with `{ "enabled": boolean }`
- `POST /schedules/{id}/run` to enqueue a manual run
- `GET /schedules/{id}/history?limit=100`

A schedule interval is bounded to 60 seconds–30 days. The source and provenance
are selected by the configured API adapter and are never accepted from the
browser, so fixture data cannot be relabeled as live. The run journal links to
`GET /jobs/{id}` and `GET /jobs/{id}/results` to show the recorded report and stored records.

`POST /jobs` and `POST /schedules/{id}/run` respond immediately with a queued
job; the UI polls status and refreshes the journal on completion. Collection
results inherit the configured source adapter and its provenance caveat.

The frontend expects the existing result response shape (`videos[]`, each with
`id`, `source`, `url`, `comments[]` and `evidence_ids[]`); findings include
their `evidence[]`. If an endpoint fails, its panel displays the endpoint and
error. Empty responses are displayed as empty, never filled with sample
discoveries.

The graph view shows at most 120 nodes to keep dense runs legible; the complete
stored video/comment list remains in the results section. Edges are limited to
run/result membership, comment parent IDs, and returned evidence/finding
citations. A fixture-backed run is local test data, not a live TikTok result.
