from __future__ import annotations

import os
import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("URLSHORT_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("URLSHORT_RATE_LIMIT", "1000")
    monkeypatch.setenv("URLSHORT_RATE_WINDOW", "60")
    from urlshortener import reliability
    reliability._LIMITER = None
    from urlshortener.app import app
    with TestClient(app, follow_redirects=False) as c:
        yield c


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_create_resolve_and_analytics(client):
    created = client.post("/links", json={"url": "https://example.com/docs"})
    assert created.status_code == 201, created.text
    slug = created.json()["slug"]
    assert created.json()["clicks"] == 0

    r1 = client.get(f"/{slug}", headers={"Referer": "https://news.example.org/"})
    assert r1.status_code == 302
    assert r1.headers["location"] == "https://example.com/docs"
    r2 = client.get(f"/{slug}")
    assert r2.status_code == 302

    stats = client.get(f"/stats/{slug}")
    assert stats.status_code == 200
    body = stats.json()
    assert body["clicks"] == 2
    assert body["total_click_events"] == 2
    assert any(x["referer"] == "https://news.example.org/" for x in body["top_referers"])


def test_custom_alias_conflict_and_validation(client):
    payload = {"url": "https://example.com/a", "custom_alias": "docs-team"}
    first = client.post("/links", json=payload)
    assert first.status_code == 201
    assert first.json()["slug"] == "docs-team"
    duplicate = client.post("/links", json=payload)
    assert duplicate.status_code == 409
    bad = client.post("/links", json={"url": "ftp://example.com"})
    assert bad.status_code == 422
    bad_alias = client.post("/links", json={"url": "https://example.com", "custom_alias": "a!"})
    assert bad_alias.status_code == 422


def test_missing_and_expired_links(client):
    assert client.get("/doesnotexist").status_code == 404
    assert client.get("/stats/doesnotexist").status_code == 404
    created = client.post("/links", json={"url": "https://example.com/exp", "expires_in_seconds": 1})
    slug = created.json()["slug"]
    # Force expiry deterministically without sleeping.
    from urlshortener import db
    conn = db.connect()
    try:
        conn.execute("UPDATE links SET expires_at = '2000-01-01T00:00:00+00:00' WHERE slug = ?", (slug,))
    finally:
        conn.close()
    assert client.get(f"/{slug}").status_code == 410


def test_idempotency_key(client):
    payload = {"url": "https://example.com/idem", "custom_alias": "idem-link"}
    first = client.post("/links", json=payload, headers={"Idempotency-Key": "key-123"})
    replay = client.post("/links", json=payload, headers={"Idempotency-Key": "key-123"})
    assert first.status_code == 201
    assert replay.status_code == 201
    assert replay.json()["slug"] == first.json()["slug"]
    assert replay.headers.get("X-Idempotent-Replay") == "true"


def test_rate_limit(client, monkeypatch):
    from urlshortener import reliability
    monkeypatch.setenv("URLSHORT_RATE_LIMIT", "2")
    monkeypatch.setenv("URLSHORT_RATE_WINDOW", "60")
    reliability._LIMITER = None
    assert client.post("/links", json={"url": "https://example.com/1"}).status_code == 201
    assert client.post("/links", json={"url": "https://example.com/2"}).status_code == 201
    third = client.post("/links", json={"url": "https://example.com/3"})
    assert third.status_code == 429
    assert "Retry-After" in third.headers


def test_concurrent_alias_creation_is_safe(client):
    from concurrent.futures import ThreadPoolExecutor
    payload = {"url": "https://example.com/race", "custom_alias": "race-alias"}
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: client.post("/links", json=payload).status_code, range(6)))
    assert results.count(201) == 1
    assert results.count(409) == 5
