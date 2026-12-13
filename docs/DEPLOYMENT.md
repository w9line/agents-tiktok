# agents-tiktok container deployment

The default runtime/Compose command serves the local fixture and does not perform
TikTok video search. A separate `collect-video` CLI command can make bounded,
best-effort requests to unofficial public comment/reply endpoints for a known
video ID; it does not discover videos or guarantee complete comment coverage.
The Docker default service is not a production live-search deployment.

## Host

Target host: **192.168.0.51** (this machine). `192.168.0.50` is the LiteLLM /
model endpoint and is **not** the app host. The host already has a service on
`127.0.0.1:8080`; Compose therefore defaults to host port `18080`.

## Isolated build & verify (recommended)

These commands build only the local Docker images; test containers run with
`--network none`, and no service or published port is started.

```bash
docker build --tag agents-tiktok:0.1.0 .
docker build --target test --tag agents-tiktok:0.1.0-test .
./scripts/test-container.sh
```

The script runs pytest in the test image, then exercises the production image
with `init`, a fixture-backed job and `status` against an ephemeral `/tmp`
SQLite DB. Containers are read-only except for a temporary `/tmp` tmpfs; no
named volumes are created or persisted.

## Running the service

Compose publishes only on host loopback by default:

```bash
docker compose up --detach
curl -s -X POST 127.0.0.1:18080/jobs -d '{"query":"delivery app","profile":"quick"}'
curl -s 127.0.0.1:18080/health
```

`docker-compose.yml` maps `127.0.0.1:18080` to container port `8080`. The
service listens on the container interface so Docker port forwarding works;
the host-side mapping is still loopback-only by default. To expose it on the
LAN deliberately, override the host bind address:

```bash
AGENTS_TIKTOK_BIND=0.0.0.0 docker compose up --detach
```

The SQLite database is stored in the named `corpus` volume at
`/data/corpus.sqlite3`.

## Security notes

- No secrets are stored in the repository. Runtime configuration (DB path,
  host bind address and port) is passed via environment variables.
- The container runs as non-root user `10001`; `/data` is the only persistent
  writable path.
- `docker build` needs access to a Python base image and PyPI for the local
  package/build backend. Test and runtime containers are explicitly offline.
- Do not use the test image as the production service.

## Stop / remove

```bash
docker compose down       # stops only this compose project
# Add -v only if you intend to delete its stored corpus volume.
docker image rm agents-tiktok:0.1.0 agents-tiktok:0.1.0-test
```