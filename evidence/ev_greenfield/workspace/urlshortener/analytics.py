from __future__ import annotations

import sqlite3
from . import schemas


def record_click(conn: sqlite3.Connection, slug: str, referer: str | None, user_agent: str | None) -> None:
    conn.execute(
        "INSERT INTO click_events (slug, ts, referer, user_agent) VALUES (?, ?, ?, ?)",
        (slug, _now(), (referer or "")[:512], (user_agent or "")[:512]),
    )


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_stats(conn: sqlite3.Connection, slug: str) -> schemas.StatsResponse | None:
    row = conn.execute(
        "SELECT slug, target_url, created_at, expires_at, clicks, last_click_at FROM links WHERE slug = ?",
        (slug,),
    ).fetchone()
    if row is None:
        return None
    total = conn.execute(
        "SELECT COUNT(*) AS n FROM click_events WHERE slug = ?", (slug,)
    ).fetchone()["n"]
    top = conn.execute(
        "SELECT CASE WHEN referer = '' THEN '(direct)' ELSE referer END AS referer, COUNT(*) AS n "
        "FROM click_events WHERE slug = ? GROUP BY referer ORDER BY n DESC LIMIT 5",
        (slug,),
    ).fetchall()
    recent = conn.execute(
        "SELECT ts, referer FROM click_events WHERE slug = ? ORDER BY id DESC LIMIT 10",
        (slug,),
    ).fetchall()
    return schemas.StatsResponse(
        slug=row["slug"],
        target_url=row["target_url"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        clicks=row["clicks"],
        last_click_at=row["last_click_at"],
        total_click_events=total,
        top_referers=[dict(r) for r in top],
        recent_clicks=[dict(r) for r in recent],
    )
