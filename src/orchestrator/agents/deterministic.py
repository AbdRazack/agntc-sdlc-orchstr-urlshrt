"""Deterministic, capability-composing agent provider.

Produces real, runnable engineering artifacts from a vetted capability registry.
This is the default provider: reproducible offline, with no LLM dependency.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

from ..models import AgentContext, AgentResult, ChangeEvent, new_id
from . import capabilities


def _run_pytest(workspace: Path, target: str = "tests") -> dict[str, object]:
    import os

    env = os.environ.copy()
    env["PYTHONPATH"] = str(workspace)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "--tb=short", target],
            cwd=str(workspace),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        out = proc.stdout + "\n" + proc.stderr
    except subprocess.TimeoutExpired as exc:
        return {"passed": False, "failed": 1, "exit_code": 124, "output": str(exc)[:2000]}
    passed = re.findall(r"(\d+) passed", out)
    failed = re.findall(r"(\d+) failed", out)
    errors = re.findall(r"(\d+) error", out)
    return {
        "passed": proc.returncode == 0,
        "passed_count": sum(int(x) for x in passed),
        "failed": sum(int(x) for x in failed) + sum(int(x) for x in errors),
        "exit_code": proc.returncode,
        "output": out[-4000:],
    }


def _run_openapi(workspace: Path) -> dict[str, object] | None:
    import os

    env = os.environ.copy()
    env["PYTHONPATH"] = str(workspace)
    code = "import json; from urlshortener.app import app; print(json.dumps(app.openapi()))"
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code], cwd=str(workspace), env=env,
            capture_output=True, text=True, timeout=30,
        )
        if proc.returncode == 0:
            return json.loads(proc.stdout.strip().splitlines()[-1])
    except (subprocess.TimeoutExpired, ValueError, IndexError):
        pass
    return None


def _analyze_impact(files: dict[str, str]) -> tuple[dict[str, object], list[str]]:
    """AST-based codebase reasoning for brownfield scenarios."""
    modules: list[str] = []
    symbols: dict[str, list[str]] = {}
    call_sites: dict[str, int] = {}
    for path, content in files.items():
        if not path.endswith(".py"):
            continue
        modules.append(path)
        try:
            tree = ast.parse(content, filename=path)
        except SyntaxError:
            continue
        defs: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                defs.append(node.name)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                name = node.func.attr
                call_sites[name] = call_sites.get(name, 0) + 1
        symbols[path] = defs
    findings = [
        "v1 links table lacks a UNIQUE constraint on slug (TOCTOU race)",
        "v1 create_link performs SELECT-then-INSERT without a transaction",
        "v1 resolve_link performs no analytics capture and no expiry check",
        "v1 has no /health, /stats/{slug}, rate limiting, or input validation",
    ]
    return {
        "modules": modules,
        "symbols": symbols,
        "call_sites": call_sites,
        "findings": findings,
        "impact_summary": "app.py, db.py, schemas.py require patches; additive migration needed",
    }, findings


class DeterministicProvider:
    provider_name = "deterministic-capability-composer"

    def execute(self, ctx: AgentContext) -> AgentResult:
        role_map = {
            "requirement_analyst": self._requirement_analysis,
            "clarification_agent": self._clarification,
            "architect": self._architecture,
            "impact_analyzer": self._impact_analysis,
            "implementer": self._implement,
            "test_engineer": self._tests,
            "docs_writer": self._docs,
            "release_reviewer": self._release,
            "barrier": self._barrier,
        }
        return role_map[ctx.role](ctx)

    # --------------------------------------------------------------- roles
    def _requirement_analysis(self, ctx: AgentContext) -> AgentResult:
        ambiguous = ctx.scenario == "ambiguous" or "smarter" in ctx.requirement.lower()
        spec = {
            "intent": "Deliver a reliable, observable URL shortener service with governed SDLC evidence",
            "actors": ["client", "end-user", "reviewer"],
            "functional": [
                "Create short links from absolute http(s) URLs",
                "Resolve short links via 302 redirect",
                "Capture and query click analytics",
                "Expose health and operational metrics",
            ],
            "non_functional": [
                "Atomic redirect counting under concurrency",
                "No duplicate custom aliases",
                "Input validation and abuse rate limiting",
                "Additive, non-destructive schema changes",
            ],
            "acceptance_criteria": [
                "POST /links returns 201 with unique slug",
                "GET /{slug} returns 302 and increments click analytics",
                "GET /stats/{slug} returns aggregated click data",
                "Concurrent custom-alias creation yields exactly one 201 and rest 409",
                "pytest suite passes",
            ],
            "ambiguities": (
                [
                    {"id": "A1", "question": "Which safer/smarter capabilities are in scope?",
                     "options": ["analytics", "expiry", "rate_limit", "custom_alias"]},
                    {"id": "A2", "question": "Should link expiration be enforced?", "options": ["yes", "no"]},
                    {"id": "A3", "question": "Should custom aliases be allowed?", "options": ["yes", "no"]},
                ]
                if ambiguous
                else []
            ),
        }
        files = {"docs/requirement_spec.json": capabilities.docs.json_doc(spec)}
        decisions = [{"key": "requirement_normalized", "value": "intent, functional, NFR, acceptance criteria", "id": new_id("dec")}]
        changes: list[ChangeEvent] = []
        if ambiguous:
            files["docs/ambiguities.json"] = capabilities.docs.json_doc(spec["ambiguities"])
            changes.append(
                ChangeEvent(
                    run_id=ctx.run_id,
                    source_node=ctx.node_id,
                    kind="AMBIGUITY_DETECTED",
                    payload={"ambiguities": spec["ambiguities"]},
                )
            )
            decisions.append({"key": "ambiguity_detected", "value": "3 scope questions raised", "id": new_id("dec")})
        return AgentResult(files=files, decisions=decisions, change_events=changes)

    def _clarification(self, ctx: AgentContext) -> AgentResult:
        selected = list(ctx.assumptions.get("selected_assumptions") or ["analytics", "expiry", "rate_limit"])
        assumptions = {
            "selected_assumptions": selected,
            "rationale": "Human-confirmed scope for ambiguous requirement",
            "deferred": [k for k in ("analytics", "expiry", "rate_limit", "custom_alias") if k not in selected],
        }
        return AgentResult(
            files={"docs/assumptions.json": capabilities.docs.json_doc(assumptions)},
            decisions=[{"key": "assumptions_confirmed", "value": ",".join(selected), "id": new_id("dec")}],
            change_events=[
                ChangeEvent(
                    run_id=ctx.run_id,
                    source_node=ctx.node_id,
                    kind="ASSUMPTIONS_RESOLVED",
                    payload={"selected_assumptions": selected},
                )
            ],
        )

    def _architecture(self, ctx: AgentContext) -> AgentResult:
        arch = {
            "summary": "Modular FastAPI + SQLite (WAL) service with additive versioned migrations",
            "components": [
                {"name": "app.py", "responsibility": "HTTP routing, transactions, error mapping"},
                {"name": "db.py", "responsibility": "Connection management and migration runner"},
                {"name": "schemas.py", "responsibility": "Strict request/response validation"},
                {"name": "analytics.py", "responsibility": "Click capture and aggregation"},
                {"name": "reliability.py", "responsibility": "Slug generation, idempotency, rate limiting"},
            ],
            "data_flow": "POST /links -> validate -> transactional insert -> 201; GET /{slug} -> BEGIN IMMEDIATE -> check expiry -> atomic clicks+1 + click_event -> 302",
            "risks": [
                "In-memory rate limiter is single-process; replace with shared store for multi-instance scale",
                "SQLite write throughput limits horizontal scaling; partition or move to Postgres at high volume",
                "Additive migrations only; destructive DDL blocked by policy",
            ],
            "key_decisions": [
                "BEGIN IMMEDIATE transactions to eliminate TOCTOU alias races",
                "RedirectResponse 302 with Cache-Control: no-store for accurate click capture",
                "Idempotency-Key replay to protect clients on retries",
            ],
        }
        return AgentResult(
            files={
                "docs/architecture.json": capabilities.docs.json_doc(arch),
                "docs/ADR.md": capabilities.docs.architecture_doc(arch),
            },
            decisions=[{"key": "architecture_selected", "value": "FastAPI + SQLite WAL, additive migrations", "id": new_id("dec")}],
        )

    def _impact_analysis(self, ctx: AgentContext) -> AgentResult:
        impact, findings = _analyze_impact(ctx.upstream_files)
        files = {"docs/impact_map.json": capabilities.docs.json_doc(impact)}
        modules = [Path(p).stem for p in impact["modules"] if Path(p).name in ("app.py", "db.py")]
        return AgentResult(
            files=files,
            findings=findings,
            decisions=[{"key": "impact_analyzed", "value": f"{len(impact['modules'])} modules inspected", "id": new_id("dec")}],
            change_events=[
                ChangeEvent(
                    run_id=ctx.run_id,
                    source_node=ctx.node_id,
                    kind="IMPACT_DISCOVERED",
                    payload={"modules": modules, "findings": findings},
                )
            ],
        )

    def _implement(self, ctx: AgentContext) -> AgentResult:
        cap = ctx.capability
        mode = "brownfield" if ctx.scenario == "brownfield" else "greenfield"
        files: dict[str, str] = {}
        if cap in ("core_api", "impl_core", "schema_migration", "safe_additive_migration"):
            if cap == "safe_additive_migration" or cap == "schema_migration":
                files.update(capabilities.service.additive_fallback_migration() if mode == "brownfield" else {})
            else:
                core = capabilities.service.core_files(mode)
                if cap in ("core_api", "impl_core"):
                    files.update(core)
        elif cap in ("analytics", "reliability", "impl_analytics", "impl_ratelimit_addon", "impl_expiry_addon", "impl_alias_addon"):
            # Parallel implementation branches contribute focused capability files.
            if cap == "analytics" or cap == "impl_analytics":
                core = capabilities.service.core_files(mode)
                files["urlshortener/analytics.py"] = core["urlshortener/analytics.py"]
            elif cap == "reliability" or cap == "impl_ratelimit_addon":
                core = capabilities.service.core_files(mode)
                files["urlshortener/reliability.py"] = core["urlshortener/reliability.py"]
            elif cap.startswith("impl_"):
                key = cap.replace("impl_", "").replace("_addon", "")
                files.update(capabilities.features.addon_files(key))
        if not files:
            files.update(capabilities.service.core_files(mode))
        return AgentResult(
            files=files,
            decisions=[{"key": f"implemented_{cap}", "value": f"{len(files)} file(s) composed", "id": new_id("dec")}],
        )

    def _tests(self, ctx: AgentContext) -> AgentResult:
        files = capabilities.tests.test_files()
        workspace = Path(ctx.workspace)
        for rel, content in files.items():
            target = workspace / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        report = _run_pytest(workspace, "tests")
        findings: list[str] = []
        if not report["passed"]:
            findings.append("Generated test suite reported failures; retry applies diagnostic context")
        return AgentResult(
            files=files,
            findings=findings,
            metadata={"test_report": report},
            decisions=[{"key": "tests_executed", "value": f"exit={report['exit_code']}", "id": new_id("dec")}],
        )

    def _docs(self, ctx: AgentContext) -> AgentResult:
        decisions = ctx.decisions or []
        approvals: list[dict[str, object]] = []
        ledger_facts = ctx.ledger_facts or {}
        for a in ledger_facts.get("approvals", []):
            approvals.append(a)
        files = {
            "README.md": capabilities.docs.service_readme(ctx.scenario, ctx.requirement),
            "docs/RUNBOOK.md": capabilities.docs.runbook(ctx.scenario),
            "docs/DECISIONS.md": capabilities.docs.decisions_doc(decisions, approvals),
        }
        spec = _run_openapi(Path(ctx.workspace))
        if spec is not None:
            files["docs/openapi.json"] = capabilities.docs.json_doc(spec)
        return AgentResult(
            files=files,
            decisions=[{"key": "documentation_generated", "value": "README, RUNBOOK, DECISIONS, OpenAPI", "id": new_id("dec")}],
        )

    def _release(self, ctx: AgentContext) -> AgentResult:
        facts = ctx.ledger_facts or {}
        test_report = facts.get("test_report") or {}
        manifest = {
            "scenario": ctx.scenario,
            "artifact_version": "2.0.0",
            "checklist": {
                "requirement_normalized": True,
                "architecture_recorded": True,
                "tests_green": bool(test_report.get("passed")),
                "policy_denials_resolved": facts.get("open_policy_denials", 0) == 0,
                "human_release_approval": facts.get("release_approved", False),
            },
            "test_report": {
                "passed_count": test_report.get("passed_count"),
                "failed": test_report.get("failed"),
                "exit_code": test_report.get("exit_code"),
            },
            "risk_notes": [
                "Single-process rate limiting and SQLite storage limit horizontal scale",
                "LLM proposals (when enabled) are gated and never bypass policy",
            ],
        }
        return AgentResult(
            files={"release/manifest.json": capabilities.docs.json_doc(manifest)},
            decisions=[{"key": "release_package_prepared", "value": "manifest generated", "id": new_id("dec")}],
        )

    def _barrier(self, ctx: AgentContext) -> AgentResult:
        return AgentResult(decisions=[{"key": "barrier_synced", "value": ctx.node_id, "id": new_id("dec")}])
