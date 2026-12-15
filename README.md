# agents-tiktok

Provenance-first research corpus for **agent-accessible** TikTok search.

> **Status: bounded public comment collection, search-index discovery, and an optional live browser collector.**
> A supplied TikTok video ID can use `collect-video` for bounded comment/reply
> collection; `discover` queries public search indexes but is not native TikTok
> search. The opt-in Tokscrape browser adapter performs public live search and
> top-level comment reads, but requests may fail intermittently. Empty/challenged
> responses and connection failures are recorded as errors, never successful
> zero-result searches. All sources are bounded samples, not complete coverage.
> The provider-neutral discovery router adds bounded retries/failover and attempt
> traces to the explicit `--live` path (browser first, then public search indexes).
> The MCP stdio CLI explicitly selects either `--live` or `--fixture`; live MCP
> uses the same browser/search-index fallback as other live CLI paths and persists
> adapter-derived provenance. Indexed URLs are clearly attributed and are not
> native TikTok search or verified video pages. See [model configuration](docs/MODEL_ADAPTERS.md),
> [index smoke](docs/INDEX_DISCOVERY_SMOKE.md), and [open gaps](docs/OPEN_GAPS.md).

## What exists today

| Area | State |
| --- | --- |
| SQLite schema with `collection_run`, `video`, `comment`, `evidence`, `finding` | implemented |
| Transactional batch ingest and deduplication | implemented + tested |
| Evidence rows with source URL, quote, locator, capture time | implemented + tested |
| Bounded job profiles (quick / wide / very_deep) and HTTP API | implemented + tested; requests enqueue background jobs |
| Bounded live comment/reply collection for a supplied video ID | implemented; unofficial endpoints, incomplete coverage is possible |
| Search-index video discovery (Bing, DuckDuckGo, Brave) | implemented; bounded; challenges/errors are unavailable, never success |
| Optional Tokscrape browser search and top-level comments | implemented; bounded live route with recorded errors/coverage |
| Provider-neutral discovery retries/failover and attempt tracing | implemented + offline tested; `--live` uses browser then search-index fallback |
| Bilingual phrase/hashtag query expansion with term provenance and profile budgets | implemented for `--live`; unsupported hashtag routes stay explicit |
| MCP stdio tools: async start, job status/cancel/results, corpus, evidence | implemented + tested; explicit `--live` or `--fixture`; adapter-derived provenance |
| Saved periodic searches with SQLite next-run state, deduplicated dispatch and run journal | implemented + tested; MCP create/list/toggle/run/history; adapter-bound |
| Direct Jev SystemOne `noul`, LiteLLM Jev decisions, and GigaChat adapters | implemented; fake-transport/job tested; direct SystemOne synthetic inference verified live |
| Browser UI and provenance/evidence graph | implemented; local evidence links only, see [UI notes](ui/README.md) |
| Anonymous public read-only corpus UI | implemented; GET-only sanitized SQLite search, see [public UI safety notes](docs/PUBLIC_READ_ONLY_UI.md) |
| Docker image and isolated container checks | implemented; default API is fixture-backed; see [deployment](docs/DEPLOYMENT.md) |

`DiscoveryAdapterRouter` wraps source adapters: for the standard `--live` CLI
route it tries the live browser first and then the Bing/DuckDuckGo/Brave search-index
adapter if the browser is refused or returns an unusable response. It records
bounded retry/fallback attempts and page counts. Any indexed video hits are marked
`partial`, even when every index request succeeds, because search results may be
stale or incomplete and the video pages are not checked. The route retains its
own index source and raw title/snippet; it does not invent comments or replace failed browser data.
Fixture jobs and standalone `discover` remain unexpanded; live MCP/HTTP jobs use
the same wrapped live route. Live jobs expand into bilingual phrase and hashtag
terms under profile budgets; every term/result is source-linked and unsupported
hashtag routing is not converted into a phrase query. See [query expansion and
provenance](docs/QUERY_EXPANSION.md).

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
# Any returned index hits are reported as partial and remain unverified.
.venv/bin/python -m agents_tiktok discover "AI router" --backend brave --limit 5 --timeout 12
.venv/bin/python -m agents_tiktok discover "delivery app" \
    --backend bing --backend duckduckgo --backend brave --limit 10 --timeout 12

# serve the fixture-backed API (or replace --fixture with --live)
.venv/bin/python -m agents_tiktok --db data/corpus.sqlite3 serve \
    --port 8080 --fixture tests/fixtures/tiktok_search.json

# enqueue fixture-backed job; returns immediately with job_id/status
curl -s -X POST localhost:8080/jobs -d '{"query":"delivery app","profile":"wide"}'
# poll the returned job_id (for example 1) until job.terminal is true
curl -s localhost:8080/jobs/1 | jq .job
curl -s localhost:8080/jobs/1/results | jq .
# request cooperative cancellation while it is queued or running
curl -s -X DELETE localhost:8080/jobs/1

# launch the MCP stdio server from a local fixture (for an MCP client)
.venv/bin/python -m agents_tiktok --db data/corpus.sqlite3 \
    mcp --fixture tests/fixtures/tiktok_search.json
# opt into live browser search with the public search-index fallback
.venv/bin/python -m agents_tiktok --db data/corpus.sqlite3 mcp --live \
    --proxy http://127.0.0.1:3128 --chromium /usr/bin/chromium \
    --profile-dir ~/.cache/agents-tiktok/browser-profile
```

The `collect-video` command fetches only the known video's comments and replies;
it does not perform discovery/search. It uses bounded profiles, request
timeouts and limited transient retries; the endpoint is unofficial and may
return incomplete data. Network traffic may use the explicitly configured
proxy or standard proxy environment.

The MCP server implements JSON-RPC 2.0 over newline-delimited stdio and exposes
`start_search`, `get_job_status`, `cancel_job`, `get_job_results`, `get_corpus`,
`get_evidence`, and saved-periodic-search tools (`create_scheduled_search`,
`list_scheduled_searches`, `toggle_scheduled_search`, `run_scheduled_search`,
`get_scheduled_search_history`). Schedules run through the same bounded async
worker and configured `--live` or `--fixture` adapter; the source and adapter
provenance are persisted with each schedule and run. The first automatic run is
one interval after creation or re-enabling; minimum interval is 60 seconds,
maximum interval is 30 days, and no more than 50 schedules may be stored. Only
one active schedule for the same case-insensitive query, profile, source kind,
and interval is allowed. At most eight due schedules are queued per scheduler
poll, and the worker's existing concurrency, queue, submitter and job-timeout
limits still apply. If the service was down across multiple intervals, the
missed times coalesce into one run; queued jobs survive restart and the unique
occurrence journal prevents duplicate enqueue. A hard-stop during a running job
is not recovered by the existing worker. A schedule whose stored adapter
provenance differs from the currently configured adapter is not dispatched.
`run_scheduled_search` queues one immediate collection without changing cadence.
`start_search` and `run_scheduled_search` return a `job_id` immediately; poll
`get_job_status`, inspect data with `get_job_results`, and cancel through
`cancel_job` if needed. These tools only collect and report; they do not post,
message, or perform other external actions. Results remain bounded observations,
not complete coverage. The run journal is retained indefinitely for now; no
history-pruning policy is implemented.
The selected adapter determines the persisted run source and caveat; an unknown
injected adapter is marked unknown, never silently as fixture. HTTP `POST /jobs`
also enqueues work; `GET /jobs/<id>` reports lifecycle/status and
`DELETE /jobs/<id>` requests cooperative cancellation. HTTP `serve --live` can
use the same async runner with the bounded browser-first/index-fallback adapter.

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

# the HTTP API can also enqueue the bounded live browser/index-fallback adapter
.venv/bin/python -m agents_tiktok --db data/live.sqlite3 serve --port 8080 \
    --live
```

`--proxy`, `--chromium`, `--videos`, `--comments` and `--profile-dir` can also
be passed directly. The browser profile is a dedicated anonymous profile at
`~/.cache/agents-tiktok/browser-profile` by default; `TIKTOK_PROFILE_DIR` can
change it. It persists public TikTok cookies/device state to improve repeat
retrieval. Never point it at a signed-in browser profile or add its contents to
source control. The collector performs public, read-only search and top-level
comment reads, with no account, posting, or engagement actions. `quick`, `wide`,
and `very_deep` cap pages, item counts and comments; command-line caps can reduce
but never exceed the selected profile. Tokscrape requests 12 search entries per
API page and up to 50 comments per comment page, then the adapter enforces its
configured item limits. Replies are not collected.

The run record stores endpoint page cursors, `has_more`, returned item counts,
request timings, limits and errors. Video rows retain the returned URL, caption,
ID, normalized comments and raw public payload. Transient empty API responses,
nonzero API status codes and connection failures are errors; partial records are
retained with a `partial` run status. A successful response with no matching
videos is distinct from a failed response. In `--live`, an HTTP 403/CAPTCHA or
unusable browser response fails over to the public indexes; that result is
source-attributed, contains no invented comments, and the run is `partial`.
Indexing is neither native TikTok search nor page verification; no completeness
is implied.

### Tokscrape attribution and license

The optional adapter depends on [Antoine Paix's Tokscrape](https://github.com/AntoinePaix/tokscrape)
`0.5.1`, which is MIT-licensed. Tokscrape is installed as a pinned third-party
dependency; its source is not copied or vendored here. See the upstream
[MIT license](https://github.com/AntoinePaix/tokscrape/blob/v0.5.1/LICENSE).
The in-process worker pool defaults to 2 concurrent
jobs, 32 queued jobs, a 30-second per-job deadline, and 16 active jobs per
submitter when supplied. If a source blocks past its deadline, the job is
reported failed and its bounded worker slot remains occupied until that call
returns; Python cannot forcibly terminate a running thread. Cancellation is
observed at adapter/batch boundaries and already committed corpus data remains.

Async lifecycle support does not itself make search live: the MCP source is
selected explicitly and each run records the selected adapter provenance. The
fixture HTTP mode uses local data; when `serve --live` is selected, the
background job uses the configured live browser/index fallback; its result is
still bounded and may be partial/unavailable, never a completeness claim.

## Optional local OCR

`ocr-local` extracts timestamped on-screen text from an existing local video; it does not fetch URLs or call TikTok. Install the project and run:

```bash
uv pip install -e . --python .venv/bin/python
.venv/bin/ocr-local ./media/video.mp4 --frames 8 --lang rus
```

The frame count is capped at 32 (default 8), input at 256 MiB, and duration at 15 minutes. `ffmpeg`, `ffprobe`, and an installed local Tesseract engine are required. The default language is English; choose installed Tesseract language data with `--lang` (for example `rus` or `eng+rus`). JSON output includes a UTC generation timestamp, backend, sampled frame timestamps/text and any per-frame errors; fatal errors are JSON on stderr. FFmpeg input protocols are restricted to local-file/data protocols, including for playlist inputs.

## Optional local speech-to-text

`transcribe-local` processes only a caller-supplied local audio/video file. It requires `--model-path` to point to an existing local faster-whisper model directory; model names are not resolved, model weights are never downloaded, and TikTok URLs are not fetched. Install the optional backend and provide the path to a model already present on disk:

```bash
uv pip install -e '.[stt]' --python .venv/bin/python
.venv/bin/python -m agents_tiktok transcribe-local ./media/video.mp4 \
    --model-path /path/to/existing/faster-whisper-model
```

The local input is capped at 256 MiB and 15 minutes by default. `ffprobe` and `ffmpeg` must be available locally to inspect and extract audio. The command emits one JSON result with a UTC generation timestamp and timestamped segments; missing model/backend and extraction errors go to stderr as JSON. A successful fake-backend test validates the extraction and output contract only; actual speech inference is not covered by the offline suite.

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
  discovery.py   public search-index adapters/statuses; re-exports bounded router API
  discovery_router.py  provider-neutral bounded retry/failover and attempt tracing
  jobs.py        job execution, cancellation checkpoints and per-run reports
  async_runner.py bounded in-process queue, workers, status and cancellation
  api.py         threaded stdlib HTTP API
  mcp_server.py  MCP stdio tools over the same local job/corpus layers
  model_adapters.py  per-comment GigaChat and explicit Jev typed adapters
  __main__.py    CLI
tests/           offline pytest suite + fixture payload
docs/            decisions, model adapters, deployment and open gaps
```

## Docker

For the isolated Docker build, offline container tests, and host deployment instructions, see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md). The default Compose host bind is loopback-only (`127.0.0.1:18080`); the image is fixture-backed and does not provide live TikTok collection.
