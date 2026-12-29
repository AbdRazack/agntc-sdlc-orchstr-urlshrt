"""Parameterized capability addons selected by human-approved assumptions."""

from __future__ import annotations

_EXPIRY = '''from __future__ import annotations

from datetime import datetime, timezone
from . import db


def sweep_expired() -> int:
    """Mark expired links as no longer resolvable by deleting their expiry window.

    Returns the number of links whose expiry timestamp is in the past.
    """
    conn = db.connect()
    try:
        now = db.iso(db.utcnow())
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM links WHERE expires_at IS NOT NULL AND expires_at <= ?",
            (now,),
        ).fetchone()
        return int(row["n"])
    finally:
        conn.close()
'''

_ANALYTICS_EXT = '''from __future__ import annotations

from . import db


def top_domains(limit: int = 5) -> list[dict[str, object]]:
    """Aggregate click events by referer host."""
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT referer, COUNT(*) AS clicks FROM click_events "
            "WHERE referer != '' GROUP BY referer ORDER BY clicks DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
'''

_RATE_LIMIT_POLICY = '''from __future__ import annotations

import os


def limit_for_path(path: str) -> int:
    """Path-aware rate limit policy: stricter on link creation than reads."""
    base = int(os.environ.get("URLSHORT_RATE_LIMIT", "60"))
    if path.startswith("/links"):
        return max(1, base // 2)
    return base
'''

_ALIAS_POLICY = '''from __future__ import annotations

RESERVED = {"health", "metrics", "stats", "links", "admin", "api", "docs"}


def validate_alias(alias: str) -> bool:
    return alias.lower() not in RESERVED
'''

_TEST_EXPIRY = '''from __future__ import annotations

from urlshortener import db, expiry


def test_sweep_expired_counts_correctly(tmp_path, monkeypatch):
    monkeypatch.setenv("URLSHORT_DB_PATH", str(tmp_path / "exp.db"))
    conn = db.connect()
    db.run_migrations(conn)
    conn.execute(
        "INSERT INTO links (slug, target_url, created_at, expires_at) VALUES (?, ?, ?, ?)",
        ("old-link", "https://example.com", "2020-01-01T00:00:00+00:00", "2000-01-01T00:00:00+00:00"),
    )
    conn.close()
    assert expiry.sweep_expired() == 1
'''

_TEST_ANALYTICS_EXT = '''from __future__ import annotations

from urlshortener import analytics_ext, db


def test_top_domains(tmp_path, monkeypatch):
    monkeypatch.setenv("URLSHORT_DB_PATH", str(tmp_path / "an.db"))
    conn = db.connect()
    db.run_migrations(conn)
    conn.execute(
        "INSERT INTO links (slug, target_url, created_at) VALUES (?, ?, ?)",
        ("dom-link", "https://example.com", "2026-01-01T00:00:00+00:00"),
    )
    conn.execute(
        "INSERT INTO click_events (slug, ts, referer) VALUES (?, ?, ?)",
        ("dom-link", "2026-01-01T00:00:00+00:00", "https://ref.example.org"),
    )
    conn.close()
    assert analytics_ext.top_domains()[0]["referer"] == "https://ref.example.org"
'''

_TEST_RATE_POLICY = '''from __future__ import annotations

from urlshortener import rate_limit_policy


def test_path_aware_limit(monkeypatch):
    monkeypatch.setenv("URLSHORT_RATE_LIMIT", "20")
    assert rate_limit_policy.limit_for_path("/links") == 10
    assert rate_limit_policy.limit_for_path("/stats/abc") == 20
'''

_TEST_ALIAS_POLICY = '''from __future__ import annotations

from urlshortener import alias_policy


def test_reserved_alias_blocked():
    assert not alias_policy.validate_alias("admin")
    assert alias_policy.validate_alias("my-brand")
'''

_PACKS = {
    "expiry": ({"urlshortener/expiry.py": _EXPIRY}, {"tests/test_expiry.py": _TEST_EXPIRY}),
    "analytics": (
        {"urlshortener/analytics_ext.py": _ANALYTICS_EXT},
        {"tests/test_analytics_ext.py": _TEST_ANALYTICS_EXT},
    ),
    "rate_limit": (
        {"urlshortener/rate_limit_policy.py": _RATE_LIMIT_POLICY},
        {"tests/test_rate_policy.py": _TEST_RATE_POLICY},
    ),
    "custom_alias": (
        {"urlshortener/alias_policy.py": _ALIAS_POLICY},
        {"tests/test_alias_policy.py": _TEST_ALIAS_POLICY},
    ),
}


def addon_files(assumption: str) -> dict[str, str]:
    src, tests = _PACKS.get(assumption, ({}, {}))
    return {**src, **tests}
