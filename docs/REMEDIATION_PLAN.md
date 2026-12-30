# Remediation Plan: API Authorization, Artifact Path Isolation, Restart Recovery

**Repository:** `agntc-sdlc-orchstr-urlshrt`
**Referenced from:** `README.md` → `## Limitations and trade-offs`
**Status:** Design/context document for future enhancement — full remediation not yet implemented.

**Partial stopgaps already in code (2026-12-30):** the API now validates `run_id` against `^[A-Za-z0-9_-]{1,64}$` and refuses `auto_approve`/`reviewer_script` unless `ORCHESTRATOR_ALLOW_UNATTENDED=1` (`src/orchestrator/api.py`), and the engine prints the exact approve command while waiting (`src/orchestrator/engine.py`). The full measures below (token auth, `safe_join` containment + SHA-on-read + node-scoped writes, and restart/reconcile/resume) remain to do.

## Guiding decisions (confirmed)
- **Auth model:** single shared bearer token via `ORCHESTRATOR_API_TOKEN`, **opt-in** (enforced only when set) so current tests, evidence scripts, and local UI continue working unchanged. Also document the heavier multi-user alternative (per-user accounts/sessions, run ownership, RBAC) as a future step.
- **Recovery semantics:** explicit resume + reconcile — on startup reconcile orphaned in-flight runs to an interrupted state and expose `POST /api/runs/{run_id}/resume`; leave `AWAITING_APPROVAL` runs paused and resumable via the existing approval queue.

---

## Gap 1 — Insufficient API authorization

### Current state
`src/orchestrator/api.py:40-177` (`create_app`) exposes all `/api/*` routes with no authentication or authorization: `POST /api/runs` (launch, plus caller-chosen `run_id` and `llm_mode`), `POST /api/approvals/{approval_id}` (approve/reject gates), `POST /api/runs/{run_id}/stop`, artifact reads, and ledger/metrics reads. `/` and `/static` are public by design.

### Concrete remediation
1. **Config:** add `ORCHESTRATOR_API_TOKEN=` to `.env.example` and document in `docs/OPERATIONS.md` / `README.md` that it must be set when the server is reachable beyond loopback.
2. **Dependency:** in `src/orchestrator/api.py`, read the token from env (`.env` is loaded at line 46). Implement `_require_token(authorization: str | None = Header(default=None))` using `hmac.compare_digest` against `Bearer <token>`; return `401` with `WWW-Authenticate: Bearer` on missing/invalid credentials. If token is unset, install no dependency (opt-in) and log a startup warning: API authorization disabled.
3. **Scope:** attach the dependency to an `APIRouter` holding all `/api/*` routes except `/api/health` (liveness only, non-sensitive); mount `/` and `/static` without auth so the UI loads and can prompt for a token.
4. **Web UI:** add a compact token field to `web/index.html` topbar, store it in `sessionStorage` (not `localStorage`), and have `web/app.js:api()` attach `Authorization: Bearer <token>`; on `401`, clear the token, show a toast, and keep the UI usable.
5. **Tests (`tests/test_orchestrator.py`):** add cases that boot `create_app` with `ORCHESTRATOR_API_TOKEN` set and assert `401` without/wrong token, `200` with correct token on launch/approval/stop/artifacts, and unchanged behavior when token is unset.

### Optional heavier follow-up: multi-user auth
When the prototype needs multi-tenant operation: add accounts/sessions (password hashing or OIDC/OAuth2), an `owner_id` column on `runs` (`src/orchestrator/state.py:create_run`), roles `operator` / `reviewer` / `auditor`, scope run listing/reads by ownership, restrict approval decisions to `reviewer`, and bind ledger `actor` strings to authenticated identities. This needs a schema migration, session storage, and a UI login flow — deliberately out of scope for the token phase.

---

## Gap 2 — Incomplete artifact path isolation

### Current state
- `src/orchestrator/api.py:125-132` (`get_artifact`) builds `root / "artifacts" / "runs" / run_id / "workspace" / path` directly from the URL path and ledger record with no canonicalization or containment check.
- `src/orchestrator/api.py:79` accepts caller-supplied `run_id` in `StartRunRequest` (now validated against `^[A-Za-z0-9_-]{1,64}$` as a stopgap), and `api.py:164` (`stop_run`) uses `root / "artifacts" / "runs" / run_id / "STOP"` — `safe_join` containment is not yet applied across all path joins.
- `src/orchestrator/state.py:344-377` (`save_artifact`) only replaces `\` with `/`; it does not reject `..`, absolute paths, or symlinks.
- `src/orchestrator/engine.py:80-87` derives `_workspace`, `_checkpoints_dir`, and `_kill_switch` from `run_id` without validation; `copy_workspace` (checkpoint restore) has no symlink guard.

### Concrete remediation
1. **Central path utility:** add `src/orchestrator/paths.py` with:
   - `RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")` and `validate_run_id(run_id)`;
   - `safe_join(base: Path, *parts: str) -> Path` that rejects absolute parts, `..`, `.` escapes, NUL, backslashes, and Windows drive prefixes, then calls `resolve()` and verifies `resolved.is_relative_to(base.resolve())`; raises `PathEscapeError`.
2. **Adopt everywhere:** use `validate_run_id` in `api.py:start_run` and all `{run_id}` route handlers; use `safe_join` in `api.py:get_artifact` / `stop_run`, `engine.py:_workspace` / `_checkpoints_dir` / `_kill_switch`, and `state.py:save_artifact` / `create_checkpoint`. Generated `run_id` values (`new_id("run")`) already satisfy the regex.
3. **Artifact integrity on read:** in `get_artifact`, reject symlinks and verify `hashlib.sha256(actual.read_bytes()).hexdigest() == rec.sha256` before returning file content; on mismatch return `409` and emit a `artifact_integrity_mismatch` ledger event; fall back to `rec.preview` only for missing files, not on mismatch.
4. **Per-capability scoping:** give each capability a node-scoped workspace subdirectory (`ws / spec.id`) or enforce declared write-path allowlists in `apply_patch` and `copy_workspace` so a node cannot modify another node's files or checkpoint directories; reject symlinks during archive/restore.
5. **Tests:** traversal payloads (`../`, URL-encoded `%2e%2e`, `..\`, absolute paths, symlink to a file outside the run) on `/api/runs/{run_id}/artifacts/{path:path}`; malicious `run_id` in `POST /api/runs` and `/stop`; tampered artifact hash rejection; legitimate artifact reads still return `200` + `X-Artifact-SHA256`.

---

## Gap 3 — No automatic recovery of in-flight executions after restart

### Current state
`src/orchestrator/engine.py:52-78` keeps `_executed`, `_recovered`, `_steps`, `_retries`, `_denials`, `_faults`, and `_sem` in memory; `src/orchestrator/api.py:81-91` launches runs via `asyncio.create_task` with no startup reconciliation. The ledger (`src/orchestrator/state.py`) already persists run status, events, graph versions, checkpoints, approvals, and artifacts, so a restart leaves `RUNNING` / `REPLANNING` / `PAUSED` runs stranded while `AWAITING_APPROVAL` runs remain durable via the approval queue.

### Concrete remediation
1. **Status & metadata:** add `RunStatus.INTERRUPTED` in `src/orchestrator/models.py`; add an `INTERRUPTED` pill style in `web/styles.css`. Optionally add `worker_id`, `heartbeat_at`, and `recovery_attempts` columns to `runs` guarded by `PRAGMA table_info` (single-worker assumption documented; multi-worker would need a DB lease).
2. **Startup reconciliation:** add a FastAPI `lifespan` (or startup handler) in `api.py` calling `reconcile_orphaned_runs(db)`: for every run whose status is `CREATED|PLANNING|RUNNING|REPLANNING|ROLLING_BACK|PAUSED`, emit `run_interrupted` with `last_ledger_seq` and `last_checkpoint_id`, then set status `INTERRUPTED` with `paused_reason="process_restart"`. Do **not** change `AWAITING_APPROVAL` runs.
3. **Rebuild engine state from ledger:** implement `Orchestrator.resume(run_id)` that reloads the scenario from `runs.scenario`, loads the latest graph via `db.get_graph`, reconstructs `_executed` from `db.node_state` (`SUCCEEDED`), `_recovered` from `fallback_succeeded` events, counters from event types, and `_faults` from the scenario spec; restores the last checkpoint via `copy_workspace` (using Gap 2's path containment) and resumes only unfinished nodes.
4. **Resume endpoint:** `POST /api/runs/{run_id}/resume` (202) — gated by Gap 1 auth, rejects non-`INTERRUPTED` runs with `409`, atomically claims the run (`UPDATE runs SET status='RUNNING' WHERE run_id=? AND status='INTERRUPTED'`, check `rowcount == 1`) to prevent duplicate resumes, emits `run_resumed` with `from_ledger_seq` / `checkpoint_id`, and schedules `eng.resume(run_id)` in `app.state.background_tasks`.
5. **Web UI:** add a "Resume run" action next to the safe-stop control in `web/app.js` for `INTERRUPTED` runs.
6. **Tests:** simulate a crash by inserting a `RUNNING` run with `node_started` events, build a fresh `create_app` on the same ledger DB, assert `INTERRUPTED` + `run_interrupted`; call `/resume` and assert `COMPLETED` with no duplicate node execution and intact checkpoint/graph-version lineage; second `/resume` returns `409`; an `AWAITING_APPROVAL` run survives restart, accepts approval, then completes via resume.

---

## README.md change (requested pointer)

Add to `README.md` under `## Limitations and trade-offs` (lines 179–197):

```markdown
Known hardening gaps — API authorization, artifact path isolation, and
recovery of in-flight executions after restart — and their concrete
remediation steps are documented in [docs/REMEDIATION_PLAN.md](docs/REMEDIATION_PLAN.md).
```

Also add a pointer in `docs/OPERATIONS.md` known-limitations section and `ORCHESTRATOR_API_TOKEN` to `.env.example` when the plan is implemented.

## Suggested implementation order
1. **Gap 2** first (`paths.py` + containment checks) — foundational for both API and engine paths.
2. **Gap 1** second (opt-in token dependency + UI token field) — small, isolated, no impact on existing tests.
3. **Gap 3** last (status, reconciliation, resume endpoint, UI action) — depends on both above.

Each gap should land as its own commit with dedicated pytest coverage. Deterministic evidence artifacts should remain unchanged.
