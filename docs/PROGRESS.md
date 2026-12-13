# Progress log

## 2026-12-13 — foundation

Done
- Repository created locally at `/home/w9line/agents-tiktok` (private GitHub
  remote **not** created: external GitHub was unreachable during this work, so
  remote visibility is unknown, not verified).
- `agents_tiktok` package: schema, models, repository, source adapter boundary,
  jobs, stdlib HTTP API, CLI.
- Offline test suite covering dedup, transactional rollback, evidence links,
  findings, job failure/partial policy, and the HTTP API.

Errors / blockers
- `/opt/data/workspace/agents-tiktok` did not exist; project lives in the
  home workspace instead.
- No `sqlite3` CLI on this host; inspection is done through Python and the API.
- No Docker daemon check beyond client reachability; container was not built
  in this stage.

Not done (explicitly)
- Live TikTok collection, MCP server, web UI, meaning graph, schedules,
  Jev/GigaChat model comparison.

## Next step

Read-only live collection spike against several queries, recording pages,
cursors, timing, errors and unavailable fields. Only after that: calibrate
profile limits and add a real collector behind the existing `Transport` seam.
