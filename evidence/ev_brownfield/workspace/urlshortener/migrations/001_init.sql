-- v1 initial schema (no uniqueness constraint on slug — known defect)
CREATE TABLE IF NOT EXISTS links (
  slug TEXT NOT NULL,
  target_url TEXT NOT NULL,
  created_at TEXT NOT NULL
);
