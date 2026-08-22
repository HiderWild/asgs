"""Pure, deterministic PlanStage dependency graph construction and validation."""

from __future__ import annotations

from collections.abc import Iterable

from asgs.errors import AsgsError, ErrorCode
from asgs.plans.models import (
    PlanStageComponent,
    PlanStageDependencyEdge,
    PlanStageDependencyGraph,
    PlanStageDependencyNode,
    PlanStageGraphDiagnostic,
)


def _normalized_nodes(
    nodes: Iterable[PlanStageDependencyNode],
) -> tuple[PlanStageDependencyNode, ...]:
    normalized = (
        PlanStageDependencyNode(
            stage_id=node.stage_id,
            plan_id=node.plan_id,
            dependency_ids=tuple(sorted(node.dependency_ids)),
        )
        for node in nodes
    )
    return tuple(sorted(normalized, key=lambda node: (node.stage_id, node.plan_id)))


def _edge_stage_ids(edge: PlanStageDependencyEdge) -> tuple[str, ...]:
    if edge.dependency_stage_id == edge.dependent_stage_id:
        return (edge.dependent_stage_id,)
    return tuple(sorted((edge.dependency_stage_id, edge.dependent_stage_id)))


def _diagnostic_sort_key(
    diagnostic: PlanStageGraphDiagnostic,
) -> tuple[str, tuple[str, ...], str, str, str, str]:
    dependency_stage_id = ""
    dependent_stage_id = ""
    if diagnostic.edge is not None:
        dependency_stage_id = diagnostic.edge.dependency_stage_id
        dependent_stage_id = diagnostic.edge.dependent_stage_id
    return (
        diagnostic.plan_id,
        diagnostic.stage_ids,
        dependency_stage_id,
        dependent_stage_id,
        diagnostic.code.value,
        diagnostic.reason,
    )


def _weak_components(
    nodes: tuple[PlanStageDependencyNode, ...],
    edges: tuple[PlanStageDependencyEdge, ...],
) -> tuple[tuple[PlanStageComponent, ...], tuple[str, ...]]:
    neighbours: dict[str, set[str]] = {node.stage_id: set() for node in nodes}
    for edge in edges:
        neighbours[edge.dependency_stage_id].add(edge.dependent_stage_id)
        neighbours[edge.dependent_stage_id].add(edge.dependency_stage_id)

    visited: set[str] = set()
    components: list[PlanStageComponent] = []
    for node_id in sorted(neighbours):
        if node_id in visited:
            continue
        pending = [node_id]
        member_ids: list[str] = []
        visited.add(node_id)
        while pending:
            current = pending.pop()
            member_ids.append(current)
            for neighbour in sorted(neighbours[current], reverse=True):
                if neighbour not in visited:
                    visited.add(neighbour)
                    pending.append(neighbour)
        components.append(PlanStageComponent(stage_ids=tuple(sorted(member_ids))))

    isolated_stage_ids = tuple(
        sorted(node_id for node_id, adjacent in neighbours.items() if not adjacent)
    )
    return tuple(sorted(components, key=lambda component: component.stage_ids)), isolated_stage_ids


def _cycle_diagnostics(
    nodes: tuple[PlanStageDependencyNode, ...],
    edges: tuple[PlanStageDependencyEdge, ...],
) -> tuple[PlanStageGraphDiagnostic, ...]:
    """Return one diagnostic per non-trivial SCC using iterative Kosaraju."""
    node_by_id = {node.stage_id: node for node in nodes}
    outgoing: dict[str, list[str]] = {node.stage_id: [] for node in nodes}
    incoming: dict[str, list[str]] = {node.stage_id: [] for node in nodes}
    for edge in edges:
        outgoing[edge.dependency_stage_id].append(edge.dependent_stage_id)
        incoming[edge.dependent_stage_id].append(edge.dependency_stage_id)
    for adjacent_ids in (*outgoing.values(), *incoming.values()):
        adjacent_ids.sort()

    visited: set[str] = set()
    finishing_order: list[str] = []
    for start_id in sorted(outgoing):
        if start_id in visited:
            continue
        visited.add(start_id)
        pending: list[tuple[str, int]] = [(start_id, 0)]
        while pending:
            node_id, neighbour_index = pending[-1]
            if neighbour_index >= len(outgoing[node_id]):
                finishing_order.append(node_id)
                pending.pop()
                continue
            neighbour_id = outgoing[node_id][neighbour_index]
            pending[-1] = (node_id, neighbour_index + 1)
            if neighbour_id not in visited:
                visited.add(neighbour_id)
                pending.append((neighbour_id, 0))

    assigned: set[str] = set()
    diagnostics: list[PlanStageGraphDiagnostic] = []
    for start_id in reversed(finishing_order):
        if start_id in assigned:
            continue
        assigned.add(start_id)
        component_ids: list[str] = []
        pending_ids = [start_id]
        while pending_ids:
            node_id = pending_ids.pop()
            component_ids.append(node_id)
            for neighbour_id in reversed(incoming[node_id]):
                if neighbour_id not in assigned:
                    assigned.add(neighbour_id)
                    pending_ids.append(neighbour_id)
        if len(component_ids) > 1:
            stage_ids = tuple(sorted(component_ids))
            diagnostics.append(
                PlanStageGraphDiagnostic(
                    code=ErrorCode.DEPENDENCY_CYCLE,
                    reason="cycle",
                    plan_id=node_by_id[stage_ids[0]].plan_id,
                    stage_ids=stage_ids,
                )
            )

    return tuple(sorted(diagnostics, key=_diagnostic_sort_key))


def build_plan_stage_dependency_graph(
    nodes: Iterable[PlanStageDependencyNode],
) -> PlanStageDependencyGraph:
    """Build a stable graph while retaining diagnostics for every invalid declaration."""
    normalized_nodes = _normalized_nodes(nodes)
    node_by_id = {node.stage_id: node for node in normalized_nodes}
    edges: list[PlanStageDependencyEdge] = []
    diagnostics: list[PlanStageGraphDiagnostic] = []

    for node in normalized_nodes:
        seen_dependency_ids: set[str] = set()
        for dependency_stage_id in node.dependency_ids:
            edge = PlanStageDependencyEdge(
                dependency_stage_id=dependency_stage_id,
                dependent_stage_id=node.stage_id,
            )
            if dependency_stage_id in seen_dependency_ids:
                diagnostics.append(
                    PlanStageGraphDiagnostic(
                        code=ErrorCode.INVALID_RECORD,
                        reason="duplicate_dependency",
                        plan_id=node.plan_id,
                        stage_ids=_edge_stage_ids(edge),
                        edge=edge,
                    )
                )
                continue
            seen_dependency_ids.add(dependency_stage_id)

            dependency = node_by_id.get(dependency_stage_id)
            if dependency is None:
                diagnostics.append(
                    PlanStageGraphDiagnostic(
                        code=ErrorCode.INVALID_REFERENCE,
                        reason="target_missing",
                        plan_id=node.plan_id,
                        stage_ids=_edge_stage_ids(edge),
                        edge=edge,
                    )
                )
            elif dependency.plan_id != node.plan_id:
                diagnostics.append(
                    PlanStageGraphDiagnostic(
                        code=ErrorCode.DEPENDENCY_CROSS_PLAN,
                        reason="cross_plan",
                        plan_id=node.plan_id,
                        stage_ids=_edge_stage_ids(edge),
                        edge=edge,
                    )
                )
            elif dependency_stage_id == node.stage_id:
                diagnostics.append(
                    PlanStageGraphDiagnostic(
                        code=ErrorCode.DEPENDENCY_CYCLE,
                        reason="self_reference",
                        plan_id=node.plan_id,
                        stage_ids=(node.stage_id,),
                        edge=edge,
                    )
                )
            else:
                edges.append(edge)

    normalized_edges = tuple(
        sorted(edges, key=lambda edge: (edge.dependency_stage_id, edge.dependent_stage_id))
    )
    diagnostics.extend(_cycle_diagnostics(normalized_nodes, normalized_edges))
    components, isolated_stage_ids = _weak_components(normalized_nodes, normalized_edges)
    return PlanStageDependencyGraph(
        nodes=normalized_nodes,
        edges=normalized_edges,
        components=components,
        isolated_stage_ids=isolated_stage_ids,
        diagnostics=tuple(sorted(diagnostics, key=_diagnostic_sort_key)),
    )


def _validation_priority(diagnostic: PlanStageGraphDiagnostic) -> int | None:
    if diagnostic.code is ErrorCode.DEPENDENCY_CROSS_PLAN:
        return 0
    if diagnostic.code is ErrorCode.INVALID_RECORD and diagnostic.reason == "duplicate_dependency":
        return 1
    if diagnostic.code is ErrorCode.DEPENDENCY_CYCLE and diagnostic.reason == "self_reference":
        return 2
    if diagnostic.code is ErrorCode.DEPENDENCY_CYCLE and diagnostic.reason == "cycle":
        return 3
    return None


def validate_plan_stage_dependency_graph(
    nodes: Iterable[PlanStageDependencyNode],
) -> PlanStageDependencyGraph:
    """Reject the first graph-level failure using the fixed validation precedence."""
    graph = build_plan_stage_dependency_graph(nodes)
    candidates: list[tuple[int, PlanStageGraphDiagnostic]] = []
    for diagnostic in graph.diagnostics:
        priority = _validation_priority(diagnostic)
        if priority is not None:
            candidates.append((priority, diagnostic))
    if not candidates:
        return graph

    _, diagnostic = min(
        candidates,
        key=lambda item: (item[0], _diagnostic_sort_key(item[1])),
    )
    edge = diagnostic.edge
    if diagnostic.code is ErrorCode.DEPENDENCY_CROSS_PLAN:
        assert edge is not None
        dependency_plan_id = next(
            node.plan_id for node in graph.nodes if node.stage_id == edge.dependency_stage_id
        )
        raise AsgsError(
            ErrorCode.DEPENDENCY_CROSS_PLAN,
            "PlanStage dependency crosses Plan boundaries.",
            details={
                "plan_id": diagnostic.plan_id,
                "stage_id": edge.dependent_stage_id,
                "dependency_stage_id": edge.dependency_stage_id,
                "dependency_plan_id": dependency_plan_id,
            },
        )
    if diagnostic.code is ErrorCode.INVALID_RECORD:
        assert edge is not None
        raise AsgsError(
            ErrorCode.INVALID_RECORD,
            "PlanStage dependency is duplicated.",
            details={
                "reason": "duplicate_dependency",
                "plan_id": diagnostic.plan_id,
                "stage_id": edge.dependent_stage_id,
                "dependency_stage_id": edge.dependency_stage_id,
            },
        )
    if diagnostic.reason == "self_reference":
        assert edge is not None
        raise AsgsError(
            ErrorCode.DEPENDENCY_CYCLE,
            "PlanStage cannot depend on itself.",
            details={
                "plan_id": diagnostic.plan_id,
                "reason": "self_reference",
                "stage_ids": diagnostic.stage_ids,
                "stage_id": edge.dependent_stage_id,
            },
        )
    raise AsgsError(
        ErrorCode.DEPENDENCY_CYCLE,
        "PlanStage dependency graph contains a cycle.",
        details={
            "plan_id": diagnostic.plan_id,
            "reason": "cycle",
            "stage_ids": diagnostic.stage_ids,
        },
    )


__all__ = ["build_plan_stage_dependency_graph", "validate_plan_stage_dependency_graph"]
