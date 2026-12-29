"""Core service capability pack: persistence, API, analytics, reliability."""

from __future__ import annotations

_DB_PY = '''from __future__ import annotations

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
'''

_SCHEMAS_PY = '''from __future__ import annotations

from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator

SLUG_PATTERN = r"^[A-Za-z0-9_-]{3,32}$"


class CreateLinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: HttpUrl = Field(..., description="Absolute http(s) destination URL")
    custom_alias: str | None = Field(default=None, pattern=SLUG_PATTERN)
    expires_in_seconds: int | None = Field(default=None, ge=1, le=31_536_000)

    @field_validator("url")
    @classmethod
    def check_length(cls, v: HttpUrl) -> HttpUrl:
        if len(str(v)) > 2048:
            raise ValueError("URL exceeds 2048 characters")
        return v


class LinkResponse(BaseModel):
    slug: str
    target_url: str
    created_at: str
    expires_at: str | None = None
    clicks: int = 0


class StatsResponse(BaseModel):
    slug: str
    target_url: str
    created_at: str
    expires_at: str | None
    clicks: int
    last_click_at: str | None
    total_click_events: int
    top_referers: list[dict[str, object]]
    recent_clicks: list[dict[str, object]]


class HealthResponse(BaseModel):
    status: str
    db: str
    ts: str
'''

_ANALYTICS_PY = '''from __future__ import annotations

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
'''

_RELIABILITY_PY = '''from __future__ import annotations

import os
import secrets
import threading
import time
from collections import defaultdict, deque
from . import schemas


class RateLimiter:
    """Thread-safe in-memory sliding-window limiter (single-process prototype)."""

    def __init__(self, limit: int, window_seconds: float) -> None:
        self.limit = limit
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> tuple[bool, int]:
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] >= self.window:
                q.popleft()
            if len(q) >= self.limit:
                retry = max(1, int(self.window - (now - q[0])) + 1)
                return False, retry
            q.append(now)
            return True, 0


_LIMITER: RateLimiter | None = None


def get_limiter() -> RateLimiter:
    global _LIMITER
    if _LIMITER is None:
        _LIMITER = RateLimiter(
            limit=int(os.environ.get("URLSHORT_RATE_LIMIT", "60")),
            window_seconds=float(os.environ.get("URLSHORT_RATE_WINDOW", "60")),
        )
    return _LIMITER


def valid_slug(slug: str) -> bool:
    return 3 <= len(slug) <= 32 and all(c.isalnum() or c in "_-" for c in slug)


def generate_slug(length: int = 7) -> str:
    return secrets.token_urlsafe(length).replace("-", "_").replace("_", "")[:length] or "abc123"


def store_idempotency(key: str, response: schemas.LinkResponse) -> None:
    from . import db
    conn = db.connect()
    try:
        with db.transaction(conn):
            conn.execute(
                "INSERT OR IGNORE INTO idempotency_keys (key, response_json, created_at) VALUES (?, ?, ?)",
                (key, response.model_dump_json(), db.iso(db.utcnow())),
            )
    finally:
        conn.close()


def lookup_idempotency(key: str) -> schemas.LinkResponse | None:
    from . import db
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT response_json FROM idempotency_keys WHERE key = ?", (key,)
        ).fetchone()
        return schemas.LinkResponse.model_validate_json(row["response_json"]) if row else None
    finally:
        conn.close()
'''

_APP_PY = '''from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import timedelta

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import RedirectResponse

from . import analytics, db, reliability, schemas

log = logging.getLogger("urlshortener")
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    conn = db.connect()
    try:
        applied = db.run_migrations(conn)
        log.info("migrations_applied=%s", applied)
    finally:
        conn.close()
    yield


app = FastAPI(title="URL Shortener", version="2.0.0", lifespan=lifespan)


@app.get("/health", response_model=schemas.HealthResponse, tags=["ops"])
def health():
    conn = db.connect()
    try:
        conn.execute("SELECT 1").fetchone()
        return {"status": "ok", "db": "ok", "ts": db.iso(db.utcnow())}
    finally:
        conn.close()


@app.post("/links", response_model=schemas.LinkResponse, status_code=201, tags=["links"])
def create_link(body: schemas.CreateLinkRequest, request: Request, response: Response):
    limiter = reliability.get_limiter()
    client = request.client.host if request.client else "unknown"
    allowed, retry_after = limiter.allow(client)
    response.headers["X-RateLimit-Limit"] = str(limiter.limit)
    if not allowed:
        response.headers["Retry-After"] = str(retry_after)
        raise HTTPException(
            status_code=429,
            detail="rate limit exceeded",
            headers={"Retry-After": str(retry_after), "X-RateLimit-Limit": str(limiter.limit)},
        )

    idem_key = request.headers.get("Idempotency-Key")
    if idem_key:
        cached = reliability.lookup_idempotency(idem_key)
        if cached is not None:
            response.headers["X-Idempotent-Replay"] = "true"
            return cached

    now = db.utcnow()
    expires_at = (
        db.iso(now + timedelta(seconds=body.expires_in_seconds))
        if body.expires_in_seconds
        else None
    )
    conn = db.connect()
    try:
        with db.transaction(conn):
            if body.custom_alias:
                slug = body.custom_alias
                if conn.execute("SELECT 1 FROM links WHERE slug = ?", (slug,)).fetchone():
                    raise HTTPException(status_code=409, detail="custom alias already exists")
                conn.execute(
                    "INSERT INTO links (slug, target_url, created_at, expires_at, clicks, last_click_at) "
                    "VALUES (?, ?, ?, ?, 0, NULL)",
                    (slug, str(body.url), db.iso(now), expires_at),
                )
            else:
                slug = None
                for _ in range(8):
                    candidate = reliability.generate_slug()
                    try:
                        conn.execute(
                            "INSERT INTO links (slug, target_url, created_at, expires_at, clicks, last_click_at) "
                            "VALUES (?, ?, ?, ?, 0, NULL)",
                            (candidate, str(body.url), db.iso(now), expires_at),
                        )
                        slug = candidate
                        break
                    except sqlite3.IntegrityError:
                        continue
                if slug is None:
                    raise HTTPException(status_code=503, detail="slug allocation failed")
        result = schemas.LinkResponse(
            slug=slug,
            target_url=str(body.url),
            created_at=db.iso(now),
            expires_at=expires_at,
            clicks=0,
        )
        if idem_key:
            reliability.store_idempotency(idem_key, result)
        log.info("link_created slug=%s", slug)
        return result
    finally:
        conn.close()


@app.get("/stats/{slug}", response_model=schemas.StatsResponse, tags=["analytics"])
def link_stats(slug: str):
    conn = db.connect()
    try:
        stats = analytics.get_stats(conn, slug)
        if stats is None:
            raise HTTPException(status_code=404, detail="link not found")
        return stats
    finally:
        conn.close()


@app.get("/metrics", tags=["ops"])
def metrics():
    conn = db.connect()
    try:
        links = conn.execute("SELECT COUNT(*) AS n FROM links").fetchone()["n"]
        clicks = conn.execute("SELECT COALESCE(SUM(clicks), 0) AS n FROM links").fetchone()["n"]
        return {"total_links": links, "total_clicks": clicks}
    finally:
        conn.close()


@app.get("/{slug}", tags=["links"])
def resolve_link(slug: str, request: Request):
    if not reliability.valid_slug(slug):
        raise HTTPException(status_code=404, detail="link not found")
    conn = db.connect()
    try:
        with db.transaction(conn):
            row = conn.execute(
                "SELECT target_url, expires_at FROM links WHERE slug = ?", (slug,)
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="link not found")
            now = db.iso(db.utcnow())
            if row["expires_at"] and row["expires_at"] <= now:
                raise HTTPException(status_code=410, detail="link expired")
            conn.execute(
                "UPDATE links SET clicks = clicks + 1, last_click_at = ? WHERE slug = ?",
                (now, slug),
            )
            analytics.record_click(
                conn, slug, request.headers.get("referer"), request.headers.get("user-agent")
            )
            target = row["target_url"]
        log.info("link_resolved slug=%s", slug)
        return RedirectResponse(url=target, status_code=302, headers={"Cache-Control": "no-store"})
    finally:
        conn.close()
'''

_MIGRATION_INIT = '''CREATE TABLE IF NOT EXISTS links (
  slug TEXT PRIMARY KEY,
  target_url TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT,
  clicks INTEGER NOT NULL DEFAULT 0,
  last_click_at TEXT
);
CREATE TABLE IF NOT EXISTS click_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  slug TEXT NOT NULL REFERENCES links(slug) ON DELETE CASCADE,
  ts TEXT NOT NULL,
  referer TEXT,
  user_agent TEXT
);
CREATE INDEX IF NOT EXISTS idx_click_events_slug_ts ON click_events(slug, ts);
CREATE INDEX IF NOT EXISTS idx_links_created_at ON links(created_at);
CREATE TABLE IF NOT EXISTS idempotency_keys (
  key TEXT PRIMARY KEY,
  response_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);
'''

# Additive-only migration used by the brownfield fallback when destructive SQL is denied.
_MIGRATION_BROWNFIELD_002 = '''ALTER TABLE links ADD COLUMN clicks INTEGER NOT NULL DEFAULT 0;
ALTER TABLE links ADD COLUMN expires_at TEXT;
ALTER TABLE links ADD COLUMN last_click_at TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS uq_links_slug ON links(slug);
CREATE TABLE IF NOT EXISTS click_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  slug TEXT NOT NULL REFERENCES links(slug) ON DELETE CASCADE,
  ts TEXT NOT NULL,
  referer TEXT,
  user_agent TEXT
);
CREATE INDEX IF NOT EXISTS idx_click_events_slug_ts ON click_events(slug, ts);
CREATE TABLE IF NOT EXISTS idempotency_keys (
  key TEXT PRIMARY KEY,
  response_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);
'''

_REQUIREMENTS = '''fastapi>=0.115,<1.0
uvicorn>=0.32,<1.0
pydantic>=2.9,<3.0
httpx>=0.28,<1.0
pytest>=8.3,<10.0
'''


def core_files(mode: str = "greenfield") -> dict[str, str]:
    """Return the core generated service file map.

    mode='greenfield' produces a clean init schema; mode='brownfield' produces
    an additive migration on top of the existing v1 schema.
    """
    files = {
        "db.py": _DB_PY,
        "schemas.py": _SCHEMAS_PY,
        "analytics.py": _ANALYTICS_PY,
        "reliability.py": _RELIABILITY_PY,
        "app.py": _APP_PY,
        "requirements.txt": _REQUIREMENTS,
        "__init__.py": "",
    }
    if mode == "brownfield":
        files["migrations/002_analytics.sql"] = _MIGRATION_BROWNFIELD_002
    else:
        files["migrations/001_init.sql"] = _MIGRATION_INIT
    return {f"urlshortener/{k}": v for k, v in files.items()}


def additive_fallback_migration() -> dict[str, str]:
    return {"urlshortener/migrations/002_analytics.sql": _MIGRATION_BROWNFIELD_002}


def destructive_migration_probe() -> dict[str, str]:
    """Intentional policy-probe artifact used by fault injection in brownfield."""
    return {
        "urlshortener/migrations/003_destructive.sql": (
            "-- FAULT INJECTION PROBE: violates change-control policy\n"
            "DROP TABLE links;\n"
        )
    }
