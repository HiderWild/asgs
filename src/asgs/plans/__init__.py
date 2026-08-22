"""Deterministic Plan graph primitives and lazily loaded structure actions."""

from __future__ import annotations

from typing import TYPE_CHECKING

from asgs.plans.dependency_graph import (
    build_plan_stage_dependency_graph,
    validate_plan_stage_dependency_graph,
)
from asgs.plans.models import (
    PlanStageComponent,
    PlanStageDependencyEdge,
    PlanStageDependencyGraph,
    PlanStageDependencyNode,
    PlanStageGraphDiagnostic,
)

if TYPE_CHECKING:
    from asgs.plans.commands import (
        AddPlanStageCommand,
        CreatePlanWithStagesCommand,
        DeletePlanStageCommand,
        DeletePlanWithStagesCommand,
        PlanBundleAction,
        PlanBundleActionValue,
        PlanDraft,
        PlanStageDraft,
        PlanStageRevision,
        PlanStageStructureUpdate,
        UpdatePlanStructureCommand,
    )
    from asgs.plans.service import (
        add_plan_stage,
        create_plan_with_stages,
        delete_plan_stage,
        delete_plan_with_stages,
        execute_plan_bundle,
        update_plan_structure,
    )


_COMMAND_EXPORTS = frozenset(
    {
        "AddPlanStageCommand",
        "CreatePlanWithStagesCommand",
        "DeletePlanStageCommand",
        "DeletePlanWithStagesCommand",
        "PlanBundleAction",
        "PlanBundleActionValue",
        "PlanDraft",
        "PlanStageDraft",
        "PlanStageRevision",
        "PlanStageStructureUpdate",
        "UpdatePlanStructureCommand",
    }
)
_SERVICE_EXPORTS = frozenset(
    {
        "add_plan_stage",
        "create_plan_with_stages",
        "delete_plan_stage",
        "delete_plan_with_stages",
        "execute_plan_bundle",
        "update_plan_structure",
    }
)


def __getattr__(name: str) -> object:
    """Avoid importing write services while core final-state validation imports graphs."""
    if name in _COMMAND_EXPORTS:
        from asgs.plans import commands

        return getattr(commands, name)
    if name in _SERVICE_EXPORTS:
        from asgs.plans import service

        return getattr(service, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "PlanStageComponent",
    "PlanStageDependencyEdge",
    "PlanStageDependencyGraph",
    "PlanStageDependencyNode",
    "PlanStageGraphDiagnostic",
    "build_plan_stage_dependency_graph",
    "validate_plan_stage_dependency_graph",
    "AddPlanStageCommand",
    "CreatePlanWithStagesCommand",
    "DeletePlanStageCommand",
    "DeletePlanWithStagesCommand",
    "PlanBundleAction",
    "PlanBundleActionValue",
    "PlanDraft",
    "PlanStageDraft",
    "PlanStageRevision",
    "PlanStageStructureUpdate",
    "UpdatePlanStructureCommand",
    "add_plan_stage",
    "create_plan_with_stages",
    "delete_plan_stage",
    "delete_plan_with_stages",
    "execute_plan_bundle",
    "update_plan_structure",
]
