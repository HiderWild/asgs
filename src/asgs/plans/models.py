"""Frozen DTOs for deterministic PlanStage dependency graphs."""

from __future__ import annotations

from dataclasses import dataclass

from asgs.errors import ErrorCode


@dataclass(frozen=True)
class PlanStageDependencyNode:
    """One PlanStage and the direct stage IDs it declares as dependencies."""

    stage_id: str
    plan_id: str
    dependency_ids: tuple[str, ...]


@dataclass(frozen=True)
class PlanStageDependencyEdge:
    """One canonical dependency-to-dependent edge."""

    dependency_stage_id: str
    dependent_stage_id: str


@dataclass(frozen=True)
class PlanStageGraphDiagnostic:
    """One stable structural problem found while building a stage graph."""

    code: ErrorCode
    reason: str
    plan_id: str
    stage_ids: tuple[str, ...]
    edge: PlanStageDependencyEdge | None = None


@dataclass(frozen=True)
class PlanStageComponent:
    """One weakly connected component, including isolated singleton stages."""

    stage_ids: tuple[str, ...]


@dataclass(frozen=True)
class PlanStageDependencyGraph:
    """A deterministic graph projection and all of its structural diagnostics."""

    nodes: tuple[PlanStageDependencyNode, ...]
    edges: tuple[PlanStageDependencyEdge, ...]
    components: tuple[PlanStageComponent, ...]
    isolated_stage_ids: tuple[str, ...]
    diagnostics: tuple[PlanStageGraphDiagnostic, ...]


__all__ = [
    "PlanStageComponent",
    "PlanStageDependencyEdge",
    "PlanStageDependencyGraph",
    "PlanStageDependencyNode",
    "PlanStageGraphDiagnostic",
]
