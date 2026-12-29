# Operations Runbook — greenfield

## Configuration
| Variable | Default | Purpose |
|---|---|---|
| `URLSHORT_DB_PATH` | `urlshortener.db` | SQLite database file |
| `URLSHORT_RATE_LIMIT` | `60` | Requests per window per client IP |
| `URLSHORT_RATE_WINDOW` | `60` | Sliding window in seconds |
| `LOG_LEVEL` | `INFO` | Structured log level |

## Health & Metrics
- `GET /health` returns 200 when the database is reachable.
- `GET /metrics` reports `total_links` and `total_clicks`.

## Rollback Procedure
Migrations are additive and tracked in `schema_migrations`. To roll back a
deployment, restore the previous application artifact and point
`URLSHORT_DB_PATH` at the last checkpoint; additive columns remain compatible.

## Known Limitations
- In-memory rate limiting is per-process; use Redis or a shared store for multi-instance deployment.
- Click analytics are stored in local SQLite; high-volume workloads need an event pipeline.
