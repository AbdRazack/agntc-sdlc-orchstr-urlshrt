from __future__ import annotations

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
