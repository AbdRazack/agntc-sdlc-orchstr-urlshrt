"""Reliability metrics computed exclusively from the append-only event ledger."""

from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import datetime
from typing import Any

from .state import Ledger


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = min(len(s) - 1, max(0, round((p / 100.0) * (len(s) - 1))))
    return round(s[idx], 3)


def compute_metrics(ledger: Ledger, run_id: str | None = None) -> dict[str, Any]:
    runs = [ledger.get_run(r.run_id) for r in ledger.list_runs()]
    if run_id:
        runs = [r for r in runs if r.run_id == run_id]
    run_ids = {r.run_id for r in runs}
    events = [e for e in ledger.all_events() if e["run_id"] in run_ids]
    events.sort(key=lambda e: e["seq"])

    terminal = [r for r in runs if r.status.value in ("COMPLETED", "FAILED", "STOPPED")]
    completed = sum(1 for r in terminal if r.status.value == "COMPLETED")
    retries = sum(1 for e in events if e["event_type"] == "node_retrying")
    rollbacks = sum(1 for e in events if e["event_type"] == "checkpoint_restored")
    fallbacks = sum(1 for e in events if e["event_type"] == "fallback_invoked")
    policy_denials = sum(
        1 for e in events if e["event_type"] == "policy_evaluated" and e["payload"].get("effect") == "deny"
    )
    approvals = sum(1 for e in events if e["event_type"] == "approval_resolved")
    replans = sum(1 for e in events if e["event_type"] == "replan_committed")
    safe_stops = sum(1 for e in events if e["event_type"] == "safe_stop_triggered")
    node_starts = sum(1 for e in events if e["event_type"] == "node_started")

    # End-to-end latency: run_created -> terminal event.
    terminal_events = {"run_completed", "run_failed", "run_stopped"}
    created: dict[str, datetime] = {}
    e2e: list[float] = []
    for e in events:
        if e["event_type"] == "run_created":
            created[e["run_id"]] = _ts(e["ts"])
        elif e["event_type"] in terminal_events and e["run_id"] in created:
            e2e.append((_ts(e["ts"]) - created[e["run_id"]]).total_seconds())

    # MTTR: first failure detection -> next recovery event in the same run.
    failure_types = {"node_failed", "gate_failed", "policy_denied"}
    recovery_types = {"checkpoint_restored", "fallback_succeeded", "node_succeeded"}
    open_incident: dict[str, datetime] = {}
    mttr_samples: list[float] = []
    for e in events:
        rid = e["run_id"]
        et = e["event_type"]
        if et in failure_types or (et == "policy_evaluated" and e["payload"].get("effect") == "deny"):
            open_incident.setdefault(rid, _ts(e["ts"]))
        elif et in recovery_types and rid in open_incident:
            mttr_samples.append((_ts(e["ts"]) - open_incident.pop(rid)).total_seconds())

    # Approval wait time.
    req_ts: dict[str, datetime] = {}
    approval_waits: list[float] = []
    for e in events:
        aid = e["payload"].get("approval_id")
        if e["event_type"] == "approval_requested" and aid:
            req_ts[aid] = _ts(e["ts"])
        elif e["event_type"] == "approval_resolved" and aid in req_ts:
            approval_waits.append((_ts(e["ts"]) - req_ts.pop(aid)).total_seconds())

    stage_latency: dict[str, list[float]] = defaultdict(list)
    starts: dict[tuple[str, str], datetime] = {}
    for e in events:
        key = (e["run_id"], e.get("node_id") or "")
        if e["event_type"] == "node_started":
            starts[key] = _ts(e["ts"])
        elif e["event_type"] in ("node_succeeded", "node_failed", "node_rolled_back") and key in starts:
            stage_latency[e.get("node_id") or ""].append((_ts(e["ts"]) - starts.pop(key)).total_seconds())

    return {
        "runs_total": len(runs),
        "runs_terminal": len(terminal),
        "success_rate": round(completed / len(terminal), 4) if terminal else None,
        "retry_count": retries,
        "retry_rate": round(retries / node_starts, 4) if node_starts else 0.0,
        "rollback_count": rollbacks,
        "rollback_rate": round(rollbacks / len(runs), 4) if runs else 0.0,
        "fallback_count": fallbacks,
        "replan_count": replans,
        "policy_denial_count": policy_denials,
        "approval_count": approvals,
        "safe_stop_count": safe_stops,
        "mttr_seconds_p50": _percentile(mttr_samples, 50),
        "mttr_seconds_p95": _percentile(mttr_samples, 95),
        "mttr_samples": len(mttr_samples),
        "e2e_latency_seconds_p50": _percentile(e2e, 50),
        "e2e_latency_seconds_p95": _percentile(e2e, 95),
        "approval_wait_seconds_p50": _percentile(approval_waits, 50),
        "stage_latency_seconds_p50": {
            k: round(statistics.median(v), 3) for k, v in sorted(stage_latency.items())
        },
        "measurement_source": "append-only event ledger",
    }
