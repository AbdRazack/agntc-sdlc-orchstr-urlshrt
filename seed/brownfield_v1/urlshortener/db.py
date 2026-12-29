from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def db_path() -> Path:
    return Path(os.environ.get("URLSHORT_DB_PATH", "urlshortener.db"))


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    """Legacy initializer: no migration tracking, no unique index."""
    conn = connect()
    try:
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS links ("
            "slug TEXT NOT NULL, target_url TEXT NOT NULL, created_at TEXT NOT NULL);"
        )
    finally:
        conn.close()
