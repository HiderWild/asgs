"""Plan/Stage/Task execution-status commands backed by one v3 bundle.

Each action walks the same durable-first path as the static-definition
lifecycle service (:mod:`asgs.core_records.service`): build a
:class:`SemanticBundleAction` with a live ``resolve_bundle`` and an immutable
``historical_matcher``, then commit it.  The ``§2.3`` transition table is
mirrored here exactly; ``block_*`` / ``rework_*`` additionally carry
``blocked_reason`` / ``rework_reason`` through the table's allowed-extra-fields
slot.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Literal, cast
from uuid import UUID

if TYPE_CHECKING:
    from asgs.records.loader import LoadedRecord

from asgs.application import AsgsApplication
from asgs.approval.models import ApprovalError, ApprovalView
from asgs.approval.store import ApprovalStore
from asgs.cancellation.service import cancellation_fence_open
from asgs.commands import (
    RecordBundleCommand,
    SetOperation,
    UnsetOperation,
    UpdateRecordCommand,
)
from asgs.core_records.service import _changed_lifecycle_fields, _decode_lifecycle_historical_update
from asgs.definitions.digest import definition_digest, plan_aggregate_digest
from asgs.errors import AsgsError, ErrorCode
from asgs.local_store.store import LocalStore
from asgs.project import ProjectContext
from asgs.transactions.bundle_writer import (
    McpBundleCommitResult,
    SemanticBundleAction,
    commit_mcp_semantic_bundle_action,
)
from asgs.transactions.hashing import semantic_hash
from asgs.transactions.mcp_models import McpTransactionPlanV3
from asgs.workspaces import WorkspaceCatalog


ExecutionStatusAction = Literal[
    "start_plan",
    "pause_plan",
    "resume_plan",
    "block_plan",
    "start_stage",
    "pause_stage",
    "resume_stage",
    "block_stage",
    "rework_stage",
    "cancel_stage",
    "start_task",
    "pause_task",
    "resume_task",
    "block_task",
    "rework_task",
    "cancel_task",
]

_EXECUTION_TARGETS: dict[
    ExecutionStatusAction, tuple[frozenset[str], str, frozenset[str], str, frozenset[str]]
] = {
    "start_plan": (
        frozenset({"Plan"}),
        "execution_status",
        frozenset({"not_started"}),
        "active",
        frozenset(),
    ),
    "pause_plan": (
        frozenset({"Plan"}),
        "execution_status",
        frozenset({"active"}),
        "paused",
        frozenset(),
    ),
    "resume_plan": (
        frozenset({"Plan"}),
        "execution_status",
        frozenset({"paused"}),
        "active",
        frozenset(),
    ),
    "block_plan": (
        frozenset({"Plan"}),
        "execution_status",
        frozenset({"active", "paused"}),
        "blocked",
        frozenset({"blocked_reason"}),
    ),
    "start_stage": (
        frozenset({"PlanStage"}),
        "status",
        frozenset({"planned", "blocked", "rework_required"}),
        "active",
        frozenset({"blocked_reason", "rework_reason"}),
    ),
    "pause_stage": (
        frozenset({"PlanStage"}),
        "status",
        frozenset({"active"}),
        "paused",
        frozenset(),
    ),
    "resume_stage": (
        frozenset({"PlanStage"}),
        "status",
        frozenset({"paused"}),
        "active",
        frozenset(),
    ),
    "block_stage": (
        frozenset({"PlanStage"}),
        "status",
        frozenset({"active", "paused"}),
        "blocked",
        frozenset({"blocked_reason"}),
    ),
    "rework_stage": (
        frozenset({"PlanStage"}),
        "status",
        frozenset({"completed"}),
        "rework_required",
        frozenset({"rework_reason"}),
    ),
    "cancel_stage": (
        frozenset({"PlanStage"}),
        "status",
        frozenset({"planned", "active", "paused", "blocked"}),
        "cancelled",
        frozenset(),
    ),
    "start_task": (
        frozenset({"Task"}),
        "status",
        frozenset({"planned", "blocked", "rework_required"}),
        "active",
        frozenset({"blocked_reason", "rework_reason"}),
    ),
    "pause_task": (
        frozenset({"Task"}),
        "status",
        frozenset({"active"}),
        "paused",
        frozenset(),
    ),
    "resume_task": (
        frozenset({"Task"}),
        "status",
        frozenset({"paused"}),
        "active",
        frozenset(),
    ),
    "block_task": (
        frozenset({"Task"}),
        "status",
        frozenset({"active", "paused"}),
        "blocked",
        frozenset({"blocked_reason"}),
    ),
    "rework_task": (
        frozenset({"Task"}),
        "status",
        frozenset({"completed"}),
        "rework_required",
        frozenset({"rework_reason"}),
    ),
    "cancel_task": (
        frozenset({"Task"}),
        "status",
        frozenset({"planned", "active", "paused", "blocked"}),
        "cancelled",
        frozenset(),
    ),
}

# §9.2 step 2: only plan-level activation and resumption are approval-gated.
_APPROVAL_GATED_ACTIONS = frozenset({"start_plan", "resume_plan"})

# Recovery starts (spec §8.4/§8.5 lines 571/641): a ``start_stage`` /
# ``start_task`` recovering from ``blocked`` / ``rework_required`` clears
# exactly the reason its before state carries (spec line 1098); the cleared
# value is derived from the transition, never caller input.  ``planned``
# starts carry no reason change.
_RECOVERY_REASON_FIELD_BY_SOURCE: dict[str, str] = {
    "blocked": "blocked_reason",
    "rework_required": "rework_reason",
}

# §9.3 step 4: a pending cancellation blocks every start-class command for
# the affected Plan (the fence check runs before the approval gate so an
# in-flight cancellation always wins over a stale approval).
_FENCE_GATED_ACTIONS = frozenset({"start_plan", "resume_plan", "start_stage", "start_task"})


def _execution_reason_field(action: ExecutionStatusAction) -> str | None:
    """Return the one reason field a block/rework action carries, if any."""
    allowed_extra_fields = _EXECUTION_TARGETS[action][4]
    return next(iter(allowed_extra_fields)) if len(allowed_extra_fields) == 1 else None


def _invalid_execution_target(record_id: str, action: ExecutionStatusAction) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Execution-status target is invalid.",
        details={"record_id": record_id, "action": action},
    )


def _invalid_execution_reason(record_id: str, action: ExecutionStatusAction) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Execution-status block/rework actions require a non-empty reason.",
        details={"record_id": record_id, "action": action},
    )


def _invalid_execution_state(
    record_id: str,
    field: str,
    current: object,
    target: str,
    action: ExecutionStatusAction,
) -> AsgsError:
    """Mirror the final mutation policy when a new action is not transitionable."""
    return AsgsError(
        ErrorCode.INVALID_STATE_TRANSITION,
        "Generic record mutation is not permitted in the current lifecycle state.",
        details={
            "record_id": record_id,
            "field": field,
            "current": current,
            "requested": target,
            "required_command": action,
        },
    )


def _execution_fingerprint(
    *,
    workspace_id: UUID,
    request_id: str,
    action: ExecutionStatusAction,
    record_id: str,
    expected_revision: int,
) -> str:
    """Bind an execution-status request to its closed typed meaning, not raw writes."""
    return semantic_hash(
        {
            "schema": "asgs-mcp-execution-status-action/v1",
            "action": action,
            "workspace_id": str(workspace_id),
            "request_id": request_id,
            "record_id": record_id,
            "expected_revision": expected_revision,
        }
    )


def _approval_gate_error(
    reason: str,
    subject_type: str,
    subject_id: str,
    action: ExecutionStatusAction,
    *,
    state: str | None,
    plan_id: str | None = None,
) -> AsgsError:
    """Build the one §9.2 step 2 rejection for a missing/unfresh approval.

    ``approval_missing`` and ``approval_stale`` are reference problems (the
    current Approval does not exist, or its digest binding no longer matches
    the snapshot); ``approval_not_approved`` is a state-machine problem (the
    current Approval exists but is not in ``approved``).  Recovery starts
    carry the owning ``plan_id`` explicitly (spec line 1099).
    """
    if reason == "approval_not_approved":
        code = ErrorCode.INVALID_STATE_TRANSITION
        message = "Plan activation requires an approved Approval for every subject."
    else:
        code = ErrorCode.REFERENCE_VIOLATION
        message = "Plan activation requires a current fresh Approval for every subject."
    details: dict[str, object] = {
        "reason": reason,
        "subject_type": subject_type,
        "subject_id": subject_id,
        "action": action,
    }
    if state is not None:
        details["state"] = state
    if plan_id is not None:
        details["plan_id"] = plan_id
    return AsgsError(code, message, details=details)


def _snapshot_subject_digest(
    opened: AsgsApplication, subject_type: str, subject_id: str
) -> str | None:
    """Digest of one approval subject against the open snapshot, or None.

    Mirrors ``approval.service._current_digest_or_none``; a subject whose
    record cannot be resolved reads as stale (it cannot be verified).
    """
    try:
        if subject_type == "requirement":
            record = opened.records.by_id.get(subject_id)
            if record is None or record.type != "Requirement":
                raise ApprovalError(
                    ErrorCode.INVALID_RECORD,
                    "Approval subject record does not exist.",
                    details={"subject_type": subject_type, "subject_id": subject_id},
                )
            return definition_digest(record, opened.registry)
        return plan_aggregate_digest(opened.records, subject_id, opened.registry)
    except (ApprovalError, ValueError):
        return None


def _approval_view_for_snapshot(
    opened: AsgsApplication,
    local_store: LocalStore,
    context: ProjectContext,
    *,
    subject_type: str,
    subject_id: str,
) -> ApprovalView | None:
    """Current Approval for one subject, computed against the open snapshot.

    Equivalent to ``approval.service.current_approval`` but the digest comes
    from the already-open, lock-held snapshot instead of a second
    ``AsgsApplication.open`` — inside the workspace write lock the two are
    the same state, and this keeps the gate testable against in-memory
    snapshots.  Read-only: never takes a lock or writes.
    """
    current = ApprovalStore(local_store, context.state_root).get(subject_type, subject_id)
    if current is None:
        return None
    return ApprovalView.from_approval(
        current,
        stale=_snapshot_subject_digest(opened, subject_type, subject_id) != current.subject_digest,
    )


def _preflight_plan_approval_gate(
    opened: AsgsApplication,
    context: ProjectContext,
    *,
    action: ExecutionStatusAction,
    plan_id: str,
) -> None:
    """Enforce spec §9.2 step 2: active Requirements plus fresh approvals.

    Runs inside the writer's lock on the same snapshot the bundle is planned
    against.  Only the approval gate lives here; reference integrity, DAG
    legality, binding readiness and ready-stage scans (§9.2 steps 3-7) are
    outside this slice, and the check never alters the bundle shape or the
    historical matcher, so durable replay stays idempotent.
    """
    plan = opened.records.by_id.get(plan_id)
    if plan is None or plan.type != "Plan":
        return  # the transition check already rejected the target record
    requirement_ids = cast(Sequence[str], plan.data.get("requirement_ids") or ())
    local_store = LocalStore(context.state_root)
    for requirement_id in requirement_ids:
        requirement = opened.records.by_id.get(requirement_id)
        if (
            requirement is None
            or requirement.type != "Requirement"
            or requirement.data.get("lifecycle_status") != "active"
        ):
            status = (
                requirement.data.get("lifecycle_status")
                if requirement is not None and requirement.type == "Requirement"
                else "missing"
            )
            raise AsgsError(
                ErrorCode.INVALID_STATE_TRANSITION,
                "Plan activation requires every referenced Requirement to be active.",
                details={
                    "reason": "requirement_inactive",
                    "requirement_id": requirement_id,
                    "lifecycle_status": status,
                    "action": action,
                },
            )
    plan_approval = _approval_view_for_snapshot(
        opened,
        local_store,
        context,
        subject_type="plan",
        subject_id=plan_id,
    )
    if plan_approval is None:
        raise _approval_gate_error("approval_missing", "plan", plan_id, action, state=None)
    if plan_approval.stale:
        raise _approval_gate_error(
            "approval_stale", "plan", plan_id, action, state=plan_approval.state
        )
    if plan_approval.state != "approved":
        raise _approval_gate_error(
            "approval_not_approved",
            "plan",
            plan_id,
            action,
            state=plan_approval.state,
        )
    for requirement_id in requirement_ids:
        requirement_approval = _approval_view_for_snapshot(
            opened,
            local_store,
            context,
            subject_type="requirement",
            subject_id=requirement_id,
        )
        if requirement_approval is None:
            raise _approval_gate_error(
                "approval_missing",
                "requirement",
                requirement_id,
                action,
                state=None,
            )
        if requirement_approval.stale:
            raise _approval_gate_error(
                "approval_stale",
                "requirement",
                requirement_id,
                action,
                state=requirement_approval.state,
            )
        if requirement_approval.state != "approved":
            raise _approval_gate_error(
                "approval_not_approved",
                "requirement",
                requirement_id,
                action,
                state=requirement_approval.state,
            )


def _preflight_recovery_plan_approval(
    opened: AsgsApplication,
    context: ProjectContext,
    *,
    action: ExecutionStatusAction,
    plan_id: str,
) -> None:
    """Recheck the owning Plan's Approval freshness for recovery activation.

    Spec §9.2 line 1099: every activation rechecks Approval freshness.
    Ordinary ``planned → active`` starts keep the existing contract (no
    recheck); only recovery from ``blocked`` / ``rework_required`` re-reads
    the parent Plan Approval, inside the writer's lock on the same snapshot
    the bundle is planned against.  Read-only like the plan-level gate: it
    never alters the bundle shape or the historical matcher, so durable
    replay stays idempotent.
    """
    local_store = LocalStore(context.state_root)
    plan_approval = _approval_view_for_snapshot(
        opened,
        local_store,
        context,
        subject_type="plan",
        subject_id=plan_id,
    )
    if plan_approval is None:
        raise _approval_gate_error(
            "approval_missing",
            "plan",
            plan_id,
            action,
            state=None,
            plan_id=plan_id,
        )
    if plan_approval.stale:
        raise _approval_gate_error(
            "approval_stale",
            "plan",
            plan_id,
            action,
            state=plan_approval.state,
            plan_id=plan_id,
        )
    if plan_approval.state != "approved":
        raise _approval_gate_error(
            "approval_not_approved",
            "plan",
            plan_id,
            action,
            state=plan_approval.state,
            plan_id=plan_id,
        )


def _fenced_plan_id(
    opened: AsgsApplication,
    action: ExecutionStatusAction,
    record_id: str,
    record: "LoadedRecord",
) -> str:
    """Return the Plan id a start-class action targets, for the cancellation fence.

    Plan-level actions target the record itself; Stage and Task actions climb
    to their owning Plan through the snapshot.  The transition check has
    already narrowed the record type, so a missing or mis-typed ancestor is a
    broken record set rather than a fence failure.
    """
    if action in {"start_plan", "resume_plan"}:
        return record_id
    if action == "start_stage":
        plan_id = record.data.get("plan_id")
        if type(plan_id) is not str:
            raise _invalid_execution_target(record_id, action)
        return plan_id
    stage_id = record.data.get("stage_id")
    stage = opened.records.by_id.get(stage_id) if type(stage_id) is str else None
    if stage is None or stage.type != "PlanStage":
        raise _invalid_execution_target(record_id, action)
    plan_id = stage.data.get("plan_id")
    if type(plan_id) is not str:
        raise _invalid_execution_target(record_id, action)
    return plan_id


def _preflight_cancellation_fence(
    context: ProjectContext,
    *,
    action: ExecutionStatusAction,
    plan_id: str,
) -> None:
    """Refuse start-class commands while a cancellation for the Plan is pending.

    Runs inside the writer's lock on the same snapshot the bundle is planned
    against (adjacent to the §9.2 approval gate, and before it).  The check is
    a live execution-time guard only: it never alters the bundle shape or the
    historical matcher, so durable replay stays idempotent.
    """
    local_store = LocalStore(context.state_root)
    action_id = cancellation_fence_open(local_store, context.state_root, plan_id)
    if action_id is None:
        return
    raise AsgsError(
        ErrorCode.INVALID_STATE_TRANSITION,
        "Plan cancellation is pending; execution commands are refused until it settles.",
        details={
            "reason": "cancellation_pending",
            "action_id": action_id,
            "plan_id": plan_id,
            "action": action,
        },
    )


def _resolved_execution_bundle(
    opened: AsgsApplication,
    *,
    context: ProjectContext,
    workspace_id: UUID,
    request_id: str,
    action: ExecutionStatusAction,
    record_id: str,
    expected_revision: int,
    reason: str | None,
) -> RecordBundleCommand:
    """Resolve the one fresh execution-status update while the writer holds its lock."""
    record = opened.records.by_id.get(record_id)
    allowed_types, state_field, source_states, target_state, _allowed_extra_fields = (
        _EXECUTION_TARGETS[action]
    )
    if record is None or record.type not in allowed_types:
        raise _invalid_execution_target(record_id, action)
    current = record.data.get(state_field)
    if current not in source_states:
        raise _invalid_execution_state(record_id, state_field, current, target_state, action)
    if action in _FENCE_GATED_ACTIONS:
        _preflight_cancellation_fence(
            context,
            action=action,
            plan_id=_fenced_plan_id(opened, action, record_id, record),
        )
    if action in _APPROVAL_GATED_ACTIONS:
        _preflight_plan_approval_gate(opened, context, action=action, plan_id=record_id)
    elif action in {"start_stage", "start_task"} and current in _RECOVERY_REASON_FIELD_BY_SOURCE:
        # Recovery activation rechecks the parent Plan's Approval freshness
        # after the cancellation fence (spec line 1099).
        _preflight_recovery_plan_approval(
            opened,
            context,
            action=action,
            plan_id=_fenced_plan_id(opened, action, record_id, record),
        )
    operations: list[SetOperation | UnsetOperation] = [
        SetOperation(field=state_field, value=target_state)
    ]
    reason_field = _execution_reason_field(action)
    if reason_field is not None:
        if type(reason) is not str or not reason:
            raise _invalid_execution_reason(record_id, action)
        operations.append(SetOperation(field=reason_field, value=reason))
    elif action in {"start_stage", "start_task"} and current in _RECOVERY_REASON_FIELD_BY_SOURCE:
        # Recovery start: clear the reason the before state carries.  The
        # cleared value is derived from the transition, never caller input.
        # The registry's text fields are non-nullable, so the clear is an
        # unset operation (the absent field reads as None); a before record
        # that never carried the reason needs no clear at all.
        cleared = _RECOVERY_REASON_FIELD_BY_SOURCE[current]
        if cleared in record.data:
            operations.append(UnsetOperation(field=cleared))
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=action,
        commands=(
            UpdateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type=record.type,
                record_id=record_id,
                expected_revision=expected_revision,
                operations=tuple(operations),
            ),
        ),
    )


def _reconstruct_execution_historical_bundle(
    plan: McpTransactionPlanV3,
    *,
    workspace_id: UUID,
    request_id: str,
    action: ExecutionStatusAction,
    record_id: str,
    expected_revision: int,
    reason: str | None,
) -> RecordBundleCommand:
    """Reconstruct only the named execution-status update proven by durable history.

    This matcher never reads live records or a Registry.  It rejects any effect
    that could not have been issued by the one typed action, then hands the
    reconstructed raw command back to the standard evidence validator for exact
    paths, hashes, metadata, and before/after operation validation.
    """
    before, after = _decode_lifecycle_historical_update(plan)
    allowed_types, state_field, source_states, target_state, _allowed_extra_fields = (
        _EXECUTION_TARGETS[action]
    )
    if (
        before.record_id != record_id
        or after.record_id != record_id
        or before.record_type != after.record_type
        or before.record_type not in allowed_types
        or before.revision != expected_revision
        or after.revision != expected_revision + 1
    ):
        raise ValueError("execution history does not match the typed target")
    before_data: Mapping[str, object] = before.data
    after_data: Mapping[str, object] = after.data
    if (
        before_data.get(state_field) not in source_states
        or after_data.get(state_field) != target_state
    ):
        raise ValueError("execution history does not match the required state transition")

    before_state = before_data.get(state_field)
    changed_fields = _changed_lifecycle_fields(before_data, after_data)
    allowed_changed_fields = {state_field}
    operations: list[SetOperation | UnsetOperation] = [
        SetOperation(field=state_field, value=target_state)
    ]
    reason_field = _execution_reason_field(action)
    if reason_field is not None:
        if reason_field not in changed_fields:
            raise ValueError("execution history must carry the block/rework reason")
        value = after_data.get(reason_field)
        if type(value) is not str or value != reason:
            raise ValueError("execution history does not match the supplied reason")
        allowed_changed_fields.add(reason_field)
        operations.append(SetOperation(field=reason_field, value=value))
    elif (
        action in {"start_stage", "start_task"} and before_state in _RECOVERY_REASON_FIELD_BY_SOURCE
    ):
        # Recovery shape: the before state's own reason may appear only as a
        # cleared field (absent, or present as None); any other change is
        # rejected.  The reconstructed clear is an unset operation, exactly
        # what the resolver committed.
        cleared = _RECOVERY_REASON_FIELD_BY_SOURCE[before_state]
        if cleared in changed_fields:
            if after_data.get(cleared) is not None:
                raise ValueError("execution history does not match the cleared reason")
            allowed_changed_fields.add(cleared)
            operations.append(UnsetOperation(field=cleared))
    if changed_fields != frozenset(allowed_changed_fields):
        raise ValueError("execution history contains an unexpected record mutation")
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=action,
        commands=(
            UpdateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type=before.record_type,
                record_id=record_id,
                expected_revision=expected_revision,
                operations=tuple(operations),
            ),
        ),
    )


def execution_status_action(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    action: ExecutionStatusAction,
    record_id: str,
    expected_revision: int,
    reason: str | None = None,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Issue one typed execution-status transition through durable-first replay."""
    request_fingerprint = _execution_fingerprint(
        workspace_id=workspace_id,
        request_id=request_id,
        action=action,
        record_id=record_id,
        expected_revision=expected_revision,
    )
    semantic_action = SemanticBundleAction(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=action,
        request_fingerprint=request_fingerprint,
        resolve_bundle=lambda opened: _resolved_execution_bundle(
            opened,
            context=context,
            workspace_id=workspace_id,
            request_id=request_id,
            action=action,
            record_id=record_id,
            expected_revision=expected_revision,
            reason=reason,
        ),
        historical_matcher=lambda plan: _reconstruct_execution_historical_bundle(
            plan,
            workspace_id=workspace_id,
            request_id=request_id,
            action=action,
            record_id=record_id,
            expected_revision=expected_revision,
            reason=reason,
        ),
    )
    return commit_mcp_semantic_bundle_action(
        context,
        catalog,
        semantic_action,
        lock_timeout=lock_timeout,
    )


__all__ = [
    "ExecutionStatusAction",
    "execution_status_action",
]
