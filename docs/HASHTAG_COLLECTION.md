# Native TikTok hashtag collector

This opt-in collector uses Tokscrape 0.5.1's native `challenge/detail` and
`challenge/item_list` routes, launched in **headful Chromium only**. Headless
mode is intentionally unsupported for this route: the spike encountered TikTok
refusing headless hashtag requests. If no interactive display is available,
run under Xvfb; without `DISPLAY`/`WAYLAND_DISPLAY`, the adapter records an
explicit `headful_required`/unavailable result and does not attempt a request.

Install live dependencies and run a small collection:

```sh
pip install '.[live]'
xvfb-run -a agents-tiktok --db /tmp/hashtag.sqlite3 collect-hashtag openrouter \
  --live --videos 10 --pages 2 --timeout 35 \
  --proxy http://127.0.0.1:10808 \
  --chromium /run/current-system/sw/bin/chromium \
  --profile-dir /path/in/scratch/tiktok-hashtag-profile
```

Only use a temporary/isolated profile for a smoke; browser profiles can contain
cookies and must not be copied to the repository, logged, or shared. The command
requires `--live` and caps retained results to 1-100 videos, native item-list
pages to 1-5, the overall timeout to 1-60 seconds, and retries to one per API
request. Tokscrape 0.5.1 requests pages of 30 items; `--videos` limits records
retained/yielded, not the upstream page payload size. It has no comment/reply collection.

## Exact-match contract

Every video returned by TikTok's hashtag feed is retained, including noisy
non-matches. `video.raw.hashtag_match` carries:

- `match_type: "exact_match"` and `exact_match: true` when the normalized,
  case-insensitive requested tag appears in Tokscrape's video hashtag metadata
  (`textExtra`/challenge names).
- `match_type: "recommended"` and `exact_match: false` when TikTok returned the
  video under the requested challenge but the exact tag is absent from that
  metadata. This is a conservative label for non-exact feed results, **not** a
  claim that TikTok formally designated them as recommendations.

Counts, requested hashtag, challenge ID/name, cursor/page traces, budget flags,
status, timing, and per-call errors are stored in the collection batch/run
metadata. Only a valid structured empty `itemList` response is reported as an
empty result; missing/malformed payloads, challenges, HTTP errors, no-display,
and timeouts are explicit failures/unavailable outcomes.
