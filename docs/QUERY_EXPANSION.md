# Query expansion and search-term provenance

`--live` jobs expand the supplied seed into bounded Russian/English search
terms. The planner is deterministic and compositional: it keeps the original
subject, adds availability/API/unlimited/abuse-scheme/secret-API phrase forms,
and derives distinct literal hashtag forms. Arbitrary RU and EN subjects are
expanded only with modifiers in the seed's language; the topic itself is kept
verbatim because no general translation is assumed. Mixed-script or
language-unknown seeds stay literal. Query language metadata reports `mixed`
when both Cyrillic and Latin letters occur. A small, explicitly heuristic
alias maps common AI terms (`ИИ`, `нейросеть`, `AI`, `artificial intelligence`)
and the standalone `фри роутер…` / `free router(s)` shorthand to `ИИ` / `AI`.
AI token replacements remain heuristic, so a partially localized topic such as
`AI router` is labeled `mixed`, not falsely labeled Russian. The alias is
recorded as `heuristic_ai_alias` only on terms whose topic was actually
rewritten; other terms say `seed_preserved`. It is not a verified translation
or a factual claim.

## Budgets and routes

The profile-level `max_query_terms` ceiling includes both natural phrases and
hashtag terms:

| Profile | Maximum terms |
| --- | ---: |
| `quick` | 14 |
| `wide` | 24 |
| `very_deep` | 32 |

The job records omitted terms when a budget truncates expansion. The original
phrase uses the configured live route (browser first, then index fallback).
Expanded phrase terms use a search-index adapter when it explicitly supports
that route, avoiding a fresh browser session per variant; otherwise they use
the configured route. Literal hashtag terms go only to a literal-hashtag-capable
index adapter. The dedicated TikTok hashtag endpoint is **not used**. When no
literal hashtag route is configured, the term is marked `unavailable`; it is
not retried as a plain phrase. This keeps phrase and hashtag behavior distinct.

All query matches are deduplicated by `(source, source_id)` and comments by
source ID. The persisted run metadata contains `query_expansion.terms[]` with
the exact query text, kind, language, expansion rationale, adapter route,
source-level status, observed pages, errors, and backend/pagination metadata.
Each retained video and comment also carries `query_sources[]`, linking its
provenance to every term that returned it. While collecting, the job's
`query_expansion_progress` records completed/remaining terms, pages observed,
unique videos, the last term, and accumulated errors.

The search forms are research discovery only. Search-index results may be stale
or incomplete; browser/index success is not a completeness claim. References to
free access, unlimited use, abuse or hidden APIs remain unverified source claims.
The collector does not register accounts, invoke unofficial API schemes, or
attempt to validate a claim by using it.
