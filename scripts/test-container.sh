#!/bin/sh
# Build-time tests and offline smoke check for agents-tiktok images.
# No service is launched and no container receives network access.
set -eu

IMAGE=${IMAGE:-agents-tiktok:0.1.0}
TEST_IMAGE=${TEST_IMAGE:-agents-tiktok:0.1.0-test}

printf '%s\n' '== pytest in isolated test image =='
docker run --rm --network none \
  --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m,uid=10001,gid=10001 \
  -e 'PYTEST_ADDOPTS=-p no:cacheprovider' \
  "$TEST_IMAGE"

printf '%s\n' '== fixture + SQLite persistence smoke in runtime image =='
docker run --rm --network none \
  --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=32m,uid=10001,gid=10001 \
  "$IMAGE" sh -ec '
    db=/tmp/container-smoke.sqlite3
    python -m agents_tiktok --db "$db" init
    python -m agents_tiktok --db "$db" run "delivery app" \
      --profile quick --fixture /app/tests/fixtures/tiktok_search.json
    python -m agents_tiktok --db "$db" status 1
  '

printf '%s\n' 'Container tests and offline smoke checks passed.'