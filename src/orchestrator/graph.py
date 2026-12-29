"""Explicit dependency graph compilation, validation, and level computation."""

from __future__ import annotations

from collections import defaultdict, deque

from .gates import registered_rules
from .models import Edge, GraphSpec, NodeSpec


class GraphValidationError(ValueError):
    pass


def node_map(graph: GraphSpec) -> dict[str, NodeSpec]:
    return {n.id: n for n in graph.nodes}


def effective_deps(graph: GraphSpec) -> dict[str, list[str]]:
    """Union of declared node dependencies and DATA/CONTROL/APPROVAL edges."""
    deps: dict[str, list[str]] = {n.id: list(n.depends_on) for n in graph.nodes}
    for edge in graph.edges:
        if edge.kind in ("DATA", "CONTROL", "APPROVAL") and edge.dst in deps:
            if edge.src not in deps[edge.dst]:
                deps[edge.dst].append(edge.src)
    return deps


def validate(graph: GraphSpec) -> None:
    nodes = node_map(graph)
    if len(nodes) != len(graph.nodes):
        raise GraphValidationError("duplicate node ids")
    valid_gates = set(registered_rules())
    for node in graph.nodes:
        for gate in node.entry_gates + node.exit_gates:
            if gate.rule not in valid_gates:
                raise GraphValidationError(f"unknown gate rule '{gate.rule}' on node '{node.id}'")
        for dep in node.depends_on:
            if dep not in nodes:
                raise GraphValidationError(f"node '{node.id}' depends on unknown node '{dep}'")
        if node.fallback_node_id and node.fallback_node_id not in nodes:
            raise GraphValidationError(f"unknown fallback '{node.fallback_node_id}' on node '{node.id}'")
    for edge in graph.edges:
        if edge.src not in nodes or edge.dst not in nodes:
            raise GraphValidationError(f"edge references unknown node: {edge.src} -> {edge.dst}")
        if edge.src == edge.dst:
            raise GraphValidationError(f"self-loop on node '{edge.src}'")

    deps = effective_deps(graph)
    indegree = {nid: len(set(ds)) for nid, ds in deps.items()}
    adj: dict[str, list[str]] = defaultdict(list)
    for nid, ds in deps.items():
        for d in set(ds):
            adj[d].append(nid)
    queue = deque([nid for nid, deg in indegree.items() if deg == 0])
    visited = 0
    while queue:
        cur = queue.popleft()
        visited += 1
        for nxt in adj[cur]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    if visited != len(nodes):
        raise GraphValidationError("dependency graph contains a cycle")


def levels(graph: GraphSpec) -> list[list[str]]:
    """Kahn topological levels; nodes within a level are safe to execute in parallel."""
    validate(graph)
    deps = effective_deps(graph)
    remaining = {nid: set(ds) for nid, ds in deps.items()}
    result: list[list[str]] = []
    while remaining:
        ready = sorted(nid for nid, ds in remaining.items() if not ds)
        if not ready:
            raise GraphValidationError("cycle detected while computing levels")
        result.append(ready)
        for nid in ready:
            del remaining[nid]
        for ds in remaining.values():
            ds.difference_update(ready)
    return result


def graph_summary(graph: GraphSpec) -> dict[str, object]:
    return {
        "version": graph.version,
        "supersedes": graph.supersedes,
        "change_reason": graph.change_reason,
        "nodes": [
            {
                "id": n.id,
                "label": n.label,
                "role": n.role,
                "capability": n.capability,
                "depends_on": sorted(set(effective_deps(graph)[n.id])),
                "approval_required": n.approval_required,
                "fallback_node_id": n.fallback_node_id,
                "entry_gates": [g.name for g in n.entry_gates],
                "exit_gates": [g.name for g in n.exit_gates],
                "level": idx + 1,
            }
            for idx, level in enumerate(levels(graph))
            for n in (node_map(graph)[nid] for nid in level)
        ],
        "edges": [e.model_dump() for e in graph.edges],
    }


def apply_patch(graph: GraphSpec, add_nodes: list[NodeSpec], remove_nodes: list[str],
                add_edges: list[Edge], remove_edges: list[Edge]) -> GraphSpec:
    nodes = [n for n in graph.nodes if n.id not in remove_nodes]
    existing = {n.id for n in nodes}
    for n in add_nodes:
        if n.id in existing:
            raise GraphValidationError(f"patch adds duplicate node '{n.id}'")
        nodes.append(n)
    remove_keys = {(e.src, e.dst, e.kind) for e in remove_edges}
    edges = [
        e
        for e in graph.edges
        if (e.src, e.dst, e.kind) not in remove_keys
        and e.src not in remove_nodes
        and e.dst not in remove_nodes
    ]
    edges.extend(add_edges)
    # Normalize depends_on to exclude removed nodes and include DATA edges.
    mapped = {n.id: list(n.depends_on) for n in nodes}
    for e in edges:
        if e.kind in ("DATA", "CONTROL", "APPROVAL") and e.dst in mapped and e.src not in mapped[e.dst]:
            mapped[e.dst].append(e.src)
    for n in nodes:
        n.depends_on = [d for d in mapped[n.id] if d != n.id and d not in remove_nodes]
    new_graph = GraphSpec(
        version=graph.version + 1,
        nodes=nodes,
        edges=edges,
        supersedes=graph.version,
        change_reason="dynamic replan",
    )
    validate(new_graph)
    return new_graph
