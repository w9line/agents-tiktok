# agents-tiktok container image.
#
# The default CMD and Compose service are fixture-backed and do not search TikTok.
# The CLI also offers bounded, best-effort comment/reply collection for a known
# video ID only; it uses unofficial endpoints and does not promise completeness.
# See docs/OPEN_GAPS.md before treating any collector output as representative.
#
# Runtime stays on the standard library only (http.server + sqlite3), so the
# resulting image is small and has zero third-party runtime dependencies.
# Test tooling (pytest) is installed only in the "test" build target.

# Shared install layer for production and test images.
FROM python:3.12-slim AS common

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AGENTS_TIKTOK_DB=/data/corpus.sqlite3

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY tests/fixtures/tiktok_search.json ./tests/fixtures/tiktok_search.json

# Build + install the package, then smoke-test that schema import works.
RUN pip install --no-cache-dir . && python - <<'PY'
from agents_tiktok.db import connect, init_db
conn = connect(":memory:")
init_db(conn)
print("schema smoke OK")
PY

# Non-root runtime user; /data is the only persistent writable path.
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin agents \
    && mkdir -p /data \
    && chown 10001:10001 /data \
    && chmod -R a+rX /app
VOLUME ["/data"]

# --- Dev/test target; used only by the isolated test script. ---
FROM common AS test
USER root
RUN pip install --no-cache-dir 'pytest>=8.0'
COPY tests ./tests
COPY ui ./ui
COPY scripts/import_index_candidates.py scripts/merge_corpus.py scripts/live-mcp-smoke.py scripts/verify-live-db.py ./scripts/
RUN chmod -R a+rX /app
USER 10001:10001
CMD ["python", "-m", "pytest", "-q"]

# Production is the default final target. No test tooling in this image.
FROM common AS runtime
USER 10001:10001
EXPOSE 8080
# Listen on the container interface so published-port forwarding works.
# docker-compose.yml restricts the host side to 127.0.0.1 by default.
CMD ["python", "-m", "agents_tiktok", "serve", "--host", "0.0.0.0", "--port", "8080", "--fixture", "/app/tests/fixtures/tiktok_search.json"]