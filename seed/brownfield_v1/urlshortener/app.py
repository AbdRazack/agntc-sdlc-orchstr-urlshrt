from __future__ import annotations

import secrets
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse

from . import db, schemas


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    yield


app = FastAPI(title="URL Shortener", version="1.0.0", lifespan=lifespan)


@app.post("/links", response_model=schemas.LinkOut, status_code=201)
def create_link(body: schemas.LinkCreate):
    conn = db.connect()
    try:
        if body.custom_alias:
            slug = body.custom_alias
            # DEFECT: check-then-insert race; no unique constraint or transaction.
            if conn.execute("SELECT 1 FROM links WHERE slug = ?", (slug,)).fetchone():
                raise HTTPException(status_code=409, detail="alias exists")
        else:
            slug = secrets.token_urlsafe(6)
        conn.execute(
            "INSERT INTO links (slug, target_url, created_at) VALUES (?, ?, ?)",
            (slug, body.url, db.iso(db.utcnow())),
        )
        return schemas.LinkOut(slug=slug, target_url=body.url)
    finally:
        conn.close()


@app.get("/{slug}")
def resolve_link(slug: str):
    conn = db.connect()
    try:
        row = conn.execute("SELECT target_url FROM links WHERE slug = ?", (slug,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="not found")
        # DEFECT: no analytics capture, no expiry check.
        return RedirectResponse(url=row["target_url"], status_code=302)
    finally:
        conn.close()
