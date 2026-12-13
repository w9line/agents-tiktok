# UI design notes (branch `feature/ui`)

## Concept

**Evidence ledger.** The corpus is a set of observations, each pinned to a run, a source and a URL.
The UI borrows the grammar of an archive register rather than a SaaS dashboard: a hairline table,
tabular figures, and a meaning graph where every node is the thing that was actually stored and
every edge is a citation that exists in `evidence` / `finding_evidence`.

Idea: *nothing on the screen is invented; if it is not in the database, it is drawn as absent.*

## System

| Role | Value | Note |
| --- | --- | --- |
| ground | `#f7f6f2` | warm paper, still not the cream/terracotta editorial default |
| ink | `#14140f` | body and display |
| muted | `#5f5e56` | passes AA (~5.6:1) on ground |
| line | `rgba(20,20,15,.14)` | hairlines |
| accent | `#c2410c` | rust signal: findings, focus, active node |
| void | `#14140f` | graph canvas ground (inverted plate) |

Type: **IBM Plex Mono** for data, labels, URLs, counts (tabular figures); **IBM Plex Sans** for prose
and display. Both ship Cyrillic, which the fixture and real comments need. Served from Google Fonts
with a monospace system stack as fallback; the layout does not depend on the webfont arriving.

Grid: 12 columns, 24 px gutter, max 1440 px. Section rhythm alternates a full-bleed band (graph,
tasks) with an inset register table.

Shape: one radius, 2 px. No shadows; depth comes from the line weight.

Motion: "settle like paper". Short 120-200 ms eases, no scroll-jacking, no loaders. Graph edges
draw in once on data change, nodes settle with a small lerp spring. `prefers-reduced-motion`
turns the lerp off and renders final positions in one frame.

## Composition

```
HEADER   agents-tiktok / corpus register            [API: 127.0.0.1:8080] [health dot]
BAND 01  RUNS     table: #id  query  profile  status  started  pages  evidence   (click → task)
BAND 02  TASK     selected run: coverage note, counters, error/partial banner
                  [launch a job: query + profile]  -> POST /jobs
BAND 03  GRAPH    full-bleed dark plate.   run → video → comment / run → finding → evidence
                  legend + claim-type filter + "hide isolated" toggle
BAND 04  RESULTS  videos with their comments, evidence id per row, source URL out
BAND 05  FINDINGS claim_type badge, statement, cited evidence
FOOTER            what this UI does not claim
```

Each empty state names the endpoint that returned nothing; each error state names the endpoint and
the status code. No placeholder rows, no skeleton that resolves to fake content.

## Graph edges (all sourced from the API)

| Edge | Exists when |
| --- | --- |
| run → video | `GET /jobs/<id>/results` lists the video |
| video → comment | comment row carries `video_id` |
| comment → comment | comment has `parent_source_id` matching a sibling `source_id` |
| finding → run | `finding.run_id` |
| finding → evidence | `finding.evidence` rows |
| evidence → object | evidence `object_type`/`object_id`; drawn only if the object is on screen |

No edge is synthesised from similarity, keywords or embeddings. The run node is context and is
labelled as such.
