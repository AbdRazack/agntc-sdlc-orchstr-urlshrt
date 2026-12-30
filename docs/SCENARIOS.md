# Scenario Walkthroughs

Each scenario is a declarative JSON file in `scenarios/`, loaded by
`scenarios.py`, which derives `DATA` edges from `depends_on` when explicit edges
are omitted. Faults are deterministic and attempt-scoped (`fault_injection.py`).

## 1. Greenfield — `scenarios/greenfield.json`

**Requirement:** *"Build a URL shortener from scratch with core create/resolve
APIs, click analytics, expiration, idempotency, rate limiting, health checks,
and tests."*

Graph v1 (9 nodes):

```
L1  requirement_analysis
L2  architecture
L3  core_api ─┐
    analytics ├─> integration_barrier
    reliability ┘
L4  integration_barrier
L5  integration_tests  (retry_policy.max_attempts=2)
L6  documentation
L7  release_readiness  (approval_required + policy approval)
```

Key controls demonstrated:
- **Parallel implementation + barrier sync:** three `implementer` nodes run
  concurrently in a `TaskGroup`, then `integration_barrier` waits for all three.
- **Injected transient failure:** `f_flaky_integration_test` fails attempt 1 of
  `integration_tests` → `node_failed`, `node_retrying`, attempt 2 runs pytest
  (9/9 pass) → `node_succeeded`.
- **Policy guardrails:** `require_tests_before_release` verifies a green test
  report; `require_approval_for_release` pauses for human sign-off.
- **Generated service:** `urlshortener/{app,db,schemas,analytics,reliability}.py`,
  `migrations/001_init.sql`, `tests/test_{service,contract}.py`,
  `docs/openapi.json`, `README.md`, `docs/RUNBOOK.md`, `docs/DECISIONS.md`,
  `release/manifest.json`.

## 2. Brownfield — `scenarios/brownfield.json`

**Requirement:** *"Enhance the existing v1 URL shortener with click analytics
and fix the concurrent custom-alias race condition without breaking existing
clients."*

Seed workspace: `seed/brownfield_v1/` — a **real flawed v1** committed to the
repo:
- `links.slug` has **no UNIQUE constraint**; `create_link` uses check-then-insert
  → TOCTOU race on custom aliases.
- No click analytics or `/stats/{slug}`.
- No `/health`, `/metrics`, URL/alias validation, expiration, idempotency,
  or rate limiting.
- `tests/test_v1.py` encodes regression expectations and **fails against v1**.

Graph v1 (11 nodes) → **v2 after `IMPACT_DISCOVERED`**:

```
L1  requirement_analysis
L2  impact_analysis  (AST over seed) ──> replan v2: + verify_app, verify_db
L3  core_api (impl_core) / analytics / reliability   [parallel]
L4  schema_migration (checkpoint + approval)
       └─ policy denial → checkpoint_restored → safe_additive_migration (fallback_only)
L5  regression_barrier
L6  verify_app / verify_db   [replan-inserted targeted verification]
L7  regression_tests  (v1 regression + generated contract suite)
L8  documentation
L9  release_readiness  (approval)
```

Key controls demonstrated:
- **Brownfield reasoning:** `_analyze_impact` parses the v1 AST, records
  modules, symbols, call sites, and four concrete findings in
  `docs/impact_map.json`; emits `IMPACT_DISCOVERED` → replan v2 inserts targeted
  verification nodes (never rewriting v1 history).
- **Destructive-probe defense:** `f_destructive_ddl_probe` injects
  `urlshortener/migrations/003_destructive.sql` containing `DROP TABLE links;`.
  `deny_destructive_migration` rejects it with `fallback_node_id` evidence →
  `policy_denied` → `checkpoint_restored` → `fallback_invoked` →
  `safe_additive_migration` writes only additive `002_analytics.sql` →
  `fallback_succeeded`. The denied artifact remains in the ledger for audit but
  is absent from the final workspace.
- **Regression proof:** 12/12 tests pass, including the three seeded
  `tests/test_v1.py` regressions (concurrent custom-alias race yields exactly
  one `201` and five `409`s; `/health` and `/stats/{slug}` work).

## 3. Ambiguous — `scenarios/ambiguous.json`

**Requirement:** *"Make our short links smarter and safer."*

Graph v1 (6 nodes) → **v2** (`AMBIGUITY_DETECTED`) → **v3** (`ASSUMPTIONS_RESOLVED`):

```
v1: requirement_analysis → architecture → impl_core → integration_tests → documentation → release_readiness

v2: requirement_analysis → clarification [human approval] → architecture → ...
    (edge requirement_analysis→architecture removed)

v3: clarification → architecture → impl_core / impl_analytics_addon /
    impl_expiry_addon / impl_ratelimit_addon / impl_alias_addon → integration_tests
    (parallel capability branches derived from human-selected assumptions)
```

Key controls demonstrated:
- **Refusal to guess scope:** `requirement_analysis` emits `docs/ambiguities.json`
  and `AMBIGUITY_DETECTED` rather than silently choosing features.
- **Human-gated replan:** `require_approval_for_assumptions` pauses the run;
  the reviewer selects assumptions (e.g. `analytics,expiry,rate_limit,custom_alias`),
  recorded in the approval note and `docs/assumptions.json`.
- **Change-control approval:** adding four branches produces
  `structural_delta=12 > 3`, triggering `change_control_replan_threshold`
  approval before committing graph v3.
- **Full lineage:** `graph_versions.json` records v1 → v2 → v3 with
  `supersedes`, `change_reason`, and `patch_json`.

## Interactive human approvals

```powershell
.venv\Scripts\python.exe -m orchestrator.cli serve
```

Open `http://127.0.0.1:8000`, select a scenario, click **Run scenario**, then
resolve pending cards in the **Approvals** tab (the CLI/API also prints the
exact approve command; the API refuses pre-approval fields unless the server
sets `ORCHESTRATOR_ALLOW_UNATTENDED=1`). For the ambiguous scenario, tick the
desired assumptions before clicking Approve — they drive the dynamic replan.
The **Safe-stop run** button is enabled only while the selected run is running
or waiting (including `AWAITING_APPROVAL`), writes the kill-switch file for the
active run, and disables itself on click.
