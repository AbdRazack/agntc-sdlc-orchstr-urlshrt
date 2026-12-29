"""Scenario loading and graph normalization."""

from __future__ import annotations

import json
from pathlib import Path

from .models import Edge, GraphSpec, PolicyRule, ScenarioSpec
from .policy import PolicyEngine


def normalize_graph(graph: GraphSpec) -> GraphSpec:
    """Generate DATA edges from depends_on when edges are omitted."""
    if graph.edges:
        return graph
    edges: list[Edge] = []
    for node in graph.nodes:
        for dep in node.depends_on:
            edges.append(Edge(src=dep, dst=node.id, kind="DATA", label=dep))
    return graph.model_copy(update={"edges": edges})


def load_scenario(path: str | Path, base_dir: str | Path | None = None) -> ScenarioSpec:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    graph = normalize_graph(GraphSpec.model_validate(data["graph"]))
    overrides = [PolicyRule.model_validate(p) for p in data.get("policies", [])]
    if data.get("use_default_policies", True):
        by_id = {p.id: p for p in overrides}
        policies = [by_id.pop(p.id, p) for p in PolicyEngine.default_rules()]
        policies.extend(by_id.values())
    else:
        policies = overrides
    return ScenarioSpec(
        name=data["name"],
        requirement=data["requirement"],
        description=data.get("description", ""),
        graph=graph,
        policies=policies,
        faults=data.get("faults", []),
        seed_workspace=data.get("seed_workspace"),
        defaults=data.get("defaults", {}),
        limits=data.get("limits", {}),
    )


def load_scenarios(directory: str | Path) -> dict[str, ScenarioSpec]:
    out: dict[str, ScenarioSpec] = {}
    for p in sorted(Path(directory).glob("*.json")):
        spec = load_scenario(p)
        out[spec.name] = spec
    return out
