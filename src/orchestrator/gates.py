"""Entry and exit gate registry.

Gates are deterministic predicates over ledger state and produced artifacts.
They are deliberately separate from the policy engine: gates answer "is the
engineering precondition satisfied?", while policies answer "is this action
permitted under governance?".
"""

from __future__ import annotations

import re
from typing import Any, Callable

from .models import Gate, GateResult
from .state import Ledger

GateFn = Callable[[Gate, str, dict[str, str], Ledger, dict[str, Any]], GateResult]
_REGISTRY: dict[str, GateFn] = {}


def register(name: str) -> Callable[[GateFn], GateFn]:
    def deco(fn: GateFn) -> GateFn:
        _REGISTRY[name] = fn
        return fn

    return deco


def registered_rules() -> list[str]:
    return sorted(_REGISTRY)


@register("always_pass")
def _always_pass(gate: Gate, run_id: str, files: dict[str, str], ledger: Ledger, ctx: dict[str, Any]) -> GateResult:
    return GateResult(gate=gate.name, rule=gate.rule, kind=gate.kind, passed=True, reason="unconditional")


@register("require_artifact")
def _require_artifact(
    gate: Gate, run_id: str, files: dict[str, str], ledger: Ledger, ctx: dict[str, Any]
) -> GateResult:
    path = gate.params.get("path", "")
    ok = path in files or ledger.get_artifact(run_id, path) is not None
    return GateResult(
        gate=gate.name,
        rule=gate.rule,
        kind=gate.kind,
        passed=ok,
        reason=f"artifact present: {path}" if ok else f"missing required artifact: {path}",
        evidence={"path": path},
    )


@register("require_decision")
def _require_decision(
    gate: Gate, run_id: str, files: dict[str, str], ledger: Ledger, ctx: dict[str, Any]
) -> GateResult:
    key = gate.params.get("key", "")
    decisions = ctx.get("decisions", [])
    ok = any(d.get("key") == key or d.get("id") == key for d in decisions)
    return GateResult(
        gate=gate.name,
        rule=gate.rule,
        kind=gate.kind,
        passed=ok,
        reason=f"decision recorded: {key}" if ok else f"missing decision: {key}",
        evidence={"key": key},
    )


@register("require_approval")
def _require_approval(
    gate: Gate, run_id: str, files: dict[str, str], ledger: Ledger, ctx: dict[str, Any]
) -> GateResult:
    key = gate.params.get("key", "")
    approvals = ledger.approvals(run_id)
    ok = any(a.status == "APPROVED" and key in (a.title + a.rationale + a.node_id) for a in approvals)
    return GateResult(
        gate=gate.name,
        rule=gate.rule,
        kind=gate.kind,
        passed=ok,
        reason="human approval recorded" if ok else "approval pending or rejected",
        evidence={"key": key, "approval_count": len(approvals)},
    )


@register("tests_green")
def _tests_green(
    gate: Gate, run_id: str, files: dict[str, str], ledger: Ledger, ctx: dict[str, Any]
) -> GateResult:
    report = ctx.get("test_report") or {}
    if not report:
        return GateResult(
            gate=gate.name, rule=gate.rule, kind=gate.kind, passed=False, reason="no test report produced"
        )
    ok = bool(report.get("passed")) and int(report.get("failed", 1)) == 0
    return GateResult(
        gate=gate.name,
        rule=gate.rule,
        kind=gate.kind,
        passed=ok,
        reason=f"pytest exit_code={report.get('exit_code')} passed={report.get('passed')} failed={report.get('failed')}",
        evidence=report,
    )


@register("schema_valid")
def _schema_valid(
    gate: Gate, run_id: str, files: dict[str, str], ledger: Ledger, ctx: dict[str, Any]
) -> GateResult:
    """Validate that every Python artifact parses as valid AST and JSON artifacts parse."""
    import ast
    import json

    errors: list[str] = []
    for path, content in files.items():
        if path.endswith(".py"):
            try:
                ast.parse(content, filename=path)
            except SyntaxError as exc:
                errors.append(f"{path}: {exc}")
        elif path.endswith(".json"):
            try:
                json.loads(content)
            except ValueError as exc:
                errors.append(f"{path}: {exc}")
    return GateResult(
        gate=gate.name,
        rule=gate.rule,
        kind=gate.kind,
        passed=not errors,
        reason="all generated syntax valid" if not errors else "syntax errors: " + "; ".join(errors[:3]),
        evidence={"errors": errors[:10], "checked": len(files)},
    )


@register("regex_present")
def _regex_present(
    gate: Gate, run_id: str, files: dict[str, str], ledger: Ledger, ctx: dict[str, Any]
) -> GateResult:
    pattern = gate.params.get("pattern", "")
    target = gate.params.get("path", "")
    content = files.get(target, "")
    ok = bool(re.search(pattern, content, re.MULTILINE))
    return GateResult(
        gate=gate.name,
        rule=gate.rule,
        kind=gate.kind,
        passed=ok,
        reason=f"pattern {'found' if ok else 'not found'} in {target}",
        evidence={"pattern": pattern, "path": target},
    )


@register("no_open_findings")
def _no_open_findings(
    gate: Gate, run_id: str, files: dict[str, str], ledger: Ledger, ctx: dict[str, Any]
) -> GateResult:
    findings = ctx.get("findings", [])
    ok = len(findings) == 0
    return GateResult(
        gate=gate.name,
        rule=gate.rule,
        kind=gate.kind,
        passed=ok,
        reason="no open findings" if ok else f"open findings: {findings[:3]}",
        evidence={"findings": findings[:10]},
    )


def evaluate_gates(
    gates: list[Gate],
    run_id: str,
    files: dict[str, str],
    ledger: Ledger,
    ctx: dict[str, Any],
) -> list[GateResult]:
    results: list[GateResult] = []
    for gate in gates:
        fn = _REGISTRY.get(gate.rule)
        if fn is None:
            results.append(
                GateResult(
                    gate=gate.name,
                    rule=gate.rule,
                    kind=gate.kind,
                    passed=False,
                    reason=f"unknown gate rule: {gate.rule}",
                )
            )
        else:
            results.append(fn(gate, run_id, files, ledger, ctx))
    return results


def all_required_passed(results: list[GateResult]) -> bool:
    return all(r.passed for r in results)
