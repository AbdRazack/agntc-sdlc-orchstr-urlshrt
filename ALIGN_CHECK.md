# Alignment & Verification Check (`ORIGIN_ASK.md`)

**Date:** 2026-12-29  
**Reference:** `ORIGIN_ASK.md`  
**Repository:** `agntc-sdlc-orchstr-urlshrt`

---

## 1. Overall Assessment

The project **aligns** with the objectives, core requirements, and deliverables documented in `ORIGIN_ASK.md`. Rather than a linear script or single-shot generator, it implements a stateful, graph-driven SDLC orchestrator (`src/orchestrator/`) that uses a URL shortener workload (`urlshortener/`) to demonstrate controlled autonomy, governance, recovery, and auditability across greenfield, brownfield, and ambiguous scenarios.

---

## 2. Test & Verification Results

All automated tests and generated-service suites were executed and verified:

### Orchestrator Test Suite
Command:
```powershell
.venv\Scripts\python.exe -m pytest -v
```
- **Result:** **16/16 passed** in 51.71s (`tests/test_orchestrator.py`), with 1 `StarletteDeprecationWarning` (`TestClient` using `httpx`).
- **Coverage verified:**
  - DAG validation (cycle rejection, unknown gate rejection), topological parallel levels, and `apply_patch`
  - Gate registry and evaluation (`schema_valid`, `require_artifact`, `tests_green`, `regex_present`)
  - Policy guardrails (destructive SQL denial with `fallback_node_id`, secret detection, release gating on green tests)
  - Append-only ledger secret redaction (`AIza...`, `ghp_...`)
  - Replanner graph versioning and `supersedes` lineage (`AMBIGUITY_DETECTED`, `ASSUMPTIONS_RESOLVED`)
  - Attempt-scoped fault injection
  - End-to-end execution of all 3 scenarios (`greenfield`, `brownfield`, `ambiguous`) to `COMPLETED`
  - Kill-switch (`STOP` file) triggering `SafeStopError` and `STOPPED` status
  - LLM adapter with mocked HTTP transport (`assist` provenance, deterministic fallback on 503, `author` mode `docs/`-only path allowlist)
  - FastAPI control plane (`/api/health`, `/api/scenarios`, `/api/runs`, `/api/runs/{id}/events`, `/api/runs/{id}/metrics`, `/api/runs/{id}/artifacts/{path}`, `/api/runs/{id}/stop`, and static UI)
  - Generated brownfield workspace test execution

### Generated URL Shortener Suites (`evidence/` & `seed/`)
- **Greenfield** (`evidence/ev_greenfield/workspace/tests`): **9/9 passed** in 5.72s.
- **Brownfield** (`evidence/ev_brownfield/workspace/tests`): **12/12 passed** in 1.81s (includes v1 regression tests for concurrent custom-alias race, `/health`, and `/stats/{slug}`).
- **Ambiguous** (`evidence/ev_ambiguous/workspace/tests`): **9/9 passed** in 5.75s.
- **Flawed v1 Seed** (`seed/brownfield_v1/tests`): **3 errors** (`ImportError: cannot import name 'reliability'`), confirming the v1 seed fails regression expectations prior to brownfield orchestration.

### CLI & Evidence Ledger Verification
- `.venv\Scripts\python.exe -m orchestrator.cli doctor`: exited `0` (`python=3.13+  db=...\data\ledger.db  llm_mode=off`, deterministic fallback available; offline sandbox `ConnectError` on live LLM endpoint as expected).
- `ORCHESTRATOR_DB=evidence\evidence_ledger.db` with `orchestrator.cli list` and `orchestrator.cli show ev_brownfield --events 5`: verified all 4 pre-recorded runs (`ev_greenfield`, `ev_brownfield`, `ev_ambiguous`, `ev_gemini_assisted`) are `COMPLETED` with intact graph versions, artifacts, approvals, policy decisions, and events.

---

## 3. Alignment Against `ORIGIN_ASK.md`

| Requirement | Implementation & Evidence | Status |
| --- | --- | --- |
| **1. Requirement Understanding** | `DeterministicProvider._requirement_analysis` (`src/orchestrator/agents/deterministic.py`) normalizes intent, actors, functional/NFRs, and acceptance criteria into `docs/requirement_spec.json`; surfaces underspecification via `docs/ambiguities.json` and `AMBIGUITY_DETECTED`. | Aligned |
| **2. Task Decomposition** | Declarative DAGs in `scenarios/greenfield.json`, `scenarios/brownfield.json`, and `scenarios/ambiguous.json`; validated and topologically leveled in `src/orchestrator/graph.py`. | Aligned |
| **3. Codebase Reasoning (Brownfield)** | `_analyze_impact` (`src/orchestrator/agents/deterministic.py`) parses Python AST over `seed/brownfield_v1/`, identifies 4 concrete v1 flaws (`slug` race, non-transactional insert, missing analytics/health), writes `docs/impact_map.json`, and emits `IMPACT_DISCOVERED`. | Aligned |
| **4. Workflow Orchestration** | `Orchestrator` (`src/orchestrator/engine.py`) dispatches topological levels concurrently via `asyncio.TaskGroup` with barrier sync, entry/exit gates (`gates.py`), declarative policies (`policy.py`), human approval broker (`AWAITING_APPROVAL`), bounded retries, checkpoint rollback + `safe_additive_migration` fallback, safe-stop budgets/kill switch, versioned replanning (`replanner.py`), SQLite WAL append-only ledger (`state.py`), and ledger-derived metrics (`metrics.py`: `success_rate`, `retry_rate`, `rollback_rate`, `mttr_seconds_p50/p95`, `e2e_latency_seconds_p50/p95`, etc.). | Aligned |
| **5. Engineering Output Generation** | Produces runnable FastAPI + SQLite URL shortener (`urlshortener/`), additive SQL migrations, pytest suites, `docs/openapi.json`, `docs/ADR.md`, `docs/RUNBOOK.md`, `docs/DECISIONS.md`, `README.md`, and `release/manifest.json`. | Aligned |
| **6. Validation & Risk Control** | 5-layer controls (`docs/OPERATIONS.md`): pre-exec graph/gates/policy, post-exec AST/JSON/pytest validation + secret/SQL policy checks, rollback/fallback/safe-stop, replan change-control delta threshold, and LLM proposal sandboxing (`docs/`-only allowlist in `src/orchestrator/agents/llm.py`). | Aligned |
| **7. Controlled Autonomy** | Agents only propose artifacts and decisions; gates, policies, and human reviewers (CLI or `web/` UI) own authority and final release sign-off. | Aligned |
| **8. Final Engineering Summary & Deliverables** | Complete documentation in `README.md`, `docs/ARCHITECTURE.md`, `docs/SCENARIOS.md`, `docs/OPERATIONS.md`, and reproducible outputs in `evidence/README.md`. | Aligned |

---

## 4. Recheck of Minor Finding & Trade-offs

1. **CLI Package Resolution in `.venv` (Rechecked):**
   - An initial `orchestrator.cli doctor` call during parallel test execution failed with `ModuleNotFoundError: No module named 'orchestrator'`, but rechecking `.venv\Lib\site-packages\` confirmed `_editable_impl_sdlc_orchestrator.pth` is installed and points to `src\`, and `sys.path` includes `src\`.
   - Re-running `.venv\Scripts\python.exe -m orchestrator.cli doctor` directly (without `PYTHONPATH=src`) **succeeded with exit code 0**.
   - Note: `pyproject.toml` does not define `[project.scripts]`, so there is no `.venv\Scripts\orchestrator.exe` console script; invoking via `.venv\Scripts\python.exe -m orchestrator.cli ...` (as documented in `README.md`) is the supported path.
2. **Scoped Prototype Trade-offs** (explicitly documented in `docs/OPERATIONS.md`):
   - Single-node SQLite WAL ledger, in-memory rate limiting in the generated service, deterministic capability registry as the offline baseline, and in-flight `asyncio` approval waiters not surviving process restarts.
