FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AGENTS_TIKTOK_DB=/data/corpus.sqlite3

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY tests/fixtures ./tests/fixtures

RUN pip install --no-cache-dir . && mkdir -p /data

VOLUME ["/data"]
EXPOSE 8080

# Fixture-backed only: replace --fixture with a real collector before relying
# on this service for live results.
CMD ["python", "-m", "agents_tiktok", "serve", "--host", "0.0.0.0", "--port", "8080", "--fixture", "tests/fixtures/tiktok_search.json"]
