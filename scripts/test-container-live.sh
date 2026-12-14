#!/usr/bin/env bash
# Build and verify the opt-in live image without touching the existing service.
# The smoke uses a unique internal bridge, VPN-proxy relay, and named SQLite
# volume. The collector/MCP run stays on the internal bridge and reaches only
# the allow-listed loopback-VPN relay; all created resources are removed.
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${LIVE_IMAGE:-agents-tiktok:live-0.1.0}"
TEST_IMAGE="${LIVE_TEST_IMAGE:-agents-tiktok:live-0.1.0-test}"
SUFFIX="$(date -u +%s)-$$"
NETWORK="agents-tiktok-live-smoke-net-${SUFFIX}"
RELAY="agents-tiktok-live-smoke-relay-${SUFFIX}"
VOLUME="agents-tiktok-live-smoke-db-${SUFFIX}"
GATEWAY="${LIVE_SMOKE_GATEWAY:-10.250.251.1}"
SUBNET="${LIVE_SMOKE_SUBNET:-10.250.251.0/24}"
RELAY_PORT="${LIVE_SMOKE_RELAY_PORT:-18089}"
KEEP="${KEEP_LIVE_SMOKE_STATE:-0}"

cleanup() {
  status=$?
  if [[ "$KEEP" == 1 ]]; then
    printf 'Keeping smoke resources: network=%s relay=%s volume=%s\n' "$NETWORK" "$RELAY" "$VOLUME"
    return "$status"
  fi
  docker rm -f "$RELAY" >/dev/null 2>&1 || true
  docker network rm "$NETWORK" >/dev/null 2>&1 || true
  docker volume rm "$VOLUME" >/dev/null 2>&1 || true
  return "$status"
}
trap cleanup EXIT INT TERM

cd "$ROOT"
printf '== Build pinned live runtime image: %s ==\n' "$IMAGE"
docker build -f Dockerfile.live --target live -t "$IMAGE" .
printf '== Build offline test image ==\n'
docker build -f Dockerfile.live --target test -t "$TEST_IMAGE" .
printf '== Offline pytest (network none) ==\n'
docker run --rm --network none --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m,uid=10001,gid=10001 \
  -e "PYTEST_ADDOPTS=-p no:cacheprovider" "$TEST_IMAGE"

printf '== Create isolated internal egress network and short-lived DB volume ==\n'
docker network create --driver bridge --internal --subnet "$SUBNET" --gateway "$GATEWAY" "$NETWORK"
docker volume create "$VOLUME"
# Empty named volumes are root-owned; prepare the one test volume for uid 10001.
docker run --rm --user 0:0 -v "$VOLUME:/data" --entrypoint python "$IMAGE" \
  -c 'import os; os.chown("/data", 10001, 10001); os.chmod("/data", 0o770)'

printf '== Start loopback-VPN-to-private-bridge relay ==\n'
docker run -d --name "$RELAY" --network host --read-only \
  --cap-drop ALL --security-opt no-new-privileges:true --pids-limit 32 \
  --memory 128m --cpus 0.25 \
  --tmpfs /tmp:rw,noexec,nosuid,size=8m,uid=10001,gid=10001 \
  "$IMAGE" python /app/scripts/proxy-relay.py \
  --listen "${GATEWAY}:${RELAY_PORT}" \
  --upstream "${HOST_VPN_PROXY_UPSTREAM:-127.0.0.1:10808}" \
  --allow-subnet "$SUBNET" >/dev/null

# Bounded readiness check: fail fast if the relay can't bind its private IP.
for attempt in $(seq 1 30); do
  state="$(docker inspect --format '{{.State.Status}}' "$RELAY")"
  [[ "$state" == running ]] || { docker logs "$RELAY"; exit 1; }
  if docker logs "$RELAY" 2>&1 | grep -q 'listening on'; then break; fi
  [[ "$attempt" -lt 30 ]] || { docker logs "$RELAY"; exit 1; }
  sleep 1
done

PROXY="http://${GATEWAY}:${RELAY_PORT}"
printf '== Confirm app-network direct egress is blocked ==\n'
docker run --rm --network "$NETWORK" --entrypoint python "$IMAGE" -c \
  $'import urllib.request\nop=urllib.request.build_opener(urllib.request.ProxyHandler({}))\ntry:\n    op.open("https://www.tiktok.com/", timeout=6)\nexcept Exception as exc:\n    print("direct egress blocked:", type(exc).__name__)\nelse:\n    raise SystemExit("direct egress unexpectedly succeeded")'
printf '== Confirm the explicit proxy reaches TikTok ==\n'
docker run --rm --network "$NETWORK" \
  -e "HTTPS_PROXY=$PROXY" -e "HTTP_PROXY=$PROXY" \
  -e "https_proxy=$PROXY" -e "http_proxy=$PROXY" \
  -e NO_PROXY=127.0.0.1,localhost -e no_proxy=127.0.0.1,localhost \
  "$IMAGE" python -c \
  'import urllib.request; r=urllib.request.urlopen("https://www.tiktok.com/", timeout=20); print("TikTok via VPN proxy HTTP", r.status); assert r.status == 200'
printf '%s\n' '== Launch bundled Chromium as uid 10001 and navigate through that proxy =='
docker run --rm --network "$NETWORK" --read-only --cap-drop ALL --security-opt no-new-privileges:true --pids-limit 512 --memory 2g --cpus 2 --shm-size 256m --tmpfs /tmp:rw,noexec,nosuid,size=128m,uid=10001,gid=10001 --tmpfs /home/agents/.cache/agents-tiktok:rw,noexec,nosuid,size=128m,uid=10001,gid=10001 -e TIKTOK_PROXY="$PROXY" "$IMAGE" python /app/scripts/browser-proxy-smoke.py --url https://example.com/ --timeout 20

run_mcp_smoke() {
  local query="$1"
  docker run --rm --network "$NETWORK" --read-only --cap-drop ALL --security-opt no-new-privileges:true --pids-limit 512 --memory 2g --cpus 2 --shm-size 256m --tmpfs /tmp:rw,noexec,nosuid,size=128m,uid=10001,gid=10001 --tmpfs /home/agents/.cache/agents-tiktok:rw,noexec,nosuid,size=128m,uid=10001,gid=10001 -v "$VOLUME:/data" -e TIKTOK_PROXY="$PROXY" -e HTTP_PROXY="$PROXY" -e HTTPS_PROXY="$PROXY" -e http_proxy="$PROXY" -e https_proxy="$PROXY" -e ALL_PROXY="$PROXY" -e all_proxy="$PROXY" -e NO_PROXY=127.0.0.1,localhost -e no_proxy=127.0.0.1,localhost -e COMMENT_ANALYSIS_JOB_TIMEOUT_SECONDS=180 "$IMAGE" python /app/scripts/live-mcp-smoke.py --db /data/corpus.sqlite3 --timeout 190 --query "$query"
}
printf '== Target live robot MCP run, then a clearly labeled robot vacuum control if refused ==\n'
if run_mcp_smoke "robot"; then
  printf '%s\n' 'Target query robot completed through live MCP.'
else
  printf '%s\n' 'Target query robot was refused/unavailable; trying robot vacuum control without calling it a robot result.'
  run_mcp_smoke "robot vacuum"
fi

printf '== Independent read-only SQLite read-back after collector exited ==\n'
docker run --rm --network none --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=8m,uid=10001,gid=10001 \
  -v "$VOLUME:/data:ro" "$IMAGE" \
  python /app/scripts/verify-live-db.py /data/corpus.sqlite3
printf 'Live image, MCP collection, and SQLite persistence verified.\n'
