"""Regression tests specifying required v1-compatible behaviour after enhancement.

These fail against the flawed v1 seed and pass once impact analysis, patches,
additive migration, and reliability controls are applied.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("URLSHORT_DB_PATH", str(tmp_path / "v1.db"))
    monkeypatch.setenv("URLSHORT_RATE_LIMIT", "1000")
    from urlshortener import reliability
    reliability._LIMITER = None
    from urlshortener.app import app
    with TestClient(app, follow_redirects=False) as c:
        yield c


def test_v1_create_and_redirect_still_work(client):
    r = client.post("/links", json={"url": "https://example.com/legacy"})
    assert r.status_code == 201
    slug = r.json()["slug"]
    redirect = client.get(f"/{slug}")
    assert redirect.status_code == 302
    assert redirect.headers["location"] == "https://example.com/legacy"


def test_v1_custom_alias_race_is_fixed(client):
    from concurrent.futures import ThreadPoolExecutor
    payload = {"url": "https://example.com/race", "custom_alias": "legacy-race"}
    with ThreadPoolExecutor(max_workers=6) as pool:
        codes = list(pool.map(lambda _: client.post("/links", json=payload).status_code, range(6)))
    assert codes.count(201) == 1
    assert codes.count(409) == 5


def test_v1_analytics_and_health_added(client):
    assert client.get("/health").status_code == 200
    slug = client.post("/links", json={"url": "https://example.com/a", "custom_alias": "legacy-a"}).json()["slug"]
    assert client.get(f"/{slug}").status_code == 302
    stats = client.get(f"/stats/{slug}")
    assert stats.status_code == 200
    assert stats.json()["clicks"] == 1
