# Live Docker image and bounded collection

`Dockerfile.live` is a separate, opt-in runtime. It installs and verifies
Tokscrape `0.5.1` (MIT), Patchright `1.64.4`, and Chrome for Testing
`156.0.8078.4` (downloaded by that Patchright release), on a Python base pinned by digest. The normal `Dockerfile`
and default Compose service are unchanged and remain fixture-backed.

The live image contains no fixture payload. Its command explicitly selects
`--live`; an unavailable browser/dependency or blocked search is a reported
failure/fallback, never a fixture replay.

## Build and offline tests

```sh
docker build -f Dockerfile.live --target live -t agents-tiktok:live-0.1.0 .
docker build -f Dockerfile.live --target test -t agents-tiktok:live-0.1.0-test .
docker run --rm --network none --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m,uid=10001,gid=10001 \
  -e 'PYTEST_ADDOPTS=-p no:cacheprovider' agents-tiktok:live-0.1.0-test
```

The live package and browser import plus browser download are build-time checks.
`tests/` and fixture data are only copied into the test target.

## VPN egress and live service

The host's HTTP(S) VPN proxy must already listen on loopback. Defaults match
this host's current listener at `127.0.0.1:10808`; if it differs, set
`HOST_VPN_PROXY_UPSTREAM=127.0.0.1:PORT`. No proxy credentials are stored in
the repository or image. If the upstream proxy requires authentication, use a
local host proxy configuration that handles it; don't put credentials in the
Compose file.

```sh
docker compose -f docker-compose.live.yml config --quiet
docker compose -f docker-compose.live.yml up -d --build
curl --noproxy '*' -fsS http://127.0.0.1:18081/health
curl --noproxy '*' -fsS -X POST http://127.0.0.1:18081/jobs \
  -H 'Content-Type: application/json' \
  -d '{"query":"robot","profile":"quick"}'
```

The collector is attached to a dedicated `internal: true` Docker bridge with
no direct Internet route. The constrained `vpn-egress-relay` runs in the host
network namespace, but binds only to the bridge's private gateway (`10.250.250.1:18088`)
and accepts peers only from that private bridge subnet; it forwards opaque TCP to the pre-existing loopback proxy (`127.0.0.1:10808`).
The app container remains bridge-isolated and gets no host networking. Its
TikTok browser and search-index HTTP traffic explicitly use this relay. Nothing
is published except the API on `127.0.0.1:18081`.

Compose resource limits: non-root uid `10001`, read-only root filesystem,
no added capabilities, `no-new-privileges`, 512 process/task limit, 2 GiB memory,
2 CPU, 256 MiB shared memory, one live collection worker, 180-second job
wall-clock limit, and hard live caps of 10 videos / 20 comments per video.
Job profiles and source limits remain bounded; collected data is not complete TikTok
coverage. SQLite and the anonymous browser profile use separate named volumes.
Treat the profile volume as sensitive state: don't publish/export its cookies.

To stop only this Compose project while retaining its SQLite/profile volumes:

```sh
docker compose -f docker-compose.live.yml down
```

Do not add `-v` unless you intend to delete that project's data. This live
Compose project does not replace, stop, or modify the existing
`agents-tiktok-iso` service.

## Reproducible live MCP smoke (real query)

```sh
./scripts/test-container-live.sh
```

The script builds the live and test stages, runs offline pytest with no
network, creates unique isolated resources, then:

1. Creates an `internal: true` bridge and a temporary named SQLite volume.
2. Starts a bounded relay from the private bridge to the already-running
   loopback VPN proxy; verifies direct egress is blocked, proxied TikTok
   access returns HTTP 200, and pinned Chromium navigates through the same relay.
3. Runs `robot` through actual MCP stdio (`start_search` → status polling →
   `get_job_results`) as uid 10001 on that internal bridge, at most 2 videos /
   2 comments per video and at most two attempts. If TikTok refuses the exact
   target, it records the failure and tries a separate `robot vacuum` control;
   a successful control does not relabel the `robot` attempt. Overall success
   still requires a browser-backed result, never an index-only or fixture run.
4. Independently reopens the persistent SQLite volume read-only and checks
   live provenance, the selected browser adapter, TikTok video IDs/URLs and
   per-run evidence. It rejects fixture/index-only runs.
5. Removes only the uniquely named test relay/network/volume it created.

For debugging, set `KEEP_LIVE_SMOKE_STATE=1`; the script prints the exact
created resource names and leaves only those test resources. The run is a
bounded observation of public TikTok behavior at that time, not a coverage
claim. CAPTCHA, refusals, empty/malformed responses, or an inaccessible VPN
proxy make the smoke fail rather than appear as zero matches.
