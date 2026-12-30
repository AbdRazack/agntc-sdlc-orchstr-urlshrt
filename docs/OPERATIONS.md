# Operations, Reliability & Engineering Summary

## Overview

This document is the practical handbook and engineering wrap-up for running and evaluating the orchestrator. It covers:

- **Setup:** How to install dependencies, run tests, launch the Web UI, and regenerate evidence, plus where local runtime files live.
- **Reliability metrics:** Plain definitions of how success rate, retries, rollbacks, fallbacks, replans, MTTR, and latency are calculated from the audit ledger.
- **Validation & risk control:** The five layers of safety checks that protect code, data, and secrets before, during, and after each run.
- **Known limitations & trade-offs:** Honest notes on what was simplified for this single-node prototype (like SQLite storage and in-memory rate limiting) and why.
- **Assumptions:** Explicit scope and environment assumptions behind the prototype.
- **Final assessment:** A concise summary of what the prototype proves end-to-end.

## Setup

```powershell
uv sync --python 3.13
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -m orchestrator.cli serve
```

Runtime state lives in `data/ledger.db` (gitignored) and
`artifacts/runs/<run_id>/{workspace,checkpoints,STOP}` (gitignored). Committed
evidence is regenerated into `evidence/` by
`.venv\Scripts\python.exe scripts/generate_evidence.py`; adding
`--llm-mode assist` also generates the Gemini-assisted run
(`evidence/ev_gemini_assisted/`) when `LLM_API_KEY` is configured in `.env`.
See [docs/LLM_MODE.md](LLM_MODE.md) for mode details.

## Reliability metric definitions

All metrics are derived from the append-only ledger by `metrics.py` (matching
[docs/ARCHITECTURE.md](ARCHITECTURE.md) §6):

| Metric | Definition |
| --- | --- |
| `success_rate` | `COMPLETED` / (`COMPLETED` + `FAILED` + `STOPPED`) runs |
| `retry_count`, `retry_rate` | `node_retrying` events and retries / `node_started` events |
| `rollback_count`, `rollback_rate` | `checkpoint_restored` events and rollbacks / runs |
| `fallback_count` | `fallback_invoked` events (orchestrator recovery nodes) |
| `replan_count` | `replan_committed` events (graph version increments) |
| `e2e_latency_seconds_p50/p95` | `run_created` → terminal event duration distribution |
| `mttr_seconds_p50/p95`, `mttr_samples` | Time from `node_failed`, `gate_failed`, or a policy denial to recovery (`checkpoint_restored`, `fallback_succeeded`, or `node_succeeded`) in the same run |
| `approval_wait_seconds_p50` | Time from `approval_requested` to `approval_resolved` |
| `stage_latency_seconds_p50` | Median `node_started` → terminal node event duration per node id |
| `policy_denial_count` | `policy_evaluated` events with `effect: deny` |
| `safe_stop_count` | `safe_stop_triggered` events |

**Two distinct fallback concepts:** `fallback_count` measures **orchestrator-level**
recovery (`fallback_invoked` → `checkpoint_restored` → `safe_additive_migration`),
as in `ev_brownfield`. An LLM API error instead produces an **agent-level**
`llm_provenance` event with `validation: fallback_deterministic` (see
`ev_gemini_assisted`), where the node succeeds via the deterministic provider
without rollback. The two are intentionally counted separately.

## Validation and risk control

1. **Pre-execution:** graph validation (cycles, unknown nodes/gates,
   fallback targets), entry gates, pre-execute policies, approval checkpoints.
2. **Post-execution:** exit gates (`schema_valid` AST/JSON parse, `tests_green`
   real pytest subprocess, `require_artifact`, `regex_present`,
   `no_open_findings`), artifact policies (secret detection, destructive SQL
   denial), SHA-256 artifact ledger.
3. **Recovery:** bounded retries with backoff, checkpoint rollback,
   `fallback_only` safe-migration branch, safe-stop kill switch and budgets.
4. **Change control:** dynamic replans are versioned (`supersedes`), validated
   before commit, and gated by approval when structural delta exceeds budget.
5. **Controlled autonomy:** LLM output is untrusted; in both `assist` and
   `author` modes it cannot write production code (`author` proposals are
   restricted to `docs/` by a code-enforced path allowlist), cannot bypass
   gates/policy, and has no access to secrets in the ledger (recursive redaction).

## Known limitations

- **Predefined scenarios only:** the orchestrator runs three built-in scenarios;
  it does not yet accept a free-text requirement.
- **Default-mode reasoning is rule based:** ambiguity detection and brownfield
  findings are deterministic/predefined; the optional LLM writes notes and docs,
  not application code or database changes.
- **No API authentication:** the control plane has no auth (API pre-approval is
  refused unless `ORCHESTRATOR_ALLOW_UNATTENDED=1`, and `run_id` is pattern-
  validated as a stopgap); run on localhost only. See
  [REMEDIATION_PLAN.md](REMEDIATION_PLAN.md).
- **Demo metrics, not production SLOs:** metrics come from single demo runs with
  injected faults, not production use.
- **Generated service URL validation gap:** the generated shortener validates
  `http/https` but does not block localhost or private IP destinations.
- **In-memory rate limiting** in the generated service is single-process; a
  multi-instance deployment needs a shared store (Redis) and atomic counters.
- **SQLite storage** is appropriate for a single-node prototype; horizontal
  scale would require Postgres and transactional migration tooling.
- **Deterministic capability registry**: the default provider composes vetted
  implementations by role/capability rather than freestyle code generation.
  This trades openness for reproducibility and safety; extending the registry
  is the intended path to new capabilities.
- **LLM proposals** are reviewed notes + bounded decisions (`assist`) or
  validated `docs/` artifacts (`author`); they are not trusted to author
  database or API code.
- **Approval broker persistence**: approvals survive process restarts in SQLite,
  but the in-flight `asyncio` task waiting on an approval does not; in a
  production deployment, resume pending runs from the ledger on startup.
- **Concurrency isolation**: parallel nodes share one workspace; generated
  capabilities write disjoint file sets, and verification nodes are scheduled
  after barriers to avoid test interference.

## Trade-offs

| Decision | Benefit | Cost |
| --- | --- | --- |
| Graph + declarative policies outside agents | Auditability, predictable guardrails | Less open-ended agent improvisation |
| Deterministic default provider | Offline-reproducible evidence, zero API spend | Capability coverage bounded by registry |
| SQLite WAL append-only ledger | Zero external services, transparent metrics | Single-writer throughput ceiling |
| Zero-build vanilla UI | Instant startup, no dependency chain | Limited rich interactivity |
| Versioned replans instead of mutating graph | Full lineage and rollback reasoning | More complex scheduler loop |

## Assumptions

- **Ambiguous requirements are not guessed:** for *"Make our short links smarter
  and safer,"* the orchestrator pauses for a human to select scope assumptions
  (`analytics`, `expiry`, `rate_limit`, `custom_alias`), persisted in
  `docs/assumptions.json` and the approval record, then dynamically replans
  parallel capability branches (graph v3). See [docs/SCENARIOS.md](SCENARIOS.md).
- **Single-node prototype:** SQLite WAL, local filesystem workspaces, and an
  in-process `asyncio` scheduler are assumed sufficient for demonstration;
  multi-instance scaling is called out under Known limitations.
- **Deterministic default:** the offline capability composer is the baseline so
  committed evidence is reproducible without network access or API spend;
  optional Gemini assist/author enhances review under the same governance.
- **Human reviewers:** interactive runs use the Web UI or CLI approval broker;
  committed evidence uses `reviewer_script` entries that simulate named human
  reviewers with explicit decisions and notes (no autonomous self-approval).
- **Secrets stay local:** `LLM_API_KEY` is supplied through a gitignored `.env`
  for assisted runs and is never committed or written into evidence exports.

## Final engineering assessment

The prototype demonstrates that stateful orchestration adds concrete value over
single-shot generation: brownfield AST impact analysis discovers real v1 defects
and triggers a replan; a destructive migration is caught by policy and recovered
through checkpoint rollback plus an additive fallback; an ambiguous request is
refused for silent scope assumptions and resolved only after human sign-off;
and every decision, artifact hash, gate verdict, and approval is reconstructable
from one ledger. The remaining gaps are scaling, durable task resumption, API
authorization, and full artifact-path hardening (see
[REMEDIATION_PLAN.md](REMEDIATION_PLAN.md)), not the core governance or
observability model.
