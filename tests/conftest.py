import sqlite3

import pytest

from agents_tiktok.db import connect, init_db
from agents_tiktok.repository import Repository


@pytest.fixture()
def conn(tmp_path):
    db = tmp_path / "test.sqlite3"
    c = connect(db)
    init_db(c)
    yield c
    c.close()


@pytest.fixture()
def repo(conn):
    return Repository(conn)


@pytest.fixture()
def fixture_path():
    from pathlib import Path

    return Path(__file__).parent / "fixtures" / "tiktok_search.json"


def _count(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
