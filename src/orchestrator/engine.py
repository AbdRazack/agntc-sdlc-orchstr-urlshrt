"""Stateful, graph-based SDLC orchestration engine.

Key properties:
- Explicit DAG with topological parallel dispatch and barrier synchronization.
- Entry/exit gates + declarative policy guardrails evaluated outside agents.
- Human approval checkpoints that pause execution and persist an approval queue.
- Bounded retries, fallback nodes, checkpoint rollback, and safe-stop controls.
- Dynamic re-planning from upstream change events with graph version lineage.
- Every transition is appended to the ledger for audit and metrics.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

from .agents.base import AgentProvider
from .agents.deterministic import DeterministicProvider
from .agents.llm import LLMProvider
from .fault_injection import FaultInjector
from .gates import all_required_passed, evaluate_gates
from .graph import effective_deps, levels, node_map, validate
from .metrics import compute_metrics
from .models import (
    AgentContext,
    ApprovalRequest,
    ChangeEvent,
    GateResult,
    NodeSpec,
    NodeStatus,
    RunStatus,
    RunSummary,
    ScenarioSpec,
    new_id,
    utcnow,
)
from .policy import PolicyContext, PolicyEngine, PolicyOutcome
from .replanner import Replanner
from .state import Ledger, copy_workspace


class SafeStopError(RuntimeError):
    pass


class Orchestrator:
    def __init__(
        self,
        ledger: Ledger,
        base_dir: str | Path,
        *,
        provider: AgentProvider | None = None,
        approval_timeout: float = 3600.0,
        poll_interval: float = 0.08,
    ) -> None:
        self.ledger = ledger
        self.base_dir = Path(base_dir)
        self.provider = provider or DeterministicProvider()
        self.approval_timeout = approval_timeout
        self.poll_interval = poll_interval
        self.replanner = Replanner()
        self._sem = asyncio.Semaphore(4)
        self._start_time = 0.0
        self._steps = 0
        self._retries = 0
        self._denials = 0
        self._executed: set[str] = set()
        self._recovered: set[str] = set()
        self._run_id = ""
        self._limits: dict[str, Any] = {}
        self._auto_approve = False
        self._reviewer_script: dict[str, dict[str, Any]] = {}
        self._faults = FaultInjector()

    def _workspace(self, run_id: str) -> Path:
        return self.base_dir / "artifacts" / "runs" / run_id / "workspace"

    def _checkpoints_dir(self, run_id: str) -> Path:
        return self.base_dir / "artifacts" / "runs" / run_id / "checkpoints"

    def _kill_switch(self, run_id: str) -> Path:
        return self.base_dir / "artifacts" / "runs" / run_id / "STOP"

    # ------------------------------------------------------------------ run
    async def run(
        self,
        scenario: ScenarioSpec,
        *,
        run_id: str | None = None,
        llm_mode: str = "off",
        auto_approve: bool = False,
        reviewer_script: dict[str, dict[str, Any]] | None = None,
    ) -> RunSummary:
        validate(scenario.graph)
        rid = run_id or new_id("run")
        self._run_id = rid
        self._start_time = time.monotonic()
        self._steps = 0
        self._retries = 0
        self._denials = 0
        self._executed = set()
        self._recovered = set()
        self._auto_approve = auto_approve
        self._reviewer_script = reviewer_script or {}
        self._limits = {**{"max_steps": 120, "max_wall_time_s": 900, "max_retries": 30, "max_policy_denials": 20},
                        **scenario.limits}
        self._faults = FaultInjector(scenario.faults)
        policies = PolicyEngine(scenario.policies)

        self.ledger.create_run(
            rid,
            scenario.name,
            scenario.requirement,
            {"llm_mode": llm_mode, "provider": self.provider.provider_name, "seed": scenario.seed_workspace},
        )
        self.ledger.emit(rid, "run_created", actor="orchestrator",
                         payload={"scenario": scenario.name, "requirement": scenario.requirement,
                                  "provider": self.provider.provider_name, "llm_mode": llm_mode})
        self.ledger.save_graph(rid, scenario.graph)
        self.ledger.emit(rid, "graph_compiled", graph_version=scenario.graph.version,
                         payload={"nodes": len(scenario.graph.nodes), "edges": len(scenario.graph.edges)})

        stop = self._kill_switch(rid)
        if stop.exists():
            stop.unlink()
        ws = self._workspace(rid)
        if ws.exists():
            shutil.rmtree(ws)
        ws.mkdir(parents=True, exist_ok=True)
        if scenario.seed_workspace:
            seed = self.base_dir / scenario.seed_workspace
            if seed.exists():
                copy_workspace(seed, ws)
                self.ledger.emit(rid, "seed_workspace_loaded", payload={"seed": scenario.seed_workspace})

        self.ledger.set_run_status(rid, RunStatus.RUNNING)
        self.ledger.emit(rid, "run_started")

        terminal_status = RunStatus.COMPLETED
        try:
            await self._execute_graph(rid, scenario, policies)
        except SafeStopError as exc:
            self.ledger.emit(rid, "safe_stop_triggered", actor="safety_controller",
                             payload={"reason": str(exc), "steps": self._steps, "retries": self._retries,
                                      "denials": self._denials})
            already_failed = any(e["event_type"] == "run_failed" for e in self.ledger.events(rid))
            self.ledger.set_run_status(rid, RunStatus.FAILED if already_failed else RunStatus.STOPPED,
                                       paused_reason=str(exc))
            terminal_status = RunStatus.FAILED if already_failed else RunStatus.STOPPED
        except Exception as exc:  # pragma: no cover - defensive
            if not any(e["event_type"] == "run_failed" for e in self.ledger.events(rid)):
                self.ledger.emit(rid, "run_failed", actor="orchestrator",
                                 payload={"error": f"{type(exc).__name__}: {exc}"})
            self.ledger.set_run_status(rid, RunStatus.FAILED, paused_reason=str(exc))
            terminal_status = RunStatus.FAILED
        else:
            self.ledger.set_run_status(rid, RunStatus.COMPLETED)
            self.ledger.emit(rid, "run_completed", payload={"nodes": len(self._executed)})

        metrics = compute_metrics(self.ledger, rid)
        summary = self.ledger.get_run(rid)
        summary.metrics = metrics
        return summary

    def safe_stop_check(self) -> None:
        rid = self._run_id
        if self._kill_switch(rid).exists():
            raise SafeStopError("kill switch file detected")
        if self._steps >= int(self._limits.get("max_steps", 120)):
            raise SafeStopError("max_steps budget exhausted")
        if self._retries >= int(self._limits.get("max_retries", 30)):
            raise SafeStopError("max_retries budget exhausted")
        if self._denials >= int(self._limits.get("max_policy_denials", 20)):
            raise SafeStopError("max_policy_denials budget exhausted")
        if time.monotonic() - self._start_time > float(self._limits.get("max_wall_time_s", 900)):
            raise SafeStopError("max_wall_time_s budget exhausted")

    # -------------------------------------------------------------- scheduler
    async def _execute_graph(self, rid: str, scenario: ScenarioSpec, policies: PolicyEngine) -> None:
        graph = self.ledger.get_graph(rid)
        deps = effective_deps(graph)
        fallback_only = {n.id for n in graph.nodes if n.meta.get("fallback_only")}

        while True:
            graph = self.ledger.get_graph(rid)
            deps = effective_deps(graph)
            fallback_only = {n.id for n in graph.nodes if n.meta.get("fallback_only")}
            nodes = node_map(graph)
            self.safe_stop_check()

            next_level: list[str] = []
            for level in levels(graph):
                pending = [nid for nid in level if nid not in self._executed and nid not in fallback_only]
                if pending:
                    next_level = pending
                    break
            if not next_level:
                break

            runnable = [
                nid
                for nid in next_level
                if all(d in self._executed and (d in self._recovered or self._node_status(rid, d) == "SUCCEEDED")
                       for d in deps[nid])
            ]
            blocked = [nid for nid in next_level if nid not in runnable]
            for nid in blocked:
                self.ledger.emit(rid, "node_blocked", node_id=nid, graph_version=graph.version,
                                 payload={"waiting_on": [d for d in deps[nid] if d not in self._executed]})
                self._executed.add(nid)

            if not runnable:
                break
            try:
                async with asyncio.TaskGroup() as tg:
                    for nid in runnable:
                        tg.create_task(self._execute_node(rid, scenario, policies, nodes[nid], graph.version))
            except* SafeStopError as eg:
                raise eg.exceptions[0] from None

    def _node_status(self, rid: str, nid: str) -> str:
        return self.ledger.node_state(rid).get(nid, {}).get("status", "PENDING")

    # ----------------------------------------------------------- node execution
    async def _execute_node(
        self,
        rid: str,
        scenario: ScenarioSpec,
        policies: PolicyEngine,
        spec: NodeSpec,
        version: int,
    ) -> None:
        async with self._sem:
            if spec.id in self._executed:
                return
            self._executed.add(spec.id)
            ws = self._workspace(rid)
            decision_id = new_id("dec")
            self.ledger.emit(rid, "node_ready", node_id=spec.id, graph_version=version,
                             decision_id=decision_id, payload={"role": spec.role, "capability": spec.capability})
            facts = self._ledger_facts(rid)

            # Entry gates
            entry = evaluate_gates(spec.entry_gates, rid, self._workspace_files(ws), self.ledger, facts)
            self._record_gates(rid, spec.id, version, "entry", entry, decision_id)
            if not all_required_passed(entry):
                self.ledger.emit(rid, "gate_failed", node_id=spec.id, graph_version=version,
                                 decision_id=decision_id, payload={"stage": "entry", "results": [g.model_dump() for g in entry]})
                await self._handle_failure(rid, policies, spec, version, "entry gate failed", decision_id)
                return

            # Pre-execute policies
            pre = policies.evaluate(
                PolicyContext(rid, spec.id, "pre_execute", capability=spec.capability, role=spec.role,
                              state_facts=facts),
                self.ledger,
                decision_id=decision_id,
                title=f"Pre-execution gate: {spec.label}",
            )
            self._denials += sum(1 for d in pre.decisions if d.effect == "deny")
            if pre.denial:
                await self._handle_failure(rid, policies, spec, version, pre.denial.reason, decision_id)
                return
            if pre.effect == "require_approval":
                ok = await self._resolve_approvals(rid, spec, pre, version)
                if not ok:
                    await self._handle_failure(rid, policies, spec, version, "approval rejected", decision_id)
                    return

            # Node-level approval checkpoint (high-impact actions)
            if spec.approval_required and not self._has_approval(rid, spec.id):
                req = ApprovalRequest(
                    run_id=rid,
                    node_id=spec.id,
                    decision_id=decision_id,
                    title=f"Approve: {spec.label}",
                    rationale=spec.approval_reason or "High-impact action requires human review",
                    evidence={"capability": spec.capability, "role": spec.role, "graph_version": version},
                )
                self.ledger.create_approval(req)
                self.ledger.emit(rid, "node_approval_requested", node_id=spec.id, graph_version=version,
                                 decision_id=decision_id,
                                 payload={"approval_id": req.id, "rationale": req.rationale})
                ok = await self._wait_approval(rid, spec, version, decision_id)
                if not ok:
                    await self._handle_failure(rid, policies, spec, version, "approval rejected", decision_id)
                    return

            # Checkpoint before node execution for rollback capability
            if spec.checkpoint:
                cp_dir = self._checkpoints_dir(rid) / spec.id
                copy_workspace(ws, cp_dir)
                cp = self.ledger.create_checkpoint(rid, spec.id, f"before {spec.label}", cp_dir)
                self.ledger.emit(rid, "checkpoint_created", node_id=spec.id, graph_version=version,
                                 payload={"checkpoint_id": cp.id, "label": cp.label})

            max_attempts = max(1, spec.retry_policy.max_attempts)
            last_error = ""
            produced: dict[str, str] = {}
            ctx_extra: dict[str, Any] = {}
            outcome: PolicyOutcome | None = None

            for attempt in range(1, max_attempts + 1):
                self.safe_stop_check()
                self.ledger.emit(rid, "node_started", node_id=spec.id, graph_version=version,
                                 decision_id=decision_id,
                                 payload={"attempt": attempt, "provider": self.provider.provider_name,
                                          "role": spec.role, "capability": spec.capability})
                try:
                    self._steps += 1
                    files = self._workspace_files(ws)
                    facts = self._ledger_facts(rid)
                    ctx = AgentContext(
                        run_id=rid,
                        scenario=scenario.name,
                        requirement=scenario.requirement,
                        node_id=spec.id,
                        capability=spec.capability,
                        role=spec.role,
                        workspace=str(ws),
                        upstream_files=files,
                        ledger_facts=facts,
                        decisions=facts.get("decisions", []),
                        assumptions={**facts.get("assumptions", {}), **facts.get("approved_assumptions", {})},
                        attempt=attempt,
                        prior_error=last_error or None,
                        llm_mode="off",
                    )
                    exec_fault = self._faults.execution_fault(spec.id, attempt)
                    if exec_fault:
                        raise RuntimeError(f"fault[{exec_fault.id}]: {exec_fault.message}")
                    result = await asyncio.to_thread(self.provider.execute, ctx)
                    produced = dict(result.files)
                    produced.update(self._faults.injected_files(spec.id, attempt))
                    self._write_files(ws, produced, spec.id, version)
                    all_files = self._workspace_files(ws)

                    ctx_extra = {
                        "test_report": result.metadata.get("test_report"),
                        "findings": result.findings,
                        "decisions": result.decisions,
                        "llm": result.metadata.get("llm"),
                    }
                    facts.update(ctx_extra)

                    # Exit gates
                    exit_res = evaluate_gates(spec.exit_gates, rid, all_files, self.ledger, facts)
                    self._record_gates(rid, spec.id, version, "exit", exit_res, decision_id)
                    gate_fault = self._faults.gate_fault(spec.id, attempt)
                    gates_ok = all_required_passed(exit_res) and gate_fault is None
                    if gate_fault:
                        self.ledger.emit(rid, "gate_failed", node_id=spec.id, graph_version=version,
                                         decision_id=decision_id,
                                         payload={"stage": "exit", "fault": gate_fault.id, "reason": gate_fault.message})
                        last_error = gate_fault.message
                        raise RuntimeError(f"fault[{gate_fault.id}]: {gate_fault.message}")

                    # Post-execute + artifact policies
                    post = policies.evaluate(
                        PolicyContext(rid, spec.id, "post_execute", capability=spec.capability,
                                      role=spec.role, files=all_files, state_facts=facts),
                        self.ledger, decision_id=decision_id, title=f"Artifact review: {spec.label}",
                    )
                    artifact_pol = policies.evaluate(
                        PolicyContext(rid, spec.id, "on_artifact", capability=spec.capability,
                                      role=spec.role, files=produced, state_facts=facts),
                        self.ledger, decision_id=decision_id, title=f"Artifact safety: {spec.label}",
                    )
                    outcome = PolicyOutcome(post.decisions + artifact_pol.decisions,
                                            post.approvals + artifact_pol.approvals)
                    self._denials += sum(1 for d in outcome.decisions if d.effect == "deny")
                    if outcome.denial:
                        self.ledger.emit(rid, "policy_denied", node_id=spec.id, graph_version=version,
                                         decision_id=decision_id,
                                         payload={"rule_id": outcome.denial.rule_id,
                                                  "reason": outcome.denial.reason})
                        last_error = outcome.denial.reason
                        break
                    if outcome.effect == "require_approval":
                        ok = await self._resolve_approvals(rid, spec, outcome, version)
                        if not ok:
                            last_error = "approval rejected"
                            break

                    if not gates_ok:
                        last_error = "; ".join(g.reason for g in exit_res if not g.passed)
                        raise RuntimeError(last_error)

                    # Success: persist decision lineage and process change events.
                    for d in result.decisions:
                        self.ledger.emit(rid, "decision_recorded", node_id=spec.id, graph_version=version,
                                         decision_id=decision_id, payload=d)
                    if result.metadata.get("llm"):
                        self.ledger.emit(rid, "llm_provenance", node_id=spec.id, graph_version=version,
                                         decision_id=decision_id, payload=result.metadata["llm"])
                    self.ledger.emit(rid, "node_succeeded", node_id=spec.id, graph_version=version,
                                     decision_id=decision_id,
                                     payload={"attempt": attempt, "files": sorted(produced),
                                              "test_report": result.metadata.get("test_report"),
                                              "llm": result.metadata.get("llm")})
                    await self._process_change_events(rid, spec, result.change_events, version, policies, decision_id)
                    return

                except SafeStopError:
                    raise
                except Exception as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                    self.ledger.emit(rid, "node_failed", node_id=spec.id, graph_version=version,
                                     decision_id=decision_id, payload={"attempt": attempt, "error": last_error})
                    if attempt < max_attempts:
                        self._retries += 1
                        self.safe_stop_check()
                        self.ledger.emit(rid, "node_retrying", node_id=spec.id, graph_version=version,
                                         decision_id=decision_id,
                                         payload={"attempt": attempt + 1, "prior_error": last_error,
                                                  "backoff_seconds": spec.retry_policy.backoff_seconds})
                        await asyncio.sleep(spec.retry_policy.backoff_seconds)
                        continue

            outcome_fallback = outcome.fallback_rule if outcome else None
            reason = last_error or "node terminated"
            fallback_id = (outcome_fallback.fallback_node_id if outcome_fallback and outcome_fallback.fallback_node_id
                           else spec.fallback_node_id)
            if outcome and outcome.denial and outcome.denial.evidence.get("fallback_node_id"):
                fallback_id = outcome.denial.evidence["fallback_node_id"] or fallback_id
            await self._handle_failure(rid, policies, spec, version, reason, decision_id,
                                       fallback_id=fallback_id)

    # ----------------------------------------------------------- failure paths
    async def _handle_failure(
        self,
        rid: str,
        policies: PolicyEngine,
        spec: NodeSpec,
        version: int,
        reason: str,
        decision_id: str,
        *,
        fallback_id: str | None = None,
    ) -> None:
        graph = self.ledger.get_graph(rid)
        fallback_id = fallback_id or spec.fallback_node_id
        cps = self.ledger.checkpoints(rid)
        if cps:
            cp = cps[-1]
            copy_workspace(cp.workspace_path, self._workspace(rid))
            self.ledger.emit(rid, "checkpoint_restored", node_id=spec.id, graph_version=version,
                             decision_id=decision_id,
                             payload={"checkpoint_id": cp.id, "label": cp.label, "reason": reason})
        if fallback_id and fallback_id in node_map(graph):
            fb = node_map(graph)[fallback_id]
            self.ledger.emit(rid, "fallback_invoked", node_id=spec.id, graph_version=version,
                             decision_id=decision_id,
                             payload={"fallback_node": fallback_id, "reason": reason})
            await self._execute_fallback(rid, policies, fb, version, decision_id)
            self._recovered.add(spec.id)
            self.ledger.emit(rid, "fallback_succeeded", node_id=spec.id, graph_version=version,
                             decision_id=decision_id, payload={"fallback_node": fallback_id})
            await self._process_change_events(
                rid,
                spec,
                [ChangeEvent(run_id=rid, source_node=spec.id, kind="GATE_FAILURE",
                             payload={"fallback_node": fallback_id, "reason": reason, "fallback_activated": True})],
                version,
                policies,
                decision_id,
            )
            return

        # Rollback to last approved checkpoint already applied above, then stop safely.
        self.ledger.emit(rid, "node_rolled_back", node_id=spec.id, graph_version=version,
                         decision_id=decision_id, payload={"reason": reason})
        self.ledger.emit(rid, "run_failed", decision_id=decision_id,
                         payload={"node_id": spec.id, "reason": reason})
        self.ledger.set_run_status(rid, RunStatus.FAILED, paused_reason=reason)
        raise SafeStopError(f"unrecoverable failure at {spec.id}: {reason}")

    async def _execute_fallback(
        self, rid: str, policies: PolicyEngine, spec: NodeSpec, version: int, decision_id: str
    ) -> None:
        ws = self._workspace(rid)
        self.ledger.emit(rid, "node_started", node_id=spec.id, graph_version=version,
                         decision_id=decision_id, payload={"attempt": 1, "fallback": True})
        ctx = AgentContext(
            run_id=rid, scenario=self.ledger.get_run(rid).scenario,
            requirement=self.ledger.get_run(rid).requirement,
            node_id=spec.id, capability=spec.capability, role=spec.role, workspace=str(ws),
            upstream_files=self._workspace_files(ws), ledger_facts=self._ledger_facts(rid),
        )
        result = await asyncio.to_thread(self.provider.execute, ctx)
        self._write_files(ws, result.files, spec.id, version)
        pol = policies.evaluate(
            PolicyContext(rid, spec.id, "on_artifact", capability=spec.capability,
                          role=spec.role, files=self._workspace_files(ws)),
            self.ledger, decision_id=decision_id,
        )
        if pol.denial:
            raise SafeStopError(f"fallback policy denial: {pol.denial.reason}")
        self.ledger.emit(rid, "node_succeeded", node_id=spec.id, graph_version=version,
                         decision_id=decision_id, payload={"fallback": True, "files": sorted(result.files)})
        self._executed.add(spec.id)

    # ------------------------------------------------------------- approvals
    def _has_approval(self, rid: str, node_id: str) -> bool:
        return any(a.node_id == node_id and a.status == "APPROVED" for a in self.ledger.approvals(rid))

    async def _resolve_approvals(
        self, rid: str, spec: NodeSpec, outcome: Any, version: int
    ) -> bool:
        pending = [a for a in self.ledger.pending_approvals(rid) if a.node_id == spec.id]
        for req in pending:
            ok = await self._wait_approval(rid, spec, version, req.decision_id)
            if not ok:
                return False
        return True

    async def _wait_approval(self, rid: str, spec: NodeSpec, version: int, decision_id: str) -> bool:
        self.ledger.set_run_status(rid, RunStatus.AWAITING_APPROVAL, paused_reason=f"approval for {spec.id}")
        started = time.monotonic()
        announced: set[str] = set()
        while True:
            self.safe_stop_check()
            pending = [a for a in self.ledger.pending_approvals(rid) if a.node_id == spec.id]
            if not pending:
                approved = self._has_approval(rid, spec.id)
                self.ledger.set_run_status(rid, RunStatus.RUNNING)
                self.ledger.emit(rid, "approval_granted" if approved else "approval_rejected",
                                 node_id=spec.id, graph_version=version, decision_id=decision_id,
                                 payload={"approved": approved})
                return approved
            for req in pending:
                self._auto_resolve_if_configured(req)
            for req in self.ledger.pending_approvals(rid):
                if req.node_id == spec.id and req.id not in announced:
                    announced.add(req.id)
                    print(f"\nWAITING FOR APPROVAL: {req.title}\n"
                          "In a second terminal, from the project folder, run:\n"
                          f"  python -m orchestrator.cli approve {req.id} --reviewer YOUR_NAME\n"
                          "(add --decision reject to refuse)", flush=True)
            if time.monotonic() - started > self.approval_timeout:
                self.ledger.set_run_status(rid, RunStatus.RUNNING)
                raise SafeStopError(f"approval timeout at {spec.id}")
            await asyncio.sleep(self.poll_interval)

    def _auto_resolve_if_configured(self, req: ApprovalRequest) -> None:
        key = self._script_key(req)
        script = self._reviewer_script.get(key) or self._reviewer_script.get(req.node_id)
        if script:
            note = str(script.get("note", "reviewed per scenario script"))
            if script.get("selected_assumptions"):
                note += " " + json.dumps({"selected_assumptions": script["selected_assumptions"]})
            self.ledger.resolve_approval(
                req.id,
                script.get("decision", "approve"),
                str(script.get("reviewer", "human_reviewer")),
                note,
            )
            self.ledger.emit(req.run_id, "approval_resolved_by_script", node_id=req.node_id,
                             decision_id=req.decision_id, payload={"approval_id": req.id, "key": key})
        elif self._auto_approve:
            self.ledger.resolve_approval(
                req.id, "approve", "auto-approve-policy", "unattended demo policy"
            )
            self.ledger.emit(req.run_id, "approval_resolved_by_policy", node_id=req.node_id,
                             decision_id=req.decision_id, payload={"approval_id": req.id})

    @staticmethod
    def _script_key(req: ApprovalRequest) -> str:
        for candidate in (req.node_id, *[w for w in req.rationale.split() if w.startswith("require_")]):
            if candidate:
                return candidate
        return req.title

    # -------------------------------------------------------------- replanning
    async def _process_change_events(
        self,
        rid: str,
        spec: NodeSpec,
        changes: list[ChangeEvent],
        version: int,
        policies: PolicyEngine,
        decision_id: str,
    ) -> None:
        for change in changes:
            change.run_id = rid
            self.ledger.emit(rid, "change_event_received", node_id=spec.id, graph_version=version,
                             decision_id=decision_id,
                             payload={"change_id": change.id, "kind": change.kind, "payload": change.payload})
            graph = self.ledger.get_graph(rid)
            new_graph, patch = self.replanner.plan(graph, change)
            self.ledger.emit(rid, "replan_evaluated", node_id=spec.id, graph_version=version,
                             decision_id=decision_id,
                             payload={"structural_delta": patch.structural_delta, "reason": patch.reason})
            if patch.structural_delta == 0:
                continue
            replan_pol = policies.evaluate(
                PolicyContext(rid, spec.id, "on_replan", capability=spec.capability, role=spec.role,
                              structural_delta=patch.structural_delta, state_facts=self._ledger_facts(rid)),
                self.ledger, decision_id=decision_id,
                title=f"Approve replan: {patch.reason}",
            )
            self._denials += sum(1 for d in replan_pol.decisions if d.effect == "deny")
            if replan_pol.denial:
                self.ledger.emit(rid, "replan_denied", node_id=spec.id, graph_version=version,
                                 decision_id=decision_id, payload={"reason": replan_pol.denial.reason})
                continue
            if replan_pol.effect == "require_approval":
                p_req = ApprovalRequest(
                    run_id=rid, node_id=spec.id, decision_id=decision_id,
                    title=f"Approve replan ({patch.structural_delta} structural changes)",
                    rationale=patch.reason, evidence={"patch": patch.model_dump()},
                )
                self.ledger.create_approval(p_req)
                ok = await self._wait_approval(rid, spec, version, decision_id)
                if not ok:
                    self.ledger.emit(rid, "replan_rejected", node_id=spec.id, graph_version=version,
                                     decision_id=decision_id)
                    continue
            self.ledger.set_run_status(rid, RunStatus.REPLANNING)
            self.ledger.save_graph(rid, new_graph, patch.model_dump())
            self.ledger.emit(rid, "replan_committed", node_id=spec.id, graph_version=new_graph.version,
                             decision_id=decision_id,
                             payload={"supersedes": version, "structural_delta": patch.structural_delta,
                                      "reason": patch.reason,
                                      "added_nodes": [n.id for n in patch.add_nodes]})
            self.ledger.set_run_status(rid, RunStatus.RUNNING)

    # ---------------------------------------------------------------- helpers
    @staticmethod
    def _workspace_files(ws: Path) -> dict[str, str]:
        if not ws.exists():
            return {}
        out: dict[str, str] = {}
        for p in sorted(ws.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                try:
                    out[p.relative_to(ws).as_posix()] = p.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
        return out

    def _write_files(self, ws: Path, files: dict[str, str], produced_by: str, version: int) -> None:
        for rel, content in files.items():
            target = ws / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(target.suffix + ".tmp")
            tmp.write_text(content, encoding="utf-8")
            os.replace(tmp, target)
            self.ledger.save_artifact(self._run_id, rel, content, produced_by, version)

    def _record_gates(
        self, rid: str, node_id: str, version: int, stage: str, results: list[GateResult], decision_id: str
    ) -> None:
        for r in results:
            self.ledger.emit(rid, "gate_evaluated", node_id=node_id, graph_version=version,
                             decision_id=decision_id, payload={"stage": stage, **r.model_dump()})

    def _ledger_facts(self, rid: str) -> dict[str, Any]:
        events = self.ledger.events(rid)
        decisions = [e["payload"] for e in events if e["event_type"] == "decision_recorded"]
        approvals = [a.model_dump() for a in self.ledger.approvals(rid)]
        test_report = None
        release_approved = False
        for e in reversed(events):
            if e["event_type"] == "node_succeeded" and e["payload"].get("test_report"):
                test_report = e["payload"]["test_report"]
                break
        for a in approvals:
            if a["status"] == "APPROVED" and "release" in (a["title"] + a["rationale"]).lower():
                release_approved = True
        assumptions: dict[str, Any] = {}
        assumption_json = self.ledger.get_artifact(rid, "docs/assumptions.json")
        if assumption_json:
            try:
                assumptions = json.loads(assumption_json.preview)
            except ValueError:
                assumptions = {}
        approved_assumptions: dict[str, Any] = {}
        for a in approvals:
            if a["status"] != "APPROVED":
                continue
            for source in (a.get("note") or "", json.dumps(a.get("evidence") or {})):
                if "selected_assumptions" in source:
                    try:
                        start = source.find("{")
                        end = source.rfind("}")
                        parsed = json.loads(source[start : end + 1])
                        val = parsed.get("selected_assumptions")
                        if isinstance(val, list):
                            approved_assumptions["selected_assumptions"] = val
                    except (ValueError, KeyError, IndexError):
                        continue
        open_denials = 0
        for e in events:
            if e["event_type"] == "policy_denied":
                open_denials += 1
            elif e["event_type"] in ("checkpoint_restored", "fallback_succeeded"):
                open_denials = max(0, open_denials - 1)
        return {
            "decisions": decisions,
            "approvals": approvals,
            "test_report": test_report,
            "tests_green": bool(test_report and test_report.get("passed")),
            "release_approved": release_approved,
            "open_policy_denials": open_denials,
            "assumptions": assumptions,
            "approved_assumptions": approved_assumptions,
        }


def make_provider(llm_mode: str = "off") -> AgentProvider:
    if llm_mode in ("assist", "author"):
        return LLMProvider(mode=llm_mode)
    return DeterministicProvider()
