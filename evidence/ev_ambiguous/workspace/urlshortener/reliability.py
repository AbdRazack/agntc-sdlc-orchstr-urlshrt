from __future__ import annotations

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
