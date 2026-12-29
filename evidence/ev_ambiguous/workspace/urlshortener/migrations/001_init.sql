CREATE TABLE IF NOT EXISTS links (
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
