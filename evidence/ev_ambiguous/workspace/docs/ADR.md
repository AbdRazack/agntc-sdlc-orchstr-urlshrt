# Architecture Decision Record (Generated)

## Summary
Modular FastAPI + SQLite (WAL) service with additive versioned migrations

## Components
- **app.py** — HTTP routing, transactions, error mapping
- **db.py** — Connection management and migration runner
- **schemas.py** — Strict request/response validation
- **analytics.py** — Click capture and aggregation
- **reliability.py** — Slug generation, idempotency, rate limiting

## Data Flow
POST /links -> validate -> transactional insert -> 201; GET /{slug} -> BEGIN IMMEDIATE -> check expiry -> atomic clicks+1 + click_event -> 302

## Risks & Trade-offs
- In-memory rate limiter is single-process; replace with shared store for multi-instance scale
- SQLite write throughput limits horizontal scaling; partition or move to Postgres at high volume
- Additive migrations only; destructive DDL blocked by policy
