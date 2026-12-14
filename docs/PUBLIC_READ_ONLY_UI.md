# Public read-only UI

This is an anonymous reader/search surface over the existing SQLite corpus. It does **not** collect from TikTok. New collection remains an operator action through the private HTTP/MCP/schedule services; do not route those services to the public internet.

## Run locally

From the repository checkout (or an installation that includes the packaged UI assets):

```sh
python -m agents_tiktok --db /data/agents_tiktok.sqlite3 public-ui --host 127.0.0.1 --port 8001
```

The `--db` option belongs before the subcommand. The process opens the existing database with SQLite `mode=ro` and `PRAGMA query_only=ON`; it creates no schema and cannot write collection rows. The default bind is loopback. Put TLS and any public reverse proxy in front, and route **only** the public UI port to it. Keep the operator API (normally port 8080), MCP transport, and schedule controls on loopback/private networking. No route for `ai-information.xy3coc.ru` has been configured or published by this change.

The database may be updated by the private collector while this UI reads it. It is the operator's responsibility to expose only corpus content intended for public viewing.

## Exact public contract and caps

Allowed routes:

- `GET /` — static UI
- `GET /public.js` and `GET /public.css` — static assets
- `GET /api/public/health` — `{ "status": "ok" }`, no counts or internals
- `GET /api/public/search?q=<text>&limit=<n>` — local SQLite search only; `limit` defaults to 20 and must be 1–20

All other paths return 404. Every non-GET method (including POST, PUT, PATCH, DELETE, OPTIONS, and HEAD) returns 405. There is no generic API proxy, job submission/cancellation, schedule route, evidence/meta endpoint, external fetch, or arbitrary URL input.

Search constraints:

- `q` is required, 2–120 characters, and rejects control characters.
- Encoded query string is at most 512 characters; only one `q` and one `limit` parameter are accepted.
- At most 20 video results and at most 3 matching comment snippets per video.
- Descriptions are capped at 500 characters; comment snippets at 280 characters. Search scans only the first 10,000 characters of each description/comment and can miss matches later in a long field. The request-wide SQLite deadline is 2 seconds including shared-connection lock wait; lock contention yields a temporary 503 after at most 0.1 seconds waiting on SQLite.
- At most 60 search requests per minute per TCP peer IP (in-memory, per process); forwarded-IP headers are ignored. A reverse proxy therefore shares this application-level bucket; add an edge per-client limit if needed.
- HTTP handler concurrency is capped at 32; request queue is 16; socket timeout is 10 seconds.

The public DTO is explicitly constructed and contains only a sanitized description, publication time, match categories, up to three matching comment texts, and an optional URL. Author fields, source/internal IDs, evidence IDs, raw payloads, and run metadata are not queried for serialization. `@handles`, HTTP(S) links, email addresses, and recognizable international or conventionally formatted phone numbers inside text are redacted. Phone scrubbing intentionally avoids bare digit sequences and ordinary short numeric facts; unusual or unformatted phone numbers may not be recognized. A TikTok link is returned only for the userless `/video/<digits>` URL form; ordinary `@handle/video/<id>` URLs are omitted to avoid exposing account handles.

## Collection and deployment boundary

Search runs locally against SQLite. The app suppresses access logs, but a reverse proxy will normally see the GET query string; configure edge logs to omit query strings and do not enter private or sensitive text. The public UI may return no match even if TikTok currently has relevant videos and makes no completeness or freshness claim. Live collection, MCP, the admin API, and scheduled searches are separate operator functions and must remain loopback/private. This change only prepares the UI; it does not deploy it, configure DNS/TLS, or publish a route.
