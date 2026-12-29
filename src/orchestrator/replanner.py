"""Dynamic re-planning from upstream change events.

A change event produces a validated GraphPatch against the active graph version.
Replanning never rewrites history: the new graph records `supersedes`, and the
patch plus its triggering decision are persisted in the ledger.
"""

from __future__ import annotations

from .graph import apply_patch
from .models import ChangeEvent, Edge, GraphPatch, GraphSpec, NodeSpec


class Replanner:
    def plan(self, graph: GraphSpec, change: ChangeEvent) -> tuple[GraphSpec, GraphPatch]:
        existing = {n.id for n in graph.nodes}
        add_nodes: list[NodeSpec] = []
        remove_nodes: list[str] = []
        add_edges: list[Edge] = []
        remove_edges: list[Edge] = []
        reason = ""

        if change.kind == "AMBIGUITY_DETECTED":
            if "clarification" not in existing:
                add_nodes.append(
                    NodeSpec(
                        id="clarification",
                        role="clarification_agent",
                        capability="clarification_resolution",
                        label="Clarify ambiguities & capture assumptions",
                        depends_on=["requirement_analysis"],
                    )
                )
                remove_edges.append(Edge(src="requirement_analysis", dst="architecture"))
                add_edges.extend(
                    [
                        Edge(src="requirement_analysis", dst="clarification"),
                        Edge(src="clarification", dst="architecture", kind="APPROVAL"),
                    ]
                )
                reason = "Ambiguity detected; inserted human-gated clarification stage"

        elif change.kind == "ASSUMPTIONS_RESOLVED":
            selected = list(change.payload.get("selected_assumptions") or [])
            join = "integration_tests" if "integration_tests" in existing else "regression_tests"
            feature_caps = {
                "analytics": ("impl_analytics_addon", "analytics", "Click analytics module"),
                "expiry": ("impl_expiry_addon", "expiry", "Link expiration support"),
                "rate_limit": ("impl_ratelimit_addon", "rate_limit", "Abuse rate limiting"),
                "custom_alias": ("impl_alias_addon", "custom_alias", "Custom alias support"),
            }
            for key in selected:
                if key not in feature_caps:
                    continue
                nid, cap, label = feature_caps[key]
                if nid not in existing:
                    add_nodes.append(
                        NodeSpec(
                            id=nid,
                            role="implementer",
                            capability=cap,
                            label=label,
                            depends_on=["architecture"],
                        )
                    )
                    add_edges.extend([Edge(src="architecture", dst=nid), Edge(src=nid, dst=join)])
            if add_nodes:
                reason = f"Assumptions resolved; added {len(add_nodes)} parallel capability branch(es): {selected}"

        elif change.kind == "IMPACT_DISCOVERED":
            modules = list(change.payload.get("modules") or [])
            join = "regression_tests" if "regression_tests" in existing else "integration_tests"
            gate = "regression_barrier" if join == "regression_tests" else "integration_barrier"
            gate = gate if gate in existing else join
            for mod in modules[:3]:
                nid = f"verify_{mod.replace('.', '_').replace('/', '_')}"
                if nid not in existing:
                    add_nodes.append(
                        NodeSpec(
                            id=nid,
                            role="test_engineer",
                            capability="targeted_regression",
                            label=f"Targeted regression for {mod}",
                            depends_on=[gate],
                        )
                    )
                    add_edges.extend([Edge(src=gate, dst=nid), Edge(src=nid, dst=join)])
            if add_nodes:
                reason = f"Impact analysis discovered {len(modules)} affected module(s); inserted targeted verification"

        elif change.kind == "GATE_FAILURE":
            target = change.payload.get("fallback_node")
            if target and target in existing and not change.payload.get("fallback_activated"):
                reason = f"Gate failure routed to fallback {target}"
            else:
                reason = "Gate failure handled via bounded retry / rollback"

        elif change.kind == "REQUIREMENT_CHANGED":
            if "requirement_reanalysis" not in existing:
                add_nodes.append(
                    NodeSpec(
                        id="requirement_reanalysis",
                        role="requirement_analyst",
                        capability="requirement_normalization",
                        label="Re-normalize changed requirement",
                        depends_on=["requirement_analysis"],
                    )
                )
                add_edges.append(Edge(src="requirement_reanalysis", dst="architecture"))
                reason = "Upstream requirement change; inserted re-analysis node"

        delta = len(add_nodes) + len(remove_nodes) + len(add_edges) + len(remove_edges)
        patch = GraphPatch(
            add_nodes=add_nodes,
            remove_nodes=remove_nodes,
            add_edges=add_edges,
            remove_edges=remove_edges,
            structural_delta=delta,
            reason=reason or "No structural change required",
        )
        if delta == 0:
            return graph, patch
        new_graph = apply_patch(graph, add_nodes, remove_nodes, add_edges, remove_edges)
        new_graph.change_reason = patch.reason
        return new_graph, patch
