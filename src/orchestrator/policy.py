"""Declarative policy guardrails for security, compliance, and change control.

Policies are evaluated outside the agent/model at pre-execute, post-execute,
on-artifact, and on-replan stages. Every verdict is persisted with its rule id,
evidence, and decision lineage id.
"""

from __future__ import annotations

import fnmatch
import re
from typing import Any

from .models import ApprovalRequest, PolicyDecision, PolicyRule, new_id
from .state import Ledger

_EFFECT_RANK = {"allow": 0, "warn": 1, "fallback": 2, "require_approval": 3, "deny": 4}


class PolicyContext:
    def __init__(
        self,
        run_id: str,
        node_id: str,
        stage: str,
        *,
        capability: str = "",
        role: str = "",
        files: dict[str, str] | None = None,
        state_facts: dict[str, Any] | None = None,
        structural_delta: int = 0,
    ) -> None:
        self.run_id = run_id
        self.node_id = node_id
        self.stage = stage
        self.capability = capability
        self.role = role
        self.files = files or {}
        self.state_facts = state_facts or {}
        self.structural_delta = structural_delta


class PolicyOutcome:
    def __init__(self, decisions: list[PolicyDecision], approvals: list[ApprovalRequest]) -> None:
        self.decisions = decisions
        self.approvals = approvals
        self.effect = "allow"
        for d in decisions:
            if _EFFECT_RANK[d.effect] > _EFFECT_RANK[self.effect]:
                self.effect = d.effect
        self.blocking = self.effect in ("deny", "require_approval", "fallback")

    @property
    def denial(self) -> PolicyDecision | None:
        return next((d for d in self.decisions if d.effect == "deny"), None)

    @property
    def approval_request(self) -> ApprovalRequest | None:
        return next((a for a in self.approvals if a.status == "PENDING"), None)

    @property
    def fallback_rule(self) -> PolicyDecision | None:
        return next((d for d in self.decisions if d.effect == "fallback"), None)


class PolicyEngine:
    def __init__(self, rules: list[PolicyRule]) -> None:
        self.rules = rules

    @classmethod
    def default_rules(cls) -> list[PolicyRule]:
        return [
            PolicyRule(
                id="deny_secret_in_artifact",
                description="Generated artifacts must not contain credential-like strings",
                effect="deny",
                stage="on_artifact",
                artifact_contains_regex=r"\bAIza[0-9A-Za-z\-_]{20,}\b|\bgh[pousr]_[0-9A-Za-z]{20,}\b",
                reason="Potential secret detected in generated artifact",
            ),
            PolicyRule(
                id="deny_destructive_migration",
                description="Destructive SQL operations are prohibited without additive fallback",
                effect="deny",
                stage="on_artifact",
                artifact_glob="*.sql",
                artifact_contains_regex=r"(?i)\b(DROP|TRUNCATE)\s+(TABLE|DATABASE|INDEX)\b",
                reason="Destructive migration blocked by change-control policy",
                fallback_node_id="safe_additive_migration",
            ),
            PolicyRule(
                id="require_approval_for_migration",
                description="Schema migrations require human approval",
                effect="require_approval",
                stage="pre_execute",
                capability="schema_migration",
                reason="Database schema change is a high-impact action",
            ),
            PolicyRule(
                id="require_approval_for_assumptions",
                description="Ambiguous requirement assumptions require human sign-off",
                effect="require_approval",
                stage="pre_execute",
                capability="clarification_resolution",
                reason="Scope must be confirmed before implementation",
            ),
            PolicyRule(
                id="require_approval_for_release",
                description="Release readiness requires human final quality control",
                effect="require_approval",
                stage="pre_execute",
                capability="release_readiness",
                reason="Human owns final release sign-off",
            ),
            PolicyRule(
                id="require_tests_before_release",
                description="Release cannot proceed without a green test report",
                effect="deny",
                stage="pre_execute",
                capability="release_readiness",
                forbidden_state="tests_green",
                reason="No verified green test report for this run",
            ),
            PolicyRule(
                id="change_control_replan_threshold",
                description="Large structural replans require approval",
                effect="require_approval",
                stage="on_replan",
                max_structural_delta=3,
                reason="Structural graph delta exceeds autonomous replanning budget",
            ),
        ]

    def _matches(self, rule: PolicyRule, ctx: PolicyContext) -> bool:
        if rule.stage != ctx.stage:
            return False
        if rule.capability is not None:
            caps = [rule.capability] if isinstance(rule.capability, str) else rule.capability
            if ctx.capability not in caps:
                return False
        if rule.role is not None:
            roles = [rule.role] if isinstance(rule.role, str) else rule.role
            if ctx.role not in roles:
                return False
        if rule.node_id is not None and rule.node_id != ctx.node_id:
            return False
        if rule.artifact_glob is not None:
            if not any(fnmatch.fnmatch(path, rule.artifact_glob) for path in ctx.files):
                return False
        if rule.artifact_contains_regex is not None:
            pat = re.compile(rule.artifact_contains_regex)
            if not any(pat.search(content) for content in ctx.files.values()):
                return False
        if rule.requires_state is not None and not ctx.state_facts.get(rule.requires_state):
            return False
        if rule.forbidden_state is not None and ctx.state_facts.get(rule.forbidden_state):
            return False
        if rule.max_structural_delta is not None and ctx.structural_delta > rule.max_structural_delta:
            return False
        return True

    def evaluate(
        self,
        ctx: PolicyContext,
        ledger: Ledger,
        *,
        decision_id: str | None = None,
        title: str | None = None,
        evidence_extra: dict[str, Any] | None = None,
    ) -> PolicyOutcome:
        decisions: list[PolicyDecision] = []
        approvals: list[ApprovalRequest] = []
        dec_id = decision_id or new_id("dec")
        for rule in self.rules:
            if not self._matches(rule, ctx):
                continue
            evidence: dict[str, Any] = {
                "rule_id": rule.id,
                "stage": ctx.stage,
                "capability": ctx.capability,
                "role": ctx.role,
                "matched_files": sorted(ctx.files)[:10],
                "structural_delta": ctx.structural_delta,
            }
            if rule.fallback_node_id:
                evidence["fallback_node_id"] = rule.fallback_node_id
            if evidence_extra:
                evidence.update(evidence_extra)
            verdict = PolicyDecision(
                rule_id=rule.id,
                effect=rule.effect,
                reason=rule.reason,
                evidence=evidence,
                decision_id=dec_id,
            )
            decisions.append(verdict)
            ledger.record_policy(ctx.run_id, ctx.node_id, verdict, dec_id)
            ledger.emit(
                ctx.run_id,
                "policy_evaluated",
                node_id=ctx.node_id,
                actor="policy_engine",
                decision_id=dec_id,
                payload={
                    "rule_id": rule.id,
                    "effect": rule.effect,
                    "reason": rule.reason,
                    "evidence": evidence,
                },
            )
            if rule.effect == "require_approval":
                existing = [
                    a
                    for a in ledger.approvals(ctx.run_id)
                    if a.node_id == ctx.node_id
                    and (rule.id in a.rationale or a.evidence.get("rule_id") == rule.id)
                    and a.status != "REJECTED"
                ]
                if existing:
                    req = existing[-1]
                else:
                    req = ApprovalRequest(
                        run_id=ctx.run_id,
                        node_id=ctx.node_id,
                        decision_id=dec_id,
                        title=title or f"Approval required: {rule.id}",
                        rationale=rule.reason,
                        evidence=evidence,
                    )
                    ledger.create_approval(req)
                    ledger.emit(
                        ctx.run_id,
                        "approval_requested",
                        node_id=ctx.node_id,
                        actor="policy_engine",
                        decision_id=dec_id,
                        payload={"approval_id": req.id, "rule_id": rule.id, "rationale": req.rationale},
                    )
                approvals.append(req)
        return PolicyOutcome(decisions, approvals)
