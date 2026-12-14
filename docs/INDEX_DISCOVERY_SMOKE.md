# Search-index discovery live smoke

**Observed:** 2026-12-13 22:55 UTC, using the configured VPN proxy at
`http://127.0.0.1:10808`. TLS certificate verification remained enabled. The
three-query run explicitly selected `/etc/ssl/certs/ca-certificates.crt`, since
this Python build's default CA file path was absent; after adding the adapter's
system-bundle fallback, a repeat `Minecraft` query without `SSL_CERT_FILE` set
returned the same zero-result/partial outcome.

Configuration: built-in `bing` and `duckduckgo` backends, one SERP request per
backend/query, maximum 5 canonical video URLs, 12-second per-request timeout.
The counts below are validated TikTok video URLs returned by the adapter, not
the search engine's claimed total hits.

| Query | Overall | Bing | DuckDuckGo | Validated unique videos |
| --- | --- | --- | --- | ---: |
| `Minecraft` | partial | HTTP 200, empty (`no_matching_video_urls`), 2,850 ms | HTTP 202, unavailable (`search_engine_challenge`), 1,608 ms | 0 |
| `OpenRouter AI` | partial | HTTP 200, empty (`no_matching_video_urls`), 5,747 ms | HTTP 202, unavailable (`search_engine_challenge`), 857 ms | 0 |
| `site:tiktok.com/@/video/ "Russian language"` | partial | HTTP 200, empty (`no_matching_video_urls`), 2,023 ms | HTTP 202, unavailable (`search_engine_challenge`), 1,444 ms | 0 |

Totals: **6 backend requests**, **3 successfully parsed Bing SERPs**, **3 DDG
challenges**, **0 validated video URLs**. Each query returned `partial`: one
index returned a parseable page with no matching video URLs and the other was
unavailable. This is not evidence that TikTok's native search has no results,
and it does not establish index coverage, freshness, or completeness.

The first Python live attempt failed TLS validation because the interpreter's
configured default CA file did not exist (`CERTIFICATE_VERIFY_FAILED`). The
adapter now falls back to the existing system CA bundle when no explicit
`SSL_CERT_FILE` is set; the final smoke succeeded with normal TLS validation.
No verification bypass, static result, or fixture was used in the live run.

## Brave integration smoke

**Observed:** 2026-12-14 03:15 UTC. The integrated CLI ran one Brave request for
`AI router` through the configured VPN proxy, with a 12-second request timeout
and a maximum of 3 canonical URLs. Brave returned HTTP 429; the adapter reported
`unavailable` with reason `rate_limited`, zero results, and CLI exit code 1. This
is not a zero-result search and no retry or challenge workaround was attempted.
The offline router test verifies the 429 path is not retried and another adapter
can still be selected. A successful Brave SERP and live extracted video URL were
not verified in this smoke; no source video was fabricated.
