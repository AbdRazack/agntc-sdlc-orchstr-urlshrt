# Architecture & Governance Model

## Overview

Think of this system as an assembly line with built-in safety inspectors. Instead of letting an AI agent write everything in one blind shot, the **orchestrator** breaks the work into a dependency graph of steps (requirements, design, coding, testing, docs, and release) and runs independent steps in parallel. Before and after every step, **gates** and **policies** check that files are valid, tests pass, and no secrets or destructive database commands slip through. If something fails, the system automatically retries, rolls back to a saved checkpoint, or switches to a safe fallback—and if requirements change or are unclear, a **replanner** updates the graph cleanly. For high-impact steps (like database migrations, scope choices, or final release), the pipeline pauses for a **human reviewer** to approve or reject in the Web UI or CLI. Every action, decision, and file hash is saved in an append-only **SQLite ledger** so the entire run can be audited and measured.

## 1. Core principle

The agent never owns authority. **The graph, gates, policies, approval broker,
and ledger own authority.** Agents produce proposed artifacts and decisions;
the orchestrator decides whether those outputs may advance the run.

## 2. Domain model (`src/orchestrator/models.py`)

- `ScenarioSpec`: requirement, `GraphSpec`, `PolicyRule[]`, `FaultSpec[]`,
  optional seed workspace, execution limits.
- `GraphSpec` / `NodeSpec` / `Edge`: versioned DAG with `depends_on`, entry/exit
  gates, retry policy, checkpoint flag, approval flag, fallback target, and
  `meta.fallback_only` for branches invoked only on recovery.
- `Gate` / `GateResult`: declarative rule name + params + evidence.
- `PolicyRule` / `PolicyDecision` / `ApprovalRequest`: declarative guardrail
  evaluated outside agents at `pre_execute`, `post_execute`, `on_artifact`,
  `on_replan`; effects are `allow`, `warn`, `fallback`, `require_approval`, `deny`.
- `Event`: append-only ledger record with `seq`, `ts`, `node_id`,
  `graph_version`, `event_type`, `actor`, `decision_id`, `payload`.
- `ChangeEvent`: upstream signal (`AMBIGUITY_DETECTED`, `ASSUMPTIONS_RESOLVED`,
  `IMPACT_DISCOVERED`, `GATE_FAILURE`, `REQUIREMENT_CHANGED`) consumed by the
  Replanner.

## 3. Stateful scheduler (`engine.py`)

1. Load the latest compiled graph version from the ledger; compute topological
   levels and effective dependencies (`graph.py`).
2. Select the first level with pending non-`fallback_only` nodes.
3. Dispatch all *runnable* nodes in that level concurrently with
   `asyncio.TaskGroup` (bounded by a semaphore of 4). Nodes whose dependencies
   did not succeed emit `node_blocked` and wait. This gives parallel paths plus
   barrier synchronization.
4. For each node, in order:
   - `node_ready`; emit `decision_id` for lineage.
   - **Entry gates** (`evaluate_gates`); failure → failure handler.
   - **Pre-execute policies**; `deny` → failure handler,
     `require_approval` → pause and wait for a human approval.
   - **Node-level approval** (`approval_required`) → pause and wait.
   - **Checkpoint** (`checkpoint=true`) → copy workspace snapshot + record
     `checkpoint_created` with ledger sequence.
   - **Bounded retry loop** (`retry_policy.max_attempts`): call provider, write
     produced files atomically with SHA-256 ledger records, evaluate **exit
     gates** and **post-execute / on-artifact policies**, record decisions and
     LLM provenance, emit `node_succeeded`, then process change events.
   - On exhausted attempts or policy denial → `_handle_failure`.
5. `_handle_failure`:
   - restore the latest approved checkpoint (`checkpoint_restored`);
   - if a fallback node exists (from the node spec or policy evidence), invoke
     it (`fallback_invoked` → `safe_additive_migration` → `fallback_succeeded`)
     and emit a `GATE_FAILURE` change event;
   - otherwise emit `node_rolled_back`, `run_failed`, and raise `SafeStopError`.
6. `SafeStopError` is unwrapped from `ExceptionGroup` and persisted as
   `safe_stop_triggered` + `STOPPED`/`FAILED`.

### Approval broker

`AWAITING_APPROVAL` is a persisted run status. Approval requests live in the
SQLite `approvals` table and appear in the Web UI and `orchestrator approve` CLI.
The engine polls with configurable `poll_interval` until `APPROVED`/`REJECTED`
or `approval_timeout` (safe-stop). Evidence scripts provide a `reviewer_script`
that resolves approvals with explicit reviewer names and notes; interactive runs
resolve them via the UI/CLI. `approval_resolved` events carry actor, decision,
and note, preserving decision lineage.

### Safe-stop controls

- Kill-switch file `artifacts/runs/<run_id>/STOP` (`POST /api/runs/{id}/stop` or
  Web UI button).
- Budgets: `max_steps`, `max_wall_time_s`, `max_retries`, `max_policy_denials`.
- Every trigger is emitted to the ledger before halting.

## 4. Dynamic replanning (`replanner.py`, `graph.py`)

Change events do not mutate graph history. `Replanner.plan()` returns a
`GraphPatch` validated by `apply_patch()` as **graph v(n+1)** with
`supersedes=v(n)` and `change_reason`. The ledger stores all graph versions and
the patch JSON, so the exact structural evolution is reconstructable.

| Change event | Structural response |
| --- | --- |
| `AMBIGUITY_DETECTED` | Insert human-gated `clarification`; rewire `requirement_analysis → clarification → architecture` |
| `ASSUMPTIONS_RESOLVED` | Insert one parallel capability branch per human-selected assumption, joined at the test barrier |
| `IMPACT_DISCOVERED` | Insert `verify_<module>` targeted regression nodes after the migration barrier |
| `GATE_FAILURE` | Record fallback routing; no structural mutation when retry/rollback handled it |
| `REQUIREMENT_CHANGED` | Insert `requirement_reanalysis` |

Large structural deltas (`> max_structural_delta`) trigger the
`change_control_replan_threshold` policy → human approval before committing the
new graph.

## 5. Gate & policy catalog

**Gates** (`gates.py`, registered by name): `always_pass`, `require_artifact`,
`require_decision`, `require_approval`, `tests_green`, `schema_valid`,
`regex_present`, `no_open_findings`. `schema_valid` parses every Python file
with `ast.parse` and every JSON file with `json.loads`. `tests_green` executes
generated pytest suites in a subprocess with `PYTHONPATH=<workspace>`.

**Default policies** (`policy.py`):

| Rule | Stage | Effect |
| --- | --- | --- |
| `deny_secret_in_artifact` | `on_artifact` | `deny` (fallback: none) |
| `deny_destructive_migration` | `on_artifact` (`*.sql`) | `deny` + `fallback_node_id=safe_additive_migration` |
| `require_approval_for_migration` | `pre_execute` | `require_approval` |
| `require_approval_for_assumptions` | `pre_execute` | `require_approval` |
| `require_approval_for_release` | `pre_execute` | `require_approval` |
| `require_tests_before_release` | `pre_execute` | `deny` when `tests_green` is false |
| `change_control_replan_threshold` | `on_replan` | `require_approval` when `structural_delta > 3` |

## 6. Ledger & metrics (`state.py`, `metrics.py`)

SQLite in WAL mode stores runs, append-only events, artifacts (SHA-256 +
producer + graph version + preview), checkpoints, approvals, graph versions,
and policy decisions. Metrics are **derived exclusively from ledger events**:

- `success_rate` — completed runs / finished runs
- `retry_count`, `retry_rate` — `node_retrying` frequency
- `rollback_count`, `rollback_rate` — `checkpoint_restored` frequency
- `fallback_count` — `fallback_invoked` events
- `replan_count`, `e2e_latency_seconds_p50/p95` — graph evolution and run duration
- `mttr_seconds_p50/p95` — time from `node_failed`, `gate_failed`, or `policy_denied`
  to recovery (`checkpoint_restored`, `fallback_succeeded`, or `node_succeeded`) in the same run
- `approval_wait_seconds_p50`, `approval_count`, `safe_stop_count`,
  `policy_denial_count`, `stage_latency_seconds_p50`

## 7. Agent providers

- `DeterministicProvider` (`agents/deterministic.py`): composes vetted artifacts
  from `agents/capabilities/{service,tests,docs,features}.py` by role and
  capability; performs AST-based impact analysis for brownfield reasoning;
  executes pytest and OpenAPI generation in subprocesses.
- `LLMProvider` (`agents/llm.py`): wraps the deterministic provider, calls an
  OpenAI-compatible `/chat/completions` endpoint (tested with Gemini), validates
  JSON/AST/secrets/destructive SQL in proposals, records `llm_provenance`
  (model, prompt/response SHA-256, token usage, latency), and falls back to the
  deterministic provider on any API failure. In `assist` mode (recommended),
  LLM notes become `docs/llm_review.md` and decisions are prefixed `llm:`;
  `author` mode additionally accepts validated `proposed_files` restricted to
  `docs/` by a code-enforced path allowlist, under the same gates/policy as
  deterministic output.

## 8. Control plane, CLI & Web UI (`api.py`, `cli.py`, `web/`)

- **CLI (`cli.py`):** Provides `run`, `list`, `show`, `approve`, `metrics`,
  `doctor` (environment + LLM `/models` connectivity check), and `serve`.
- **FastAPI Control Plane (`api.py`):** Runs scenarios asynchronously via
  `asyncio.create_task` and exposes `/api/health`, `/api/scenarios`, `/api/runs`,
  `/api/runs/{id}`, `/api/runs/{id}/events`, `/api/runs/{id}/artifacts/{path}`,
  `/api/runs/{id}/metrics`, `/api/metrics`, `/api/approvals`,
  `POST /api/approvals/{id}`, and `POST /api/runs/{id}/stop` (writes the `STOP`
  kill-switch file).
- **Zero-build Web UI (`web/index.html`, `web/app.js`, `web/styles.css`):**
  Vanilla HTML/CSS/JS dashboard polling every 2.5 seconds across five tabs:
  *Dependency Graph*, *Approvals*, *Audit Ledger*, *Artifacts*, and
  *Reliability Metrics*. The *Approvals* tab tracks an `approvalSignature` to
  avoid redundant DOM re-renders while polling and preserves reviewer/note/assumption
  drafts and input focus (`approvalDrafts`) across updates. The **Safe-stop run**
  button is enabled only while a run is active or waiting (including
  `AWAITING_APPROVAL`, where `_wait_approval` also checks the kill switch) and
  disables itself once clicked.
