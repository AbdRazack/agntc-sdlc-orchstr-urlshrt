from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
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
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def run_migrations(conn: sqlite3.Connection | None = None) -> list[str]:
    own = conn is None
    conn = conn or connect()
    applied: list[str] = []
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        migrations = Path(__file__).parent / "migrations"
        for script in sorted(migrations.glob("*.sql")):
            if conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?", (script.name,)
            ).fetchone():
                continue
            conn.executescript(script.read_text(encoding="utf-8"))
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (script.name, iso(utcnow())),
            )
            applied.append(script.name)
    finally:
        if own:
            conn.close()
    return applied
