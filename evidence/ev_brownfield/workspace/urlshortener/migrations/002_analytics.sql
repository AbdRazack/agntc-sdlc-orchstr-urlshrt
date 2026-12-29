ALTER TABLE links ADD COLUMN clicks INTEGER NOT NULL DEFAULT 0;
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
