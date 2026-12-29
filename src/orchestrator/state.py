"""Append-only SQLite ledger, artifact store, checkpoints, and approval queue.

The ledger is the single source of truth: run status, decision lineage, gate
results, policy verdicts, replan history, and reliability metrics are all
reconstructable from persisted events.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .models import (
    ApprovalRequest,
    ArtifactRecord,
    Checkpoint,
    Event,
    GraphSpec,
    RunStatus,
    RunSummary,
    utcnow,
)

_SECRET_PATTERNS = [
    re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
    re.compile(r"\bgh[pousr]_[0-9A-Za-z]{20,}\b"),
    re.compile(r"(?i)\b(api[_-]?key|bearer)\s*[:=]\s*['\"]?[A-Za-z0-9\-_]{16,}"),
]


def redact(value: Any) -> Any:
    """Recursively mask credential-like strings before anything reaches the ledger."""
    if isinstance(value, str):
        out = value
        for pat in _SECRET_PATTERNS:
            out = pat.sub("[REDACTED]", out)
        return out
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


class Ledger:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    scenario TEXT NOT NULL,
                    requirement TEXT NOT NULL,
                    status TEXT NOT NULL,
                    graph_version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    paused_reason TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    node_id TEXT,
                    graph_version INTEGER NOT NULL DEFAULT 1,
                    event_type TEXT NOT NULL,
                    actor TEXT NOT NULL DEFAULT 'orchestrator',
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    parent_event_id INTEGER,
                    decision_id TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_events_run_seq ON events(run_id, seq);
                CREATE INDEX IF NOT EXISTS idx_events_type ON events(run_id, event_type);
                CREATE TABLE IF NOT EXISTS artifacts (
                    run_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    produced_by TEXT NOT NULL,
                    graph_version INTEGER NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    preview TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, path)
                );
                CREATE TABLE IF NOT EXISTS checkpoints (
                    checkpoint_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    workspace_path TEXT NOT NULL,
                    ledger_seq INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS approvals (
                    approval_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    decision_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    rationale TEXT NOT NULL,
                    evidence_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    reviewer TEXT,
                    note TEXT,
                    created_at TEXT NOT NULL,
                    resolved_at TEXT
                );
                CREATE TABLE IF NOT EXISTS graph_versions (
                    run_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    graph_json TEXT NOT NULL,
                    supersedes INTEGER,
                    change_reason TEXT,
                    patch_json TEXT,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, version)
                );
                CREATE TABLE IF NOT EXISTS policy_decisions (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    node_id TEXT,
                    rule_id TEXT NOT NULL,
                    effect TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    evidence_json TEXT NOT NULL DEFAULT '{}',
                    decision_id TEXT,
                    ts TEXT NOT NULL
                );
                """
            )

    # ------------------------------------------------------------------ runs
    def create_run(self, run_id: str, scenario: str, requirement: str, metadata: dict[str, Any]) -> RunSummary:
        now = utcnow()
        with self._conn() as c:
            c.execute(
                "INSERT INTO runs (run_id, scenario, requirement, status, created_at, updated_at, metadata_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_id, scenario, requirement, RunStatus.CREATED.value, now, now, json.dumps(redact(metadata))),
            )
        return self.get_run(run_id)

    def get_run(self, run_id: str) -> RunSummary:
        with self._conn() as c:
            row = c.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(f"run not found: {run_id}")
        return RunSummary(
            run_id=row["run_id"],
            scenario=row["scenario"],
            requirement=row["requirement"],
            status=RunStatus(row["status"]),
            graph_version=row["graph_version"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            metadata=json.loads(row["metadata_json"]),
        )

    def list_runs(self) -> list[RunSummary]:
        with self._conn() as c:
            rows = c.execute("SELECT run_id FROM runs ORDER BY created_at DESC").fetchall()
        return [self.get_run(r["run_id"]) for r in rows]

    def set_run_status(self, run_id: str, status: RunStatus, paused_reason: str | None = None) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE runs SET status = ?, updated_at = ?, paused_reason = ? WHERE run_id = ?",
                (status.value, utcnow(), paused_reason, run_id),
            )

    def set_graph_version(self, run_id: str, version: int) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE runs SET graph_version = ?, updated_at = ? WHERE run_id = ?",
                (version, utcnow(), run_id),
            )

    def save_graph(self, run_id: str, graph: GraphSpec, patch_json: dict[str, Any] | None = None) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO graph_versions (run_id, version, graph_json, supersedes, change_reason, patch_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    graph.version,
                    graph.model_dump_json(),
                    graph.supersedes,
                    graph.change_reason,
                    json.dumps(redact(patch_json)) if patch_json is not None else None,
                    utcnow(),
                ),
            )
        self.set_graph_version(run_id, graph.version)

    def get_graph(self, run_id: str, version: int | None = None) -> GraphSpec:
        with self._conn() as c:
            if version is None:
                row = c.execute(
                    "SELECT graph_json FROM graph_versions WHERE run_id = ? ORDER BY version DESC LIMIT 1",
                    (run_id,),
                ).fetchone()
            else:
                row = c.execute(
                    "SELECT graph_json FROM graph_versions WHERE run_id = ? AND version = ?",
                    (run_id, version),
                ).fetchone()
        if row is None:
            raise KeyError(f"graph version not found for {run_id} v{version}")
        return GraphSpec.model_validate_json(row["graph_json"])

    def graph_versions(self, run_id: str) -> list[dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT version, supersedes, change_reason, patch_json, created_at FROM graph_versions "
                "WHERE run_id = ? ORDER BY version",
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------------------------------------------------------------- events
    def append(self, event: Event) -> Event:
        payload = redact(event.payload)
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO events (run_id, ts, node_id, graph_version, event_type, actor, payload_json, "
                "parent_event_id, decision_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    event.run_id,
                    event.ts,
                    event.node_id,
                    event.graph_version,
                    event.event_type,
                    event.actor,
                    json.dumps(payload, default=str),
                    event.parent_event_id,
                    event.decision_id,
                ),
            )
            seq = cur.lastrowid
        event.seq = seq
        return event

    def emit(
        self,
        run_id: str,
        event_type: str,
        *,
        node_id: str | None = None,
        graph_version: int = 1,
        actor: str = "orchestrator",
        payload: dict[str, Any] | None = None,
        parent_event_id: int | None = None,
        decision_id: str | None = None,
    ) -> Event:
        return self.append(
            Event(
                run_id=run_id,
                event_type=event_type,
                node_id=node_id,
                graph_version=graph_version,
                actor=actor,
                payload=payload or {},
                parent_event_id=parent_event_id,
                decision_id=decision_id,
            )
        )

    def events(self, run_id: str, limit: int = 5000) -> list[dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM events WHERE run_id = ? ORDER BY seq LIMIT ?", (run_id, limit)
            ).fetchall()
        return [self._row_event(r) for r in rows]

    def all_events(self) -> list[dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM events ORDER BY seq").fetchall()
        return [self._row_event(r) for r in rows]

    @staticmethod
    def _row_event(r: sqlite3.Row) -> dict[str, Any]:
        d = dict(r)
        d["payload"] = json.loads(d.pop("payload_json"))
        return d

    def node_state(self, run_id: str) -> dict[str, dict[str, Any]]:
        """Derive latest node status from events (with graph-version awareness)."""
        state: dict[str, dict[str, Any]] = {}
        for e in self.events(run_id):
            nid = e["node_id"]
            et = e["event_type"]
            if not nid:
                continue
            cur = state.setdefault(nid, {"status": "PENDING", "attempts": 0, "last_event": e["seq"]})
            cur["last_event"] = e["seq"]
            cur["graph_version"] = e["graph_version"]
            mapping = {
                "node_ready": "READY",
                "node_blocked": "BLOCKED",
                "node_started": "RUNNING",
                "node_retrying": "RETRYING",
                "node_approval_requested": "AWAITING_APPROVAL",
                "node_succeeded": "SUCCEEDED",
                "node_failed": "FAILED",
                "node_skipped": "SKIPPED",
                "node_rolled_back": "ROLLED_BACK",
            }
            if et in mapping:
                cur["status"] = mapping[et]
            if et == "node_started":
                cur["attempts"] += 1
            if et == "node_failed":
                cur["last_error"] = e["payload"].get("error")
        return state

    # -------------------------------------------------------------- artifacts
    def save_artifact(
        self,
        run_id: str,
        path: str,
        content: str,
        produced_by: str,
        graph_version: int = 1,
        preview_limit: int = 60_000,
    ) -> ArtifactRecord:
        data = content.encode("utf-8")
        rec = ArtifactRecord(
            run_id=run_id,
            path=path.replace("\\", "/"),
            sha256=hashlib.sha256(data).hexdigest(),
            produced_by=produced_by,
            graph_version=graph_version,
            size_bytes=len(data),
            preview=content[:preview_limit],
        )
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO artifacts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rec.run_id,
                    rec.path,
                    rec.sha256,
                    rec.produced_by,
                    rec.graph_version,
                    rec.size_bytes,
                    rec.preview,
                    rec.created_at,
                ),
            )
        return rec

    def get_artifact(self, run_id: str, path: str) -> ArtifactRecord | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM artifacts WHERE run_id = ? AND path = ?", (run_id, path)).fetchone()
        return ArtifactRecord(**dict(row)) if row else None

    def artifacts(self, run_id: str) -> list[dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT run_id, path, sha256, produced_by, graph_version, size_bytes, created_at "
                "FROM artifacts WHERE run_id = ? ORDER BY path",
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ checkpoints
    def create_checkpoint(
        self,
        run_id: str,
        node_id: str,
        label: str,
        workspace_path: str | Path,
    ) -> Checkpoint:
        seq = self._last_seq(run_id)
        cp = Checkpoint(
            run_id=run_id,
            node_id=node_id,
            label=label,
            workspace_path=str(workspace_path),
            ledger_seq=seq,
        )
        with self._conn() as c:
            c.execute(
                "INSERT INTO checkpoints VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cp.id, cp.run_id, cp.node_id, cp.label, cp.workspace_path, cp.ledger_seq, cp.created_at),
            )
        return cp

    def checkpoints(self, run_id: str) -> list[Checkpoint]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM checkpoints WHERE run_id = ? ORDER BY ledger_seq", (run_id,)).fetchall()
        return [
            Checkpoint(
                id=r["checkpoint_id"],
                run_id=r["run_id"],
                node_id=r["node_id"],
                label=r["label"],
                workspace_path=r["workspace_path"],
                ledger_seq=r["ledger_seq"],
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def _last_seq(self, run_id: str) -> int:
        with self._conn() as c:
            row = c.execute("SELECT COALESCE(MAX(seq), 0) FROM events WHERE run_id = ?", (run_id,)).fetchone()
        return int(row[0])

    # -------------------------------------------------------------- approvals
    def create_approval(self, req: ApprovalRequest) -> ApprovalRequest:
        with self._conn() as c:
            c.execute(
                "INSERT INTO approvals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    req.id,
                    req.run_id,
                    req.node_id,
                    req.decision_id,
                    req.title,
                    req.rationale,
                    json.dumps(redact(req.evidence), default=str),
                    req.status,
                    req.reviewer,
                    req.note,
                    req.created_at,
                    req.resolved_at,
                ),
            )
        return req

    def get_approval(self, approval_id: str) -> ApprovalRequest | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        return self._row_approval(row) if row else None

    def pending_approvals(self, run_id: str | None = None) -> list[ApprovalRequest]:
        with self._conn() as c:
            if run_id:
                rows = c.execute(
                    "SELECT * FROM approvals WHERE run_id = ? AND status = 'PENDING' ORDER BY created_at",
                    (run_id,),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM approvals WHERE status = 'PENDING' ORDER BY created_at"
                ).fetchall()
        return [self._row_approval(r) for r in rows]

    def approvals(self, run_id: str) -> list[ApprovalRequest]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM approvals WHERE run_id = ? ORDER BY created_at", (run_id,)
            ).fetchall()
        return [self._row_approval(r) for r in rows]

    @staticmethod
    def _row_approval(r: sqlite3.Row) -> ApprovalRequest:
        return ApprovalRequest(
            id=r["approval_id"],
            run_id=r["run_id"],
            node_id=r["node_id"],
            decision_id=r["decision_id"],
            title=r["title"],
            rationale=r["rationale"],
            evidence=json.loads(r["evidence_json"]),
            status=r["status"],
            reviewer=r["reviewer"],
            note=r["note"],
            created_at=r["created_at"],
            resolved_at=r["resolved_at"],
        )

    def resolve_approval(
        self, approval_id: str, decision: str, reviewer: str, note: str = ""
    ) -> ApprovalRequest | None:
        req = self.get_approval(approval_id)
        if req is None or req.status != "PENDING":
            return req
        status = "APPROVED" if decision == "approve" else "REJECTED"
        with self._conn() as c:
            c.execute(
                "UPDATE approvals SET status = ?, reviewer = ?, note = ?, resolved_at = ? WHERE approval_id = ?",
                (status, reviewer, note, utcnow(), approval_id),
            )
        req = self.get_approval(approval_id)
        self.emit(
            req.run_id,
            "approval_resolved",
            node_id=req.node_id,
            decision_id=req.decision_id,
            actor=reviewer,
            payload={"approval_id": approval_id, "decision": status, "note": note, "rationale": req.rationale},
        )
        return req

    # --------------------------------------------------------------- policies
    def record_policy(self, run_id: str, node_id: str | None, dec: Any, decision_id: str | None = None) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO policy_decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    dec.id,
                    run_id,
                    node_id,
                    dec.rule_id,
                    dec.effect,
                    dec.reason,
                    json.dumps(redact(dec.evidence), default=str),
                    decision_id,
                    dec.ts,
                ),
            )

    def policy_decisions(self, run_id: str) -> list[dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM policy_decisions WHERE run_id = ? ORDER BY ts", (run_id,)
            ).fetchall()
        return [
            {
                "id": r["id"],
                "node_id": r["node_id"],
                "rule_id": r["rule_id"],
                "effect": r["effect"],
                "reason": r["reason"],
                "evidence": json.loads(r["evidence_json"]),
                "decision_id": r["decision_id"],
                "ts": r["ts"],
            }
            for r in rows
        ]


def copy_workspace(src: str | Path, dst: str | Path) -> None:
    src_p, dst_p = Path(src), Path(dst)
    if dst_p.exists():
        shutil.rmtree(dst_p)
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src_p, dst_p, dirs_exist_ok=True)
