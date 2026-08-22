"""Atomic Plan and PlanStage structure services backed by one durable v3 bundle."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import TypeVar
from uuid import UUID

from asgs.application import AsgsApplication
from asgs.approval.store import ApprovalStore
from asgs.commands import (
    CreateRecordCommand,
    DeleteRecordCommand,
    JsonValue,
    RecordBundleCommand,
    SetOperation,
    UpdateRecordCommand,
    external_inbound_references,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.local_store.store import LocalStore
from asgs.plans.commands import (
    AddPlanStageCommand,
    CreatePlanWithStagesCommand,
    DeletePlanStageCommand,
    DeletePlanWithStagesCommand,
    PlanBundleActionValue,
    PlanDraft,
    PlanStageDraft,
    UpdatePlanStructureCommand,
    _PlanBundleModel,
)
from asgs.project import ProjectContext
from asgs.records import LoadedRecord
from asgs.transactions.bundle_writer import McpBundleCommitResult, commit_mcp_record_bundle
from asgs.transactions.hashing import semantic_hash
from asgs.workspaces import WorkspaceCatalog


_PlanActionT = TypeVar("_PlanActionT", bound=_PlanBundleModel)
_RESULT_TYPES = frozenset({"TaskResult", "StageResult"})
_APPROVAL_TYPES = frozenset({"Approval", "PlanApproval"})


def _rebuild(command: _PlanActionT, expected_type: type[_PlanActionT]) -> _PlanActionT:
    if type(command) is not expected_type:
        raise TypeError(f"command must be an exact {expected_type.__name__}")
    return expected_type.rebuild(command)


def _invalid_target(record_id: str, action: str, reason: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Plan structure action target is invalid.",
        details={"record_id": record_id, "action": action, "reason": reason},
    )


def _state_transition(
    record: LoadedRecord, action: str, field: str, requested: object
) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_STATE_TRANSITION,
        "Plan structure action is not permitted in the current lifecycle state.",
        details={
            "record_id": record.record_id,
            "field": field,
            "current": record.data.get(field),
            "requested": requested,
            "required_command": action,
        },
    )


def _reference_violation(record_id: str, references: Sequence[Mapping[str, str]]) -> AsgsError:
    return AsgsError(
        ErrorCode.REFERENCE_VIOLATION,
        "Plan structure action would leave inbound references behind.",
        details={"record_id": record_id, "references": [dict(item) for item in references]},
    )


def _plan(opened: AsgsApplication, plan_id: str, action: str) -> LoadedRecord:
    record = opened.records.by_id.get(plan_id)
    if record is None or record.type != "Plan":
        raise _invalid_target(plan_id, action, "plan_missing")
    if record.data.get("execution_status") != "not_started":
        raise _state_transition(record, action, "execution_status", "not_started")
    return record


def _stage(opened: AsgsApplication, plan_id: str, stage_id: str, action: str) -> LoadedRecord:
    record = opened.records.by_id.get(stage_id)
    if record is None or record.type != "PlanStage":
        raise _invalid_target(stage_id, action, "stage_missing")
    if record.data.get("plan_id") != plan_id:
        raise _invalid_target(stage_id, action, "stage_not_in_plan")
    if record.data.get("status") != "planned":
        raise _state_transition(record, action, "status", "planned")
    return record


def _plan_stages(opened: AsgsApplication, plan_id: str) -> tuple[LoadedRecord, ...]:
    return tuple(
        sorted(
            (
                record
                for record in opened.records.by_id.values()
                if record.type == "PlanStage" and record.data.get("plan_id") == plan_id
            ),
            key=lambda record: record.record_id,
        )
    )


def _plan_fields(plan: PlanDraft) -> dict[str, JsonValue]:
    return {
        "summary": plan.summary,
        "description": plan.description,
        "requirement_ids": list(plan.requirement_ids),
        "included_components": list(plan.included_components),
        "included_paths": list(plan.included_paths),
        "included_behaviors": list(plan.included_behaviors),
        "excluded_components": list(plan.excluded_components),
        "excluded_paths": list(plan.excluded_paths),
        "excluded_behaviors": list(plan.excluded_behaviors),
        "execution_status": "not_started",
    }


def _stage_fields(plan_id: str, stage: PlanStageDraft) -> dict[str, JsonValue]:
    fields: dict[str, JsonValue] = {
        "plan_id": plan_id,
        "ordinal": stage.ordinal,
        "summary": stage.summary,
        "description": stage.description,
        "status": "planned",
        "depends_on_stage_ids": list(stage.depends_on_stage_ids),
        "entry_conditions": list(stage.entry_conditions),
        "expected_results": list(stage.expected_results),
        "completion_conditions": list(stage.completion_conditions),
    }
    if stage.speculative_start_forbidden is not None:
        fields["speculative_start_forbidden"] = stage.speculative_start_forbidden
    for prefix in ("default_agent_profile", "coordinator_profile"):
        for suffix in ("id", "revision", "digest"):
            value = getattr(stage, f"{prefix}_{suffix}")
            if value is not None:
                fields[f"{prefix}_{suffix}"] = value
    return fields


def _bundle(
    *,
    workspace_id: UUID,
    request_id: str,
    command_name: str,
    commands: tuple[CreateRecordCommand | UpdateRecordCommand | DeleteRecordCommand, ...],
) -> RecordBundleCommand:
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=command_name,
        commands=commands,
    )


def _action_request_fingerprint(command: _PlanBundleModel) -> str:
    """Bind durable replay to the complete typed Plan action, not just raw mutations."""
    return semantic_hash(
        {
            "schema": "asgs-mcp-plan-structure-action/v1",
            "action": command.model_dump(mode="json"),
        }
    )


def _commit_action(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    command: _PlanBundleModel,
    bundle: RecordBundleCommand,
    *,
    preflight: Callable[[AsgsApplication], None],
    lock_timeout: float,
) -> McpBundleCommitResult:
    """Commit a typed action with durable-first replay and locked live validation."""
    return commit_mcp_record_bundle(
        context,
        catalog,
        bundle,
        request_fingerprint=_action_request_fingerprint(command),
        preflight=preflight,
        lock_timeout=lock_timeout,
    )


def _stage_deletion_references(
    opened: AsgsApplication, stage: LoadedRecord, context: ProjectContext
) -> tuple[Mapping[str, str], ...]:
    references: list[Mapping[str, str]] = list(
        external_inbound_references(opened.records, opened.registry, stage.record_id)
    )
    references.extend(_stage_deletion_dynamic_fact_references(opened, stage, context))
    return tuple(references)


def _stage_deletion_dynamic_fact_references(
    opened: AsgsApplication, stage: LoadedRecord, context: ProjectContext
) -> tuple[Mapping[str, str], ...]:
    """Find future facts that have no Phase 1C typed-reference declaration yet.

    Approvals are local objects (never Git records), so the defensive Git
    scan below can never see them; the current local Approval of the Stage's
    owning Plan is the new blocking source — its aggregate digest covers the
    Stage, and any state blocks deletion.
    """
    stage_id = stage.record_id
    references: list[Mapping[str, str]] = []
    for record in opened.records.by_id.values():
        if record.type in _APPROVAL_TYPES and (
            record.data.get("subject_id") == stage_id or record.data.get("stage_id") == stage_id
        ):
            references.append({"record_id": record.record_id, "reason": "approval_for_stage"})
        if record.type in _RESULT_TYPES and (
            record.data.get("stage_id") == stage_id
            or (
                record.data.get("subject_type") == "stage"
                and record.data.get("subject_id") == stage_id
            )
        ):
            references.append({"record_id": record.record_id, "reason": "result_for_stage"})
    plan_id = stage.data.get("plan_id")
    if type(plan_id) is str:
        plan_approval = ApprovalStore(LocalStore(context.state_root), context.state_root).get(
            "plan", plan_id
        )
        if plan_approval is not None:
            references.append({"record_id": plan_approval.id, "reason": "approval_in_plan"})
    return tuple(references)


def _preflight_create_plan_with_stages(
    _opened: AsgsApplication,
    _command: CreatePlanWithStagesCommand,
) -> None:
    """Keep create on the same durable action path; final-set planning validates it."""


def _preflight_add_plan_stage(opened: AsgsApplication, command: AddPlanStageCommand) -> None:
    _plan(opened, command.plan_id, command.action)


def _preflight_update_plan_structure(
    opened: AsgsApplication,
    command: UpdatePlanStructureCommand,
) -> None:
    _plan(opened, command.plan_id, command.action)
    for update in command.stage_updates:
        _stage(opened, command.plan_id, update.stage_id, command.action)


def _preflight_delete_plan_stage(
    opened: AsgsApplication,
    command: DeletePlanStageCommand,
    context: ProjectContext,
) -> None:
    _plan(opened, command.plan_id, command.action)
    stage = _stage(opened, command.plan_id, command.stage_id, command.action)
    if len(_plan_stages(opened, command.plan_id)) <= 1:
        raise _invalid_target(command.plan_id, command.action, "plan_requires_stage")
    references = _stage_deletion_references(opened, stage, context)
    if references:
        raise _reference_violation(stage.record_id, references)


def _preflight_delete_plan_with_stages(
    opened: AsgsApplication,
    command: DeletePlanWithStagesCommand,
    context: ProjectContext,
) -> None:
    plan = _plan(opened, command.plan_id, command.action)
    stages = _plan_stages(opened, command.plan_id)
    for stage in stages:
        _stage(opened, command.plan_id, stage.record_id, command.action)
    expected_by_stage = {
        revision.stage_id: revision.expected_revision for revision in command.stage_revisions
    }
    if set(expected_by_stage) != {stage.record_id for stage in stages}:
        raise _invalid_target(command.plan_id, command.action, "stage_revision_set_mismatch")
    blockers = _plan_delete_blockers(opened, plan, stages, context)
    if blockers:
        raise _reference_violation(command.plan_id, blockers)


def _plan_delete_blockers(
    opened: AsgsApplication,
    plan: LoadedRecord,
    stages: Sequence[LoadedRecord],
    context: ProjectContext,
) -> tuple[Mapping[str, str], ...]:
    """Find current Task/Approval/Result facts that make Plan removal unsafe.

    Approvals are local objects (never Git records), so the defensive Git
    scan below can never see them; the Plan's own current local Approval is
    the new blocking source — its aggregate digest covers every Stage and
    Task, and any state blocks deletion.  The defensive branch stays for
    future Git record types that must not silently relax this destructive
    action.  Unknown non-system record types are left alone; they have no
    declared ownership relation to this Plan.
    """
    plan_id = plan.record_id
    stage_ids = {stage.record_id for stage in stages}
    blockers: list[Mapping[str, str]] = []
    task_ids: set[str] = set()
    for record in opened.records.by_id.values():
        if record.type == "Task" and record.data.get("stage_id") in stage_ids:
            task_ids.add(record.record_id)
            blockers.append({"record_id": record.record_id, "reason": "task_in_plan"})
    for record in opened.records.by_id.values():
        if record.type in _APPROVAL_TYPES and (
            record.data.get("subject_id") in stage_ids | task_ids
            or record.data.get("plan_id") == plan_id
            or (
                record.data.get("subject_type") == "plan"
                and record.data.get("subject_id") == plan_id
            )
        ):
            blockers.append({"record_id": record.record_id, "reason": "approval_in_plan"})
        if record.type not in _RESULT_TYPES:
            continue
        if (
            record.data.get("stage_id") in stage_ids
            or record.data.get("task_id") in task_ids
            or record.data.get("subject_id") in stage_ids | task_ids
        ):
            blockers.append({"record_id": record.record_id, "reason": "result_in_plan"})
    plan_approval = ApprovalStore(LocalStore(context.state_root), context.state_root).get(
        "plan", plan_id
    )
    if plan_approval is not None:
        blockers.append({"record_id": plan_approval.id, "reason": "approval_in_plan"})
    return tuple(blockers)


def create_plan_with_stages(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    command: CreatePlanWithStagesCommand,
    *,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Create one Plan and all of its one-to-fifteen initial Stages atomically."""
    command = _rebuild(command, CreatePlanWithStagesCommand)
    commands = (
        CreateRecordCommand(
            workspace_id=command.workspace_id,
            request_id=command.request_id,
            record_type="Plan",
            record_id=command.plan.plan_id,
            expected_revision=0,
            fields=_plan_fields(command.plan),
        ),
        *(
            CreateRecordCommand(
                workspace_id=command.workspace_id,
                request_id=command.request_id,
                record_type="PlanStage",
                record_id=stage.stage_id,
                expected_revision=0,
                fields=_stage_fields(command.plan.plan_id, stage),
            )
            for stage in command.stages
        ),
    )
    bundle = _bundle(
        workspace_id=command.workspace_id,
        request_id=command.request_id,
        command_name=command.action,
        commands=commands,
    )
    return _commit_action(
        context,
        catalog,
        command,
        bundle,
        preflight=lambda opened: _preflight_create_plan_with_stages(opened, command),
        lock_timeout=lock_timeout,
    )


def add_plan_stage(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    command: AddPlanStageCommand,
    *,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Append one planned Stage to an unstarted Plan in one durable bundle."""
    command = _rebuild(command, AddPlanStageCommand)
    bundle = _bundle(
        workspace_id=command.workspace_id,
        request_id=command.request_id,
        command_name=command.action,
        commands=(
            CreateRecordCommand(
                workspace_id=command.workspace_id,
                request_id=command.request_id,
                record_type="PlanStage",
                record_id=command.stage.stage_id,
                expected_revision=0,
                fields=_stage_fields(command.plan_id, command.stage),
            ),
        ),
    )
    return _commit_action(
        context,
        catalog,
        command,
        bundle,
        preflight=lambda opened: _preflight_add_plan_stage(opened, command),
        lock_timeout=lock_timeout,
    )


def update_plan_structure(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    command: UpdatePlanStructureCommand,
    *,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Apply all ordinal/dependency replacements against one final Stage graph."""
    command = _rebuild(command, UpdatePlanStructureCommand)
    bundle = _bundle(
        workspace_id=command.workspace_id,
        request_id=command.request_id,
        command_name=command.action,
        commands=tuple(
            UpdateRecordCommand(
                workspace_id=command.workspace_id,
                request_id=command.request_id,
                record_type="PlanStage",
                record_id=update.stage_id,
                expected_revision=update.expected_revision,
                operations=(
                    SetOperation(field="ordinal", value=update.ordinal),
                    SetOperation(
                        field="depends_on_stage_ids", value=list(update.depends_on_stage_ids)
                    ),
                ),
            )
            for update in command.stage_updates
        ),
    )
    return _commit_action(
        context,
        catalog,
        command,
        bundle,
        preflight=lambda opened: _preflight_update_plan_structure(opened, command),
        lock_timeout=lock_timeout,
    )


def delete_plan_stage(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    command: DeletePlanStageCommand,
    *,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Delete one unreferenced planned Stage without touching any sibling Stage."""
    command = _rebuild(command, DeletePlanStageCommand)
    bundle = _bundle(
        workspace_id=command.workspace_id,
        request_id=command.request_id,
        command_name=command.action,
        commands=(
            DeleteRecordCommand(
                workspace_id=command.workspace_id,
                request_id=command.request_id,
                record_type="PlanStage",
                record_id=command.stage_id,
                expected_revision=command.expected_revision,
            ),
        ),
    )
    return _commit_action(
        context,
        catalog,
        command,
        bundle,
        preflight=lambda opened: _preflight_delete_plan_stage(opened, command, context),
        lock_timeout=lock_timeout,
    )


def delete_plan_with_stages(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    command: DeletePlanWithStagesCommand,
    *,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Delete one unstarted Plan and exactly its known planned Stages atomically."""
    command = _rebuild(command, DeletePlanWithStagesCommand)
    bundle = _bundle(
        workspace_id=command.workspace_id,
        request_id=command.request_id,
        command_name=command.action,
        commands=(
            DeleteRecordCommand(
                workspace_id=command.workspace_id,
                request_id=command.request_id,
                record_type="Plan",
                record_id=command.plan_id,
                expected_revision=command.expected_revision,
            ),
            *(
                DeleteRecordCommand(
                    workspace_id=command.workspace_id,
                    request_id=command.request_id,
                    record_type="PlanStage",
                    record_id=revision.stage_id,
                    expected_revision=revision.expected_revision,
                )
                for revision in command.stage_revisions
            ),
        ),
    )
    return _commit_action(
        context,
        catalog,
        command,
        bundle,
        preflight=lambda opened: _preflight_delete_plan_with_stages(opened, command, context),
        lock_timeout=lock_timeout,
    )


def execute_plan_bundle(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    command: PlanBundleActionValue,
    *,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Dispatch one already-typed Plan structural action without a generic escape hatch."""
    if type(command) is CreatePlanWithStagesCommand:
        return create_plan_with_stages(context, catalog, command, lock_timeout=lock_timeout)
    if type(command) is AddPlanStageCommand:
        return add_plan_stage(context, catalog, command, lock_timeout=lock_timeout)
    if type(command) is UpdatePlanStructureCommand:
        return update_plan_structure(context, catalog, command, lock_timeout=lock_timeout)
    if type(command) is DeletePlanStageCommand:
        return delete_plan_stage(context, catalog, command, lock_timeout=lock_timeout)
    if type(command) is DeletePlanWithStagesCommand:
        return delete_plan_with_stages(context, catalog, command, lock_timeout=lock_timeout)
    raise TypeError("command must be one exact Plan bundle action")


__all__ = [
    "add_plan_stage",
    "create_plan_with_stages",
    "delete_plan_stage",
    "delete_plan_with_stages",
    "execute_plan_bundle",
    "update_plan_structure",
]
