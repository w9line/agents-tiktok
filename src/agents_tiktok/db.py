"""SQLite schema and connection handling.

The schema is intentionally small and additive-friendly: new sources add rows
to ``source``/``video``/``comment`` rather than new tables, and evidence is a
generic join table so any object type can be cited.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_VERSION = 1

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- A logical collection attempt. One row per job execution; used to group
-- evidence and to record what actually happened (pages, errors, timestamps).
CREATE TABLE IF NOT EXISTS collection_run (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source        TEXT NOT NULL,
    query         TEXT NOT NULL,
    profile       TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('running','succeeded','failed','partial')),
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    pages_fetched INTEGER NOT NULL DEFAULT 0,
    error         TEXT,
    meta_json     TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS video (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source        TEXT NOT NULL,
    source_id     TEXT NOT NULL,
    url           TEXT NOT NULL,
    author        TEXT,
    description   TEXT,
    published_at  TEXT,
    first_seen_at TEXT NOT NULL,
    raw_json      TEXT NOT NULL,
    content_hash  TEXT NOT NULL,
    UNIQUE (source, source_id)
);

CREATE TABLE IF NOT EXISTS comment (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id          INTEGER NOT NULL REFERENCES video(id) ON DELETE CASCADE,
    source_id         TEXT NOT NULL,
    parent_source_id  TEXT,
    author            TEXT,
    text              TEXT NOT NULL,
    like_count        INTEGER,
    published_at      TEXT,
    first_seen_at     TEXT NOT NULL,
    raw_json          TEXT NOT NULL,
    content_hash      TEXT NOT NULL,
    UNIQUE (video_id, source_id)
);

CREATE INDEX IF NOT EXISTS idx_comment_video ON comment(video_id);
CREATE INDEX IF NOT EXISTS idx_comment_parent ON comment(video_id, parent_source_id);

-- Evidence links a stored observation to the exact place it came from.
CREATE TABLE IF NOT EXISTS evidence (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER REFERENCES collection_run(id) ON DELETE SET NULL,
    object_type   TEXT NOT NULL CHECK (object_type IN ('video','comment')),
    object_id     INTEGER NOT NULL,
    source        TEXT NOT NULL,
    source_url    TEXT NOT NULL,
    quote         TEXT,
    locator       TEXT,
    captured_at   TEXT NOT NULL,
    UNIQUE (object_type, object_id, run_id)
);

CREATE INDEX IF NOT EXISTS idx_evidence_object ON evidence(object_type, object_id);

-- A finding is a derived statement. ``claim_type`` keeps confirmed facts,
-- personal reports, hearsay and unknowns apart instead of blending them.
CREATE TABLE IF NOT EXISTS finding (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER REFERENCES collection_run(id) ON DELETE SET NULL,
    topic         TEXT NOT NULL,
    statement     TEXT NOT NULL,
    claim_type    TEXT NOT NULL CHECK (claim_type IN ('confirmed','personal_report','hearsay','unknown')),
    confidence    REAL,
    created_at    TEXT NOT NULL,
    meta_json     TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS finding_evidence (
    finding_id  INTEGER NOT NULL REFERENCES finding(id) ON DELETE CASCADE,
    evidence_id INTEGER NOT NULL REFERENCES evidence(id) ON DELETE CASCADE,
    PRIMARY KEY (finding_id, evidence_id)
);
"""


def connect(path: str | Path) -> sqlite3.Connection:
    """Open a connection with sane, testable defaults.

    ``isolation_level=None`` puts us in autocommit mode so that
    :func:`transaction` can control BEGIN/COMMIT explicitly.
    """
    path = Path(path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    # The HTTP server runs its request loop on a worker thread. ``HTTPServer``
    # processes one request at a time, so sharing this connection is safe; this
    # flag permits the serving thread to use the connection opened by the CLI.
    conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    conn.execute(
        "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(SCHEMA_VERSION),),
    )


class transaction:
    """Explicit transaction context manager.

    Nested use joins the outer transaction instead of failing, which keeps
    repository methods composable inside a single collection run.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._owner = False

    def __enter__(self) -> sqlite3.Connection:
        if not self.conn.in_transaction:
            self.conn.execute("BEGIN IMMEDIATE")
            self._owner = True
        return self.conn

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._owner:
            if exc_type is None:
                self.conn.execute("COMMIT")
            else:
                self.conn.execute("ROLLBACK")
        return False
