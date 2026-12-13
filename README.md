# agents-tiktok

Provenance-first research corpus for **agent-accessible** TikTok search.

> **Status: fixture-backed foundation plus an optional live browser collector.**
> Live retrieval was exercised with unauthenticated headless Chromium through a
> configured proxy, but TikTok responses are intermittent. A failed/empty API
> response is recorded as an error (never a successful empty search). Collected
> results are bounded samples, not complete coverage.

## What exists today

| Area | State |
| --- | --- |
| SQLite schema with `collection_run`, `video`, `comment`, `evidence`, `finding` | implemented |
| Transactional batch ingest (all-or-nothing per batch) | implemented + tested |
| Deduplication on `(source, source_id)` / `(video_id, source_id)` | implemented + tested |
| Evidence rows with source URL, quote, locator, capture time | implemented + tested |
| Async-style jobs with bounded profiles (quick / wide / very_deep) | implemented + tested |
| HTTP API: jobs, results, evidence drill-down | implemented + tested |
| Live TikTok collector | optional Tokscrape browser adapter; search/comment samples and failures recorded |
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

# serve the API (fixture-backed)
.venv/bin/python -m agents_tiktok --db data/corpus.sqlite3 serve \
    --port 8080 --fixture tests/fixtures/tiktok_search.json

curl -s -X POST localhost:8080/jobs -d '{"query":"delivery app","profile":"wide"}'
curl -s localhost:8080/jobs/1/results | jq .
```

## Live browser collection

Install the opt-in live dependencies (Tokscrape `0.5.1` and its Patchright
browser extra; the base install and tests remain offline):

```bash
uv pip install -e '.[dev,live]' --python .venv/bin/python

# Optional; set an approved proxy and a host Chromium executable if needed.
export TIKTOK_PROXY=http://127.0.0.1:10808
export TIKTOK_CHROMIUM_PATH=/run/current-system/sw/bin/chromium

.venv/bin/python -m agents_tiktok --db data/live.sqlite3 run \
    "AI router" --live --profile quick --videos 3 --comments 3
```

`--proxy`, `--chromium`, `--videos`, `--comments` and `--profile-dir` can also
be passed directly. The browser profile is a dedicated anonymous profile at
`~/.cache/agents-tiktok/browser-profile` by default; `TIKTOK_PROFILE_DIR` can
change it. It persists public TikTok cookies/device state to improve repeat
retrieval. Never point it at a signed-in browser profile or add its contents to
source control. The collector performs public, read-only search and top-level
comment reads, with no account, posting, or engagement actions. `quick`, `wide`, and `very_deep` cap pages, item counts and
comments; command-line caps can reduce but never exceed the selected profile.
Tokscrape requests 12 search entries per API page and up to 50 comments per
comment page, then the adapter enforces its configured item limits. Replies
are not collected.

The run record stores endpoint page cursors, `has_more`, returned item counts,
request timings, limits and errors. Video rows retain the returned URL,
caption, ID, normalized comments and raw public payload. Transient empty API
responses, nonzero API status codes and connection failures are errors; partial
records are retained with a `partial` run status. A successful response with
no matching videos is distinct from a failed response. No coverage
completeness is implied.

### Tokscrape attribution and license

The optional adapter depends on [Antoine Paix's Tokscrape](https://github.com/AntoinePaix/tokscrape)
`0.5.1`, which is MIT-licensed. Tokscrape is installed as a pinned third-party
dependency; its source is not copied or vendored here. See the upstream
[MIT license](https://github.com/AntoinePaix/tokscrape/blob/v0.5.1/LICENSE).

## Tests

```bash
.venv/bin/python -m pytest -q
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
  __main__.py    CLI
tests/           offline pytest suite + fixture payload
docs/            decisions and open gaps
```
