"""Generate committed, reproducible evidence artifacts for all scenarios.

Usage:
    .venv\\Scripts\\python.exe scripts/generate_evidence.py
    .venv\\Scripts\\python.exe scripts/generate_evidence.py --llm-mode assist  # requires LLM_API_KEY

Every run uses a fresh SQLite ledger under evidence/ and exports JSON plus a
final workspace snapshot. Secrets are never written to evidence files.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any

from orchestrator.config import load_dotenv
from orchestrator.engine import Orchestrator, make_provider
from orchestrator.metrics import compute_metrics
from orchestrator.scenarios import load_scenario
from orchestrator.state import Ledger, redact

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "evidence"
DB = EVIDENCE / "evidence_ledger.db"

REVIEWER_SCRIPTS: dict[str, dict[str, dict[str, Any]]] = {
    "greenfield": {
        "release_readiness": {
            "decision": "approve",
            "reviewer": "release_manager",
            "note": "Verified green integration suite and documentation; release approved",
        }
    },
    "brownfield": {
        "schema_migration": {
            "decision": "approve",
            "reviewer": "db_reviewer",
            "note": "Reviewed impact map; approved additive migration path",
        },
        "release_readiness": {
            "decision": "approve",
            "reviewer": "release_manager",
            "note": "Verified v1 regressions and policy-denial recovery; release approved",
        },
    },
    "ambiguous": {
        "clarification": {
            "decision": "approve",
            "reviewer": "product_owner",
            "note": "Confirmed scope assumptions for smarter and safer links",
            "selected_assumptions": ["analytics", "expiry", "rate_limit", "custom_alias"],
        },
        "release_readiness": {
            "decision": "approve",
            "reviewer": "release_manager",
            "note": "Human-confirmed assumptions implemented and validated; release approved",
        },
    },
}


def _dump(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(redact(data), indent=2, default=str) + "\n", encoding="utf-8")


def _workspace_snapshot(run_id: str, dest: Path) -> None:
    src = ROOT / "artifacts" / "runs" / run_id / "workspace"
    if dest.exists():
        shutil.rmtree(dest)
    if not src.exists():
        return
    shutil.copytree(
        src,
        dest,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.db", ".pytest_cache", "STOP"),
        dirs_exist_ok=True,
    )


async def generate(llm_mode: str = "off") -> None:
    load_dotenv(ROOT / ".env")
    if llm_mode != "off" and not os.environ.get("LLM_API_KEY"):
        raise SystemExit("LLM_API_KEY is required for an LLM-assisted evidence run")

    if DB.exists():
        DB.unlink()
    for suffix in ("-wal", "-shm"):
        p = Path(str(DB) + suffix)
        if p.exists():
            p.unlink()
    ledger = Ledger(DB)

    runs: list[tuple[str, str, str]] = [
        ("ev_greenfield", "greenfield", "off"),
        ("ev_brownfield", "brownfield", "off"),
        ("ev_ambiguous", "ambiguous", "off"),
    ]
    if llm_mode != "off":
        runs.append(("ev_gemini_assisted", "greenfield", llm_mode))

    results: dict[str, dict[str, Any]] = {}
    for run_id, scenario_name, mode in runs:
        scenario = load_scenario(ROOT / "scenarios" / f"{scenario_name}.json")
        eng = Orchestrator(ledger, ROOT, provider=make_provider(mode))
        summary = await eng.run(
            scenario,
            run_id=run_id,
            llm_mode=mode,
            reviewer_script=REVIEWER_SCRIPTS[scenario_name],
        )
        out = EVIDENCE / run_id
        out.mkdir(parents=True, exist_ok=True)
        events = ledger.events(run_id)
        metrics = compute_metrics(ledger, run_id)
        _dump(out / "summary.json", summary.model_dump(mode="json"))
        _dump(out / "events.json", events)
        _dump(out / "metrics.json", metrics)
        _dump(out / "approvals.json", [a.model_dump() for a in ledger.approvals(run_id)])
        _dump(out / "policy_decisions.json", ledger.policy_decisions(run_id))
        _dump(out / "graph_versions.json", ledger.graph_versions(run_id))
        _dump(out / "artifacts.json", ledger.artifacts(run_id))
        _workspace_snapshot(run_id, out / "workspace")
        results[run_id] = {
            "scenario": scenario_name,
            "llm_mode": mode,
            "provider": summary.metadata.get("provider"),
            "status": summary.status.value,
            "graph_version": summary.graph_version,
            "events": len(events),
            "artifacts": len(ledger.artifacts(run_id)),
            "metrics": metrics,
        }
        print(
            f"{run_id}: status={summary.status.value} graph=v{summary.graph_version} "
            f"events={len(events)} retries={metrics['retry_count']} "
            f"rollbacks={metrics['rollback_count']} replans={metrics['replan_count']} "
            f"denials={metrics['policy_denial_count']} approvals={metrics['approval_count']}"
        )

    _dump(EVIDENCE / "index.json", results)
    ndjson = EVIDENCE / "ledger_events.ndjson"
    ndjson.write_text(
        "\n".join(json.dumps(redact(e), default=str) for e in ledger.all_events()) + "\n",
        encoding="utf-8",
    )
    _write_report(results)
    secret = os.environ.get("LLM_API_KEY", "")
    if secret:
        for path in EVIDENCE.rglob("*"):
            if path.is_file() and secret.encode() in path.read_bytes():
                raise SystemExit(f"SECRET LEAK detected in evidence artifact: {path}")


def _write_report(results: dict[str, dict[str, Any]]) -> None:
    rows = []
    for rid, r in results.items():
        m = r["metrics"]
        rows.append(
            f"| `{rid}` | {r['scenario']} | {r['llm_mode']} | {r['status']} | v{r['graph_version']} | "
            f"{r['events']} | {r['artifacts']} | {m['retry_count']} | {m['rollback_count']} | "
            f"{m['replan_count']} | {m['policy_denial_count']} | {m['approval_count']} | "
            f"{m['e2e_latency_seconds_p50']}s |"
        )
    report = f"""# Pre-recorded Execution Evidence

Approvals in these runs are supplied by the script to simulate reviewers.
They are not records of real people reviewing.

Generated by `scripts/generate_evidence.py` from a fresh `evidence/evidence_ledger.db`.
Each directory contains the full append-only event list, decision lineage, approval
records, policy verdicts, graph versions, artifact hashes, metrics, and the final
generated workspace. `ledger_events.ndjson` is the combined, append-only ledger.

| Run | Scenario | LLM mode | Status | Graph | Events | Artifacts | Retries | Rollbacks | Replans | Denials | Approvals | E2E p50 |
| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
{chr(10).join(rows)}

## What each run demonstrates

- **`ev_greenfield`**: parallel `core_api` / `analytics` / `reliability` branches → barrier
  sync → injected transient test failure → bounded retry (attempt 2) → 9/9 pytest passing →
  human release sign-off.
- **`ev_brownfield`**: AST impact analysis on the committed flawed v1 seed → dynamic replan
  (v2) inserting targeted verifications → injected destructive `DROP TABLE links;` probe →
  `deny_destructive_migration` policy denial → checkpoint rollback → `safe_additive_migration`
  fallback → 12/12 v1-regression + contract tests passing → human release sign-off.
- **`ev_ambiguous`**: underspecified requirement → `AMBIGUITY_DETECTED` → replan (v2) inserting
  human-gated `clarification` → human-selected assumptions → `ASSUMPTIONS_RESOLVED` → replan (v3)
  adding parallel capability branches → full suite + human release sign-off.
""" + (
        "\n- **`ev_gemini_assisted`**: Gemini via OpenAI-compatible `/chat/completions` in "
        "`assist` mode. LLM notes/decisions are schema-validated, stored with prompt/response "
        "hashes in `llm_provenance` events, and cannot override gates or policy.\n"
        if any(r.startswith("ev_gemini_assisted") for r in results)
        else ""
    ) + """
## Verification

```powershell
.venv\\Scripts\\python.exe -m pytest -q
.venv\\Scripts\\python.exe -m orchestrator.cli show ev_brownfield --events 0
```
"""
    (EVIDENCE / "README.md").write_text(report, encoding="utf-8")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--llm-mode", default="off", choices=["off", "assist", "author"])
    asyncio.run(generate(ap.parse_args().llm_mode))
