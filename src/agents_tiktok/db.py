"""SQLite schema and connection handling.

The schema is intentionally small and additive-friendly: new sources add rows
to ``source``/``video``/``comment`` rather than new tables, and evidence is a
generic join table so any object type can be cited.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_VERSION = 4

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
    status        TEXT NOT NULL CHECK (status IN
                  ('running','succeeded','failed','partial','queued','cancelling','cancelled')),
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    pages_fetched INTEGER NOT NULL DEFAULT 0,
    error         TEXT,
    meta_json     TEXT NOT NULL DEFAULT '{}',
    worker_id     TEXT,
    queued_at     TEXT,
    heartbeat_at  TEXT
);

CREATE INDEX IF NOT EXISTS idx_run_status ON collection_run(status, id);

-- Saved searches are explicit schedules; only enabled rows are dispatched.
CREATE TABLE IF NOT EXISTS periodic_search (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    query           TEXT NOT NULL,
    profile         TEXT NOT NULL,
    source_kind     TEXT NOT NULL DEFAULT 'unknown',
    provenance_json TEXT NOT NULL DEFAULT '{}',
    interval_seconds INTEGER NOT NULL CHECK (interval_seconds BETWEEN 60 AND 2592000),
    enabled         INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    next_run_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_periodic_search_due
    ON periodic_search(enabled, next_run_at, id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_periodic_search_active_unique
    ON periodic_search(lower(query), profile, source_kind, interval_seconds) WHERE enabled = 1;

-- One row per dispatch; uniqueness protects against multiple scheduler threads
-- or service restarts enqueuing the same scheduled occurrence twice.
CREATE TABLE IF NOT EXISTS periodic_search_run (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    search_id   INTEGER NOT NULL REFERENCES periodic_search(id) ON DELETE CASCADE,
    scheduled_for TEXT NOT NULL,
    occurrence_key TEXT NOT NULL,
    trigger     TEXT NOT NULL CHECK (trigger IN ('scheduled', 'manual')),
    run_id      INTEGER NOT NULL UNIQUE REFERENCES collection_run(id) ON DELETE CASCADE,
    created_at  TEXT NOT NULL,
    UNIQUE (search_id, occurrence_key)
);
CREATE INDEX IF NOT EXISTS idx_periodic_search_run_history
    ON periodic_search_run(search_id, id DESC);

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

-- Advisory model annotations are separate from source comments and their
-- evidence. A failed model call can never erase or relabel collected corpus.
CREATE TABLE IF NOT EXISTS comment_analysis (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id              INTEGER NOT NULL REFERENCES collection_run(id) ON DELETE CASCADE,
    comment_id          INTEGER NOT NULL REFERENCES comment(id) ON DELETE CASCADE,
    source_evidence_id  INTEGER NOT NULL REFERENCES evidence(id) ON DELETE CASCADE,
    provider            TEXT NOT NULL,
    model               TEXT NOT NULL,
    prompt_version      TEXT NOT NULL,
    status              TEXT NOT NULL CHECK (status IN ('analyzed','error')),
    decision            TEXT CHECK (decision IN ('relevant','not_relevant','insufficient_context')),
    score               REAL CHECK (score IS NULL OR score BETWEEN 0 AND 1),
    confidence          REAL CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1),
    rationale           TEXT,
    evidence_quote      TEXT,
    raw_input_json      TEXT NOT NULL,
    raw_response_json   TEXT,
    error               TEXT,
    created_at          TEXT NOT NULL,
    UNIQUE (run_id, comment_id, provider, model, prompt_version)
);
CREATE INDEX IF NOT EXISTS idx_comment_analysis_run ON comment_analysis(run_id, comment_id);
CREATE INDEX IF NOT EXISTS idx_comment_analysis_decision ON comment_analysis(run_id, decision);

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
    _migrate_run_table(conn)
    conn.execute(
        "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(SCHEMA_VERSION),),
    )


def _migrate_run_table(conn: sqlite3.Connection) -> None:
    """Rebuild the v1 run table with async statuses while preserving all rows.

    SQLite cannot alter a CHECK constraint. Copy the original columns plus the
    new nullable worker fields, preserving run IDs referenced by evidence/finding.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(collection_run)").fetchall()}
    create_sql_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='collection_run'"
    ).fetchone()
    legacy_check = create_sql_row is not None and "'queued'" not in (create_sql_row[0] or "")
    added = [name for name in ("worker_id", "queued_at", "heartbeat_at") if name not in columns]
    for name in added:
        conn.execute(f"ALTER TABLE collection_run ADD COLUMN {name} TEXT")
    if legacy_check:
        names = (
            "id, source, query, profile, status, started_at, finished_at, pages_fetched, "
            "error, meta_json, worker_id, queued_at, heartbeat_at"
        )
        conn.execute("DROP INDEX IF EXISTS idx_run_status")
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            conn.executescript(
                "BEGIN IMMEDIATE;\n"
                "CREATE TABLE collection_run_new (\n"
                " id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, query TEXT NOT NULL,\n"
                " profile TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN\n"
                " ('running','succeeded','failed','partial','queued','cancelling','cancelled')),\n"
                " started_at TEXT NOT NULL, finished_at TEXT, pages_fetched INTEGER NOT NULL DEFAULT 0,\n"
                " error TEXT, meta_json TEXT NOT NULL DEFAULT '{}', worker_id TEXT, queued_at TEXT,\n"
                " heartbeat_at TEXT\n"
                ");\n"
                f"INSERT INTO collection_run_new ({names}) SELECT {names} FROM collection_run;\n"
                "DROP TABLE collection_run;\n"
                "ALTER TABLE collection_run_new RENAME TO collection_run;\n"
                "CREATE INDEX idx_run_status ON collection_run(status, id);\n"
                "COMMIT;\n"
            )
        finally:
            conn.execute("PRAGMA foreign_keys = ON")
    else:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_run_status ON collection_run(status, id)")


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
