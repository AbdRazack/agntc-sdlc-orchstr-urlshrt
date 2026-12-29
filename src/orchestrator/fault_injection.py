"""Declarative, deterministic fault injection for validating safety controls.

Faults are part of the scenario spec and are recorded as ledger events, so retry,
fallback, rollback, and replan behaviour is observable rather than assumed.
"""

from __future__ import annotations

from .models import ChangeEvent, FaultSpec


class FaultInjector:
    def __init__(self, faults: list[FaultSpec] | None = None) -> None:
        self.faults = faults or []

    def for_node(self, node_id: str) -> list[FaultSpec]:
        return [f for f in self.faults if f.on_node == node_id]

    def execution_fault(self, node_id: str, attempt: int) -> FaultSpec | None:
        for f in self.for_node(node_id):
            if f.type in ("fail_attempts", "hard_fail"):
                if f.type == "hard_fail" or attempt in f.attempts:
                    return f
        return None

    def gate_fault(self, node_id: str, attempt: int) -> FaultSpec | None:
        for f in self.for_node(node_id):
            if f.type == "gate_fail_attempts" and attempt in f.attempts:
                return f
        return None

    def injected_files(self, node_id: str, attempt: int) -> dict[str, str]:
        files: dict[str, str] = {}
        for f in self.for_node(node_id):
            if f.type == "inject_artifact" and f.artifact_path and attempt in (f.attempts or [1]):
                files[f.artifact_path] = f.artifact_content or f.message
        return files

    def change_event(self, run_id: str, node_id: str, attempt: int) -> ChangeEvent | None:
        for f in self.for_node(node_id):
            if f.type == "upstream_change" and attempt in (f.attempts or [1]):
                return ChangeEvent(
                    run_id=run_id,
                    source_node=node_id,
                    kind=f.change_kind or "REQUIREMENT_CHANGED",  # type: ignore[arg-type]
                    payload=f.change_payload,
                )
        return None
