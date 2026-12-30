# Governed, Stateful Agentic SDLC Orchestrator

A working prototype that orchestrates the design, implementation, verification, and
release of a **URL shortener service** through an explicit, inspectable dependency
graph — with entry/exit gates, declarative policy guardrails, human approvals,
dynamic re-planning, bounded retries, fallback + checkpoint rollback, safe-stop
controls, an append-only audit ledger, and ledger-derived reliability metrics.

The orchestrator is the product. The URL shortener is a realistic workload used to
prove that autonomy stays **controlled, observable, and recoverable** across
greenfield, brownfield, and ambiguous requirements.

> **Assignment deliverable:** public repository demonstrating requirement
> understanding, task decomposition, brownfield codebase reasoning, non-linear
> stateful workflow orchestration, production-quality engineering output,
> validation/risk control, controlled autonomy, and an engineering summary.

---

## Quick start

Requires **Python 3.13+** and `uv` (or standard `venv`/`pip`).

```powershell
# 1. Install (editable) and create the virtual environment
uv sync --python 3.13

# 2. Run the three scenarios (offline, fully deterministic)
.venv\Scripts\python.exe -m orchestrator.cli run --scenario greenfield
.venv\Scripts\python.exe -m orchestrator.cli run --scenario brownfield
.venv\Scripts\python.exe -m orchestrator.cli run --scenario ambiguous

# 3. Launch the Web UI control plane + API
.venv\Scripts\python.exe -m orchestrator.cli serve
# open http://127.0.0.1:8000

# 4. Run the test suite
.venv\Scripts\python.exe -m pytest -q
```

Scenarios pause at human approval checkpoints. The terminal prints the command
to run in a second terminal to approve or reject. The API refuses `auto_approve`
and `reviewer_script` unless the server sets `ORCHESTRATOR_ALLOW_UNATTENDED=1`.
For unattended reproduction pass `--auto-approve`, or supply
`--reviewer-script path/to/script.json` to simulate named reviewers with explicit
decisions (used by `scripts/generate_evidence.py`). With the Web UI, approve each
checkpoint in the **Approvals** tab to exercise real human-in-the-loop control.

Optional LLM assist (Gemini via OpenAI-compatible API — key never committed):

```powershell
copy .env.example .env        # fill in LLM_API_KEY; default model: gemini-flash-lite-latest
.venv\Scripts\python.exe -m orchestrator.cli doctor
.venv\Scripts\python.exe -m orchestrator.cli run --scenario greenfield --llm-mode assist
```

---

## Architecture at a glance

```
                       ScenarioSpec (JSON graph + policies + faults)
                                          │
                     ┌────────────────────▼─────────────────────┐
                     │  Orchestrator (async DAG scheduler)      │
                     │  • level-topological parallel dispatch   │
                     │  • barrier synchronization               │
                     │  • entry/exit gates (gates.py)           │
                     │  • policy engine (pre/post/on_artifact/  │
                     │    on_replan)                            │
                     │  • approval broker (pause + resume)      │
                     │  • retries / fallback / checkpoint       │
                     │    rollback / safe-stop budgets          │
                     │  • change events → Replanner → v(n+1)    │
                     └───────┬─────────────┬──────────────┬─────┘
                             │             │              │
                    AgentProvider    Artifact store    SQLite WAL ledger
                    ├─ Deterministic  (sha256)         (append-only events,
                    │  capability composer              approvals, artifacts,
                    └─ LLMProvider (optional,           checkpoints, policies,
                       untrusted proposal)              graph versions)
                                                             │
                                        FastAPI control plane + zero-build Web UI
                                        (DAG view, approvals, ledger, artifacts, metrics)
```

- **Hybrid agents by default:** the deterministic capability-composer is the
  default provider, so every scenario is reproducible offline. The optional
  Gemini adapter (`LLM_MODE=off|assist|author`) is a *proposal engine*: its
  output is JSON-validated, AST/JSON syntax-checked, gated, policy-reviewed,
  logged with prompt/response hashes, and never allowed to bypass a gate. Any
  API error falls back to the deterministic provider.
- **Zero-build UI:** vanilla HTML/CSS/JS served by FastAPI; no npm or bundler.
- **Real engineering output:** generated artifacts include a runnable FastAPI
  service, additive SQL migrations, pytest suites, OpenAPI spec, ADR, README,
  runbook, decision log, and release manifest.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full state machine and
governance model.

---

## Three scenarios

| Scenario | Requirement | What is exercised |
| --- | --- | --- |
| `greenfield` | Build a URL shortener from scratch | Parallel `core_api` / `analytics` / `reliability` branches, barrier sync, injected transient test failure → bounded retry, 9/9 pytest, human release sign-off |
| `brownfield` | Enhance real flawed **v1** seed with analytics + fix alias race | AST impact analysis on `seed/brownfield_v1`, dynamic replan (v2) inserting targeted verification, injected `DROP TABLE links;` → policy denial → checkpoint rollback → additive fallback → 12/12 v1-regression + contract tests, human sign-off |
| `ambiguous` | *"Make our short links smarter and safer."* | `AMBIGUITY_DETECTED` → replan (v2) inserting human-gated clarification → human-selected assumptions → `ASSUMPTIONS_RESOLVED` → replan (v3) adding parallel capability branches → full suite + human sign-off |

Full event-by-event walkthroughs live in [docs/SCENARIOS.md](docs/SCENARIOS.md).

---

## Pre-recorded evidence

[`evidence/README.md`](evidence/README.md) summarizes committed, reproducible runs
generated by `scripts/generate_evidence.py` from a fresh ledger:

- `evidence/ev_greenfield/` — retry + release approval
- `evidence/ev_brownfield/` — policy denial + rollback + fallback + replan + regressions
- `evidence/ev_ambiguous/` — two dynamic replans + human assumption selection
- `evidence/ev_gemini_assisted/` — Gemini-assisted run (`gemini-flash-lite-latest`, `assist` mode) with 9 `llm_provenance` events, including a real transient HTTP error handled by per-node deterministic fallback

Each run directory contains `summary.json`, `events.json`, `metrics.json`,
`approvals.json`, `policy_decisions.json`, `graph_versions.json`,
`artifacts.json`, and the final `workspace/` snapshot. Regenerate with:

```powershell
.venv\Scripts\python.exe scripts/generate_evidence.py
# with an LLM_API_KEY configured in .env:
.venv\Scripts\python.exe scripts/generate_evidence.py --llm-mode assist
```

---

## CLI reference

```powershell
orchestrator run --scenario {greenfield,brownfield,ambiguous}
                 [--llm-mode off|assist|author] [--auto-approve]
                 [--reviewer-script file.json] [--run-id ID] [--json]
orchestrator list [--json]
orchestrator show RUN_ID [--events N]         # graph, approvals, policy, metrics
orchestrator approve APPROVAL_ID [--decision approve|reject]
                 [--reviewer NAME] [--note TEXT] [--assumptions a,b,c]
orchestrator metrics [--run-id RUN_ID]
orchestrator doctor                            # environment + LLM connectivity
orchestrator serve [--host 127.0.0.1] [--port 8000]
```

HTTP endpoints: `GET /api/health`, `/api/scenarios`, `/api/runs`,
`/api/runs/{id}`, `/api/runs/{id}/events`, `/api/runs/{id}/artifacts/{path}`,
`/api/runs/{id}/metrics`, `/api/metrics`, `/api/approvals`,
`POST /api/runs`, `POST /api/approvals/{id}`, `POST /api/runs/{id}/stop`.

---

## Testing approach

`pytest` (18 tests in `tests/test_orchestrator.py`) covers:

- graph validation (cycles, unknown gates, unknown dependencies, apply_patch)
- gate registry and evaluation, policy deny/approval/secret-detection rules
- secret redaction in the append-only ledger
- replanning version lineage, attempt-scoped fault injection
- all three full end-to-end scenarios (including artifact hashes, approvals,
  retries, rollback, fallback, replans, and v1 regression suite passing)
- safe-stop kill switch
- LLM adapter with mocked HTTP transport (proposal acceptance, `docs/` path
  allowlist, deterministic fallback on API failure, provenance)
- FastAPI control-plane endpoints and zero-build UI assets

Generated tests are also executed by the orchestrator inside `test_engineer`
nodes in an isolated subprocess with `PYTHONPATH` pointed at the run workspace.

---

## Limitations and trade-offs

- It runs three predefined scenarios; it does not yet accept a free-text requirement.
- In the default mode, ambiguity detection and brownfield findings are rule based
  or predefined. The optional LLM writes notes and docs, not application code.
- The API has no authentication: run it on localhost only.
- Metrics come from single demo runs with injected faults, not from production use.
- The generated shortener does not block links to localhost or private IP addresses.

See [docs/OPERATIONS.md](docs/OPERATIONS.md) for the full engineering summary,
including known limitations (single-process in-memory rate limiter, SQLite write
scaling, LLM proposal scope, deterministic capability registry), trade-offs, and
reliability metric definitions.

Known hardening gaps — API authorization, artifact path isolation, and recovery
of in-flight executions after restart — and their concrete remediation steps are
documented in [docs/REMEDIATION_PLAN.md](docs/REMEDIATION_PLAN.md).

## Security

Secrets are never committed: `.env` is gitignored, `.env.example` is shipped,
the ledger recursively redacts credential-like patterns before persistence, and
both the policy engine and LLM proposal validator reject secret-like strings in
generated artifacts. Tests explicitly assert redaction.
