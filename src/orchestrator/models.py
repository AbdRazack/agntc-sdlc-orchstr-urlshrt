"""Domain models for the governed SDLC orchestration engine.

All state transitions, artifacts, decisions, and policy verdicts are persisted as
typed records so that lineage and reliability metrics can be reconstructed from
the append-only ledger without trusting in-memory state.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:12]}"


class RunStatus(str, Enum):
    CREATED = "CREATED"
    PLANNING = "PLANNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    REPLANNING = "REPLANNING"
    ROLLING_BACK = "ROLLING_BACK"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    STOPPED = "STOPPED"


class NodeStatus(str, Enum):
    PENDING = "PENDING"
    BLOCKED = "BLOCKED"
    READY = "READY"
    RUNNING = "RUNNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    RETRYING = "RETRYING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    ROLLED_BACK = "ROLLED_BACK"


class Gate(BaseModel):
    """Entry/exit precondition evaluated before or after a node executes."""

    name: str
    kind: Literal["entry", "exit"]
    rule: str
    params: dict[str, Any] = Field(default_factory=dict)
    required: bool = True


class RetryPolicy(BaseModel):
    max_attempts: int = 2
    backoff_seconds: float = 0.05


class NodeSpec(BaseModel):
    id: str
    role: Literal[
        "requirement_analyst",
        "clarification_agent",
        "architect",
        "impact_analyzer",
        "implementer",
        "test_engineer",
        "docs_writer",
        "release_reviewer",
        "barrier",
    ]
    capability: str
    label: str
    depends_on: list[str] = Field(default_factory=list)
    entry_gates: list[Gate] = Field(default_factory=list)
    exit_gates: list[Gate] = Field(default_factory=list)
    retry_policy: RetryPolicy = Field(default_factory=RetryPolicy)
    fallback_node_id: str | None = None
    approval_required: bool = False
    approval_reason: str | None = None
    timeout_seconds: float = 60.0
    checkpoint: bool = False
    meta: dict[str, Any] = Field(default_factory=dict)


class Edge(BaseModel):
    src: str
    dst: str
    kind: Literal["DATA", "CONTROL", "APPROVAL", "FALLBACK"] = "DATA"
    label: str | None = None


class GraphSpec(BaseModel):
    version: int = 1
    nodes: list[NodeSpec]
    edges: list[Edge] = Field(default_factory=list)
    supersedes: int | None = None
    change_reason: str | None = None
    patch_summary: dict[str, Any] | None = None


class GateResult(BaseModel):
    gate: str
    rule: str
    kind: str
    passed: bool
    reason: str
    evidence: dict[str, Any] = Field(default_factory=dict)


class PolicyRule(BaseModel):
    id: str
    description: str
    effect: Literal["allow", "warn", "require_approval", "deny", "fallback"]
    stage: Literal["pre_execute", "post_execute", "on_artifact", "on_replan"]
    capability: str | list[str] | None = None
    role: str | list[str] | None = None
    node_id: str | None = None
    artifact_glob: str | None = None
    artifact_contains_regex: str | None = None
    requires_state: str | None = None
    forbidden_state: str | None = None
    max_structural_delta: int | None = None
    reason: str = ""
    fallback_node_id: str | None = None


class PolicyDecision(BaseModel):
    id: str = Field(default_factory=lambda: new_id("pol"))
    rule_id: str
    effect: str
    reason: str
    evidence: dict[str, Any] = Field(default_factory=dict)
    ts: str = Field(default_factory=utcnow)
    decision_id: str | None = None


class ApprovalRequest(BaseModel):
    id: str = Field(default_factory=lambda: new_id("apr"))
    run_id: str
    node_id: str
    decision_id: str
    title: str
    rationale: str
    evidence: dict[str, Any] = Field(default_factory=dict)
    status: Literal["PENDING", "APPROVED", "REJECTED"] = "PENDING"
    reviewer: str | None = None
    note: str | None = None
    created_at: str = Field(default_factory=utcnow)
    resolved_at: str | None = None


class ArtifactRecord(BaseModel):
    run_id: str
    path: str
    sha256: str
    produced_by: str
    graph_version: int
    size_bytes: int
    preview: str
    created_at: str = Field(default_factory=utcnow)


class Checkpoint(BaseModel):
    id: str = Field(default_factory=lambda: new_id("chk"))
    run_id: str
    node_id: str
    label: str
    workspace_path: str
    ledger_seq: int
    created_at: str = Field(default_factory=utcnow)


class ChangeEvent(BaseModel):
    id: str = Field(default_factory=lambda: new_id("chg"))
    run_id: str
    source_node: str
    kind: Literal[
        "AMBIGUITY_DETECTED",
        "ASSUMPTIONS_RESOLVED",
        "IMPACT_DISCOVERED",
        "GATE_FAILURE",
        "REQUIREMENT_CHANGED",
    ]
    payload: dict[str, Any] = Field(default_factory=dict)
    ts: str = Field(default_factory=utcnow)


class GraphPatch(BaseModel):
    add_nodes: list[NodeSpec] = Field(default_factory=list)
    remove_nodes: list[str] = Field(default_factory=list)
    add_edges: list[Edge] = Field(default_factory=list)
    remove_edges: list[Edge] = Field(default_factory=list)
    structural_delta: int = 0
    reason: str = ""


class Event(BaseModel):
    seq: int = 0
    run_id: str
    ts: str = Field(default_factory=utcnow)
    node_id: str | None = None
    graph_version: int = 1
    event_type: str
    actor: str = "orchestrator"
    payload: dict[str, Any] = Field(default_factory=dict)
    parent_event_id: int | None = None
    decision_id: str | None = None


class FaultSpec(BaseModel):
    id: str
    on_node: str
    type: Literal["fail_attempts", "gate_fail_attempts", "inject_artifact", "upstream_change", "hard_fail"]
    attempts: list[int] = Field(default_factory=list)
    message: str = "injected fault"
    artifact_path: str | None = None
    artifact_content: str | None = None
    change_kind: str | None = None
    change_payload: dict[str, Any] = Field(default_factory=dict)


class ScenarioSpec(BaseModel):
    name: str
    requirement: str
    description: str
    graph: GraphSpec
    policies: list[PolicyRule] = Field(default_factory=list)
    faults: list[FaultSpec] = Field(default_factory=list)
    seed_workspace: str | None = None
    defaults: dict[str, Any] = Field(default_factory=dict)
    limits: dict[str, Any] = Field(default_factory=dict)


class RunSummary(BaseModel):
    run_id: str
    scenario: str
    requirement: str
    status: RunStatus
    graph_version: int
    created_at: str
    updated_at: str
    metrics: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


class AgentResult(BaseModel):
    files: dict[str, str] = Field(default_factory=dict)
    decisions: list[dict[str, Any]] = Field(default_factory=list)
    findings: list[str] = Field(default_factory=list)
    change_events: list[ChangeEvent] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class AgentContext(BaseModel):
    run_id: str
    scenario: str
    requirement: str
    node_id: str
    capability: str
    role: str = ""
    workspace: str
    upstream_files: dict[str, str] = Field(default_factory=dict)
    ledger_facts: dict[str, Any] = Field(default_factory=dict)
    decisions: list[dict[str, Any]] = Field(default_factory=list)
    assumptions: dict[str, Any] = Field(default_factory=dict)
    attempt: int = 1
    prior_error: str | None = None
    llm_mode: str = "off"
