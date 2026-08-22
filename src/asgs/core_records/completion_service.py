"""Evidence-gated completion transactions (TaskResult / StageResult / Plan).

``complete_task`` and ``complete_stage`` are two-mutation bundles (one result
create plus one status update) whose final shape and evidence gate are
enforced by :func:`asgs.core_records.mutation_policy.validate_completion_bundle_contexts`.
``complete_plan`` is the one Plan execution-status update (§2.3 ③) issued
when every Stage is completed with a current-valid StageResult, with
:func:`plan_completion_evidence` aggregating the completion evidence.
``record_test_evidence`` is the one system-only TestEvidence create; the
service computes the definition digests, the tested commit, and the tested
tree digest before the durable bundle is planned.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping, Sequence
from typing import Literal, cast
from uuid import UUID

from asgs.application import AsgsApplication
from asgs.audit.inventory import git_head, git_tree_digest
from asgs.commands import (
    CreateRecordCommand,
    JsonValue,
    RecordBundleCommand,
    SetOperation,
    UpdateRecordCommand,
)
from asgs.core_records.evidence_digest import (
    test_binding_definition_digest,
    test_case_definition_digest,
)
from asgs.core_records.models import TEST_CASE_RECORD_TYPES
from asgs.core_records.service import _changed_lifecycle_fields, _decode_lifecycle_historical_update
from asgs.errors import AsgsError, ErrorCode
from asgs.local_store.locking import local_store_lock
from asgs.local_store.store import LocalStore
from asgs.project import ProjectContext
from asgs.records import RecordSet
from asgs.records.loader import LoadedRecord
from asgs.records.meta import thaw_json
from asgs.transactions.bundle_writer import (
    McpBundleCommitResult,
    SemanticBundleAction,
    commit_mcp_semantic_bundle_action,
)
from asgs.transactions.evidence import DurableRecord, decode_historical_record
from asgs.transactions.hashing import semantic_hash
from asgs.transactions.mcp_models import McpTransactionPlanV3
from asgs.transactions.models import FileMutation
from asgs.workspaces import WorkspaceCatalog


CompletionAction = Literal["complete_task", "complete_stage", "complete_plan"]
_COMPLETABLE_STATES = frozenset({"active", "paused", "blocked"})
# §2.3 ③: ``complete_plan`` completes the Plan itself, so it has no result
# target here; its single Plan update is resolved by
# :func:`_resolved_plan_completion_bundle`.
_COMPLETION_TARGETS: dict[str, tuple[str, str, str]] = {
    "complete_task": ("TaskResult", "Task", "status"),
    "complete_stage": ("StageResult", "PlanStage", "status"),
}
_IDENTITY_FIELDS = frozenset({"id", "type", "_meta"})


def _invalid_completion_target(record_id: str, action: CompletionAction) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Completion target is invalid.",
        details={"record_id": record_id, "action": action},
    )


def _invalid_completion_state(
    record_id: str, current: object, action: CompletionAction
) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_STATE_TRANSITION,
        "Generic record mutation is not permitted in the current lifecycle state.",
        details={
            "record_id": record_id,
            "field": "status",
            "current": current,
            "requested": "completed",
            "required_command": action,
        },
    )


def _missing_evidence(record_id: str, action: CompletionAction) -> AsgsError:
    return AsgsError(
        ErrorCode.REFERENCE_VIOLATION,
        "Completion requires committed TestEvidence records.",
        details={"record_id": record_id, "action": action},
    )


def _invalid_evidence_target(evidence_id: str, reason: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "TestEvidence target is invalid.",
        details={"record_id": evidence_id, "reason": reason},
    )


def _validate_evidence_records(
    opened: AsgsApplication,
    test_evidence_ids: Sequence[str],
    record_id: str,
    action: CompletionAction,
) -> None:
    if not isinstance(test_evidence_ids, (list, tuple)) or not test_evidence_ids:
        raise _missing_evidence(record_id, action)
    for evidence_id in test_evidence_ids:
        if type(evidence_id) is not str:
            raise _missing_evidence(record_id, action)
        evidence = opened.records.by_id.get(evidence_id)
        if evidence is None or evidence.type != "TestEvidence":
            raise _missing_evidence(record_id, action)


def _result_fields(
    opened: AsgsApplication,
    *,
    action: CompletionAction,
    record_id: str,
    outcome: str,
    test_evidence_ids: Sequence[str],
    observed_at: str,
    summary: str | None,
    failure_class: str | None,
) -> dict[str, JsonValue]:
    if action == "complete_task":
        task = opened.records.by_id.get(record_id)
        if task is None or task.type != "Task":
            raise _invalid_completion_target(record_id, action)
        stage_id = task.data.get("stage_id")
        if type(stage_id) is not str:
            raise _invalid_completion_target(record_id, action)
        stage = opened.records.by_id.get(stage_id)
        if stage is None or stage.type != "PlanStage":
            raise _invalid_completion_target(record_id, action)
        plan_id = stage.data.get("plan_id")
        if type(plan_id) is not str:
            raise _invalid_completion_target(record_id, action)
        fields: dict[str, JsonValue] = {
            "task_id": record_id,
            "stage_id": stage_id,
            "plan_id": plan_id,
            "subject_type": "task",
            "subject_id": record_id,
        }
    else:
        stage = opened.records.by_id.get(record_id)
        if stage is None or stage.type != "PlanStage":
            raise _invalid_completion_target(record_id, action)
        plan_id = stage.data.get("plan_id")
        if type(plan_id) is not str:
            raise _invalid_completion_target(record_id, action)
        fields = {
            "stage_id": record_id,
            "plan_id": plan_id,
            "subject_type": "stage",
            "subject_id": record_id,
        }
    fields.update(
        {
            "outcome": outcome,
            "test_evidence_ids": list(test_evidence_ids),
            "observed_at": observed_at,
        }
    )
    if summary is not None:
        fields["summary"] = summary
    if failure_class is not None:
        fields["failure_class"] = failure_class
    return fields


def _frozen_stage_dependency_inputs(
    context: ProjectContext, stage_id: str
) -> list[dict[str, JsonValue]] | None:
    """The frozen dependency inputs of one Stage, read from the StartAction store.

    The latest action by ``created_at`` that claims the Stage (only actions
    that actually activated it — ``starting`` / ``running`` / ``completed``)
    holds the assignment frozen at extreme activation (§2.3 ⑤): the returned
    entries are item-for-item identical to that assignment, so the recorded
    ``StageResult.dependency_inputs`` can never diverge from the freeze.
    A Stage without any such assignment (an ordinary start) yields None and
    the result stays field-less — the normal completion path is untouched.
    This runs under the workspace write lock; the store's own local lock
    keeps the read consistent (lock order workspace → local).
    """
    from asgs.extreme.models import (  # noqa: PLC0415 - avoids the extreme→completion cycle.
        CorruptExtremePreparationError,
        START_ACTION_ACTIVE_STATUSES,
        StartActionView,
    )

    local_store = LocalStore(context.state_root)
    actions_dir = context.state_root / "local" / "extreme" / "actions"
    candidates: list[StartActionView] = []
    with local_store_lock(context.state_root):
        if not actions_dir.is_dir():
            return None
        for path in sorted(actions_dir.glob("*.yaml")):
            data = local_store.read_yaml(f"extreme/actions/{path.name}")
            if data is None or not isinstance(data, Mapping):
                raise CorruptExtremePreparationError(
                    ErrorCode.INVALID_RECORD,
                    "Local extreme start action data is missing or malformed.",
                    details={"rel": f"extreme/actions/{path.name}"},
                )
            try:
                action = StartActionView.from_data(data)
            except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
                raise CorruptExtremePreparationError(
                    ErrorCode.INVALID_RECORD,
                    "Local extreme start action data is malformed.",
                    details={"rel": f"extreme/actions/{path.name}"},
                ) from None
            if action.status not in START_ACTION_ACTIVE_STATUSES:
                continue
            if any(
                assignment.consumer_stage_id == stage_id for assignment in action.worker_assignments
            ):
                candidates.append(action)
    if not candidates:
        return None
    latest = max(candidates, key=lambda action: (action.created_at, action.start_action_id))
    assignment = next(
        item for item in latest.worker_assignments if item.consumer_stage_id == stage_id
    )
    return [cast(dict[str, JsonValue], entry.to_data()) for entry in assignment.dependency_inputs]


def _resolved_completion_bundle(
    opened: AsgsApplication,
    *,
    workspace_id: UUID,
    request_id: str,
    action: CompletionAction,
    record_id: str,
    expected_revision: int,
    result_id: str,
    outcome: str,
    test_evidence_ids: Sequence[str],
    observed_at: str,
    summary: str | None,
    failure_class: str | None,
) -> RecordBundleCommand:
    """Resolve the one fresh completion bundle while the writer holds its lock."""
    result_type, target_type, status_field = _COMPLETION_TARGETS[action]
    target = opened.records.by_id.get(record_id)
    if target is None or target.type != target_type:
        raise _invalid_completion_target(record_id, action)
    current = target.data.get(status_field)
    if current not in _COMPLETABLE_STATES:
        raise _invalid_completion_state(record_id, current, action)
    _validate_evidence_records(opened, test_evidence_ids, record_id, action)
    fields = _result_fields(
        opened,
        action=action,
        record_id=record_id,
        outcome=outcome,
        test_evidence_ids=test_evidence_ids,
        observed_at=observed_at,
        summary=summary,
        failure_class=failure_class,
    )
    if action == "complete_stage":
        # §2.3 ⑤: an extreme-claimed Stage completes with the frozen inputs of
        # its StartAction assignment (inside the writer's lock); an ordinary
        # Stage has no assignment and stays field-less.
        frozen_inputs = _frozen_stage_dependency_inputs(opened.context, record_id)
        if frozen_inputs is not None:
            fields["dependency_inputs"] = cast(JsonValue, frozen_inputs)
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=action,
        commands=(
            CreateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type=result_type,
                record_id=result_id,
                expected_revision=0,
                fields=fields,
            ),
            UpdateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type=target_type,
                record_id=record_id,
                expected_revision=expected_revision,
                operations=(SetOperation(field=status_field, value="completed"),),
            ),
        ),
    )


def _decode_historical_side(
    mutation: FileMutation, side: Literal["before", "after"]
) -> DurableRecord | None:
    encoded = mutation.before_bytes_b64 if side == "before" else mutation.after_bytes_b64
    if encoded is None:
        return None
    try:
        raw_bytes = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (UnicodeError, binascii.Error, ValueError) as error:
        raise ValueError("completion history contains invalid record bytes") from error
    return decode_historical_record(raw_bytes, mutation.repo_path, state="present")


def _decode_historical_mutation_cards(
    plan: McpTransactionPlanV3,
) -> tuple[tuple[DurableRecord | None, DurableRecord | None], ...]:
    if type(plan) is not McpTransactionPlanV3:
        raise ValueError("completion history must be a v3 plan")
    cards: list[tuple[DurableRecord | None, DurableRecord | None]] = []
    for mutation in plan.mutations:
        cards.append(
            (
                _decode_historical_side(mutation, "before"),
                _decode_historical_side(mutation, "after"),
            )
        )
    return tuple(cards)


def _reconstruct_completion_historical_bundle(
    plan: McpTransactionPlanV3,
    *,
    workspace_id: UUID,
    request_id: str,
    action: CompletionAction,
    record_id: str,
    expected_revision: int,
    result_id: str,
) -> RecordBundleCommand:
    """Reconstruct the completion bundle proven by durable v3 history.

    This matcher never reads live records or a Registry.  It rejects any
    effect that could not have been issued by the one typed completion action,
    then hands the reconstructed raw command back to the standard evidence
    validator for exact paths, hashes, metadata, and before/after validation.
    """
    result_type, target_type, status_field = _COMPLETION_TARGETS[action]
    cards = _decode_historical_mutation_cards(plan)
    if len(cards) != 2:
        raise ValueError("completion history must contain exactly two mutations")
    create_before, create_after = cards[0]
    update_before, update_after = cards[1]
    if (
        create_before is not None
        or create_after is None
        or create_after.record_id != result_id
        or create_after.record_type != result_type
    ):
        raise ValueError("completion history create does not match the result")
    if (
        update_before is None
        or update_after is None
        or update_before.record_id != record_id
        or update_after.record_id != record_id
        or update_before.record_type != target_type
        or update_after.record_type != target_type
        or update_before.revision != expected_revision
        or update_after.revision != expected_revision + 1
    ):
        raise ValueError("completion history update does not match the target")
    if (
        update_before.data.get(status_field) not in _COMPLETABLE_STATES
        or update_after.data.get(status_field) != "completed"
    ):
        raise ValueError("completion history does not match the status transition")
    if _changed_lifecycle_fields(update_before.data, update_after.data) != frozenset(
        {status_field}
    ):
        raise ValueError("completion history contains an unexpected record mutation")
    thawed_create = thaw_json(create_after.data)
    if type(thawed_create) is not dict:
        raise ValueError("completion history create data must be a mapping")
    create_fields = cast(
        dict[str, JsonValue],
        {key: value for key, value in thawed_create.items() if key not in _IDENTITY_FIELDS},
    )
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=action,
        commands=(
            CreateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type=result_type,
                record_id=result_id,
                expected_revision=0,
                fields=create_fields,
            ),
            UpdateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type=target_type,
                record_id=record_id,
                expected_revision=expected_revision,
                operations=(SetOperation(field=status_field, value="completed"),),
            ),
        ),
    )


def _invalid_plan_completion_state(plan_id: str, current: object) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_STATE_TRANSITION,
        "Generic record mutation is not permitted in the current lifecycle state.",
        details={
            "record_id": plan_id,
            "field": "execution_status",
            "current": current,
            "requested": "completed",
            "required_command": "complete_plan",
        },
    )


def _plan_completion_preflight_error(plan_id: str, stage_id: str, reason: str) -> AsgsError:
    """Reject a plan completion whose Stages are not all completed with a result."""
    if reason == "stage_not_completed":
        code = ErrorCode.INVALID_STATE_TRANSITION
        message = "Plan completion requires every Stage to be completed."
    else:
        code = ErrorCode.REFERENCE_VIOLATION
        message = "Plan completion requires every Stage to have a current StageResult."
    return AsgsError(
        code,
        message,
        details={"plan_id": plan_id, "stage_id": stage_id, "reason": reason},
    )


def _stage_current_valid_result(records: RecordSet, stage_id: str) -> LoadedRecord | None:
    """The current-valid StageResult of one Stage, or None.

    The minimal §2.3 ③ rule: the Stage's latest-observed_at StageResult (the
    spec's ``supersedes_result_id`` chain is follow-up work).  Ties break on
    record id so the pick is deterministic.
    """
    results = [
        record
        for record in records.by_id.values()
        if record.type == "StageResult" and record.data.get("stage_id") == stage_id
    ]
    if not results:
        return None
    return max(
        results,
        key=lambda record: (str(record.data.get("observed_at")), record.record_id),
    )


def _resolved_plan_completion_bundle(
    opened: AsgsApplication,
    *,
    workspace_id: UUID,
    request_id: str,
    plan_id: str,
    expected_revision: int,
) -> RecordBundleCommand:
    """Resolve the one fresh plan-completion update while the writer holds its lock.

    Preflight (§2.3 ③): the Plan must be ``active`` and every one of its
    Stages must be ``completed`` with a current-valid StageResult — the
    minimal rule is the Stage's latest-observed_at StageResult existing (the
    spec's ``supersedes_result_id`` chain is follow-up work, documented in
    :func:`_stage_current_valid_result`).  The final shape is enforced by
    ``validate_completion_bundle_contexts``.
    """
    plan = opened.records.by_id.get(plan_id)
    if plan is None or plan.type != "Plan":
        raise _invalid_completion_target(plan_id, "complete_plan")
    if plan.data.get("execution_status") != "active":
        raise _invalid_plan_completion_state(plan_id, plan.data.get("execution_status"))
    for record in opened.records.by_id.values():
        if record.type != "PlanStage" or record.data.get("plan_id") != plan_id:
            continue
        if record.data.get("status") != "completed":
            raise _plan_completion_preflight_error(plan_id, record.record_id, "stage_not_completed")
        if _stage_current_valid_result(opened.records, record.record_id) is None:
            raise _plan_completion_preflight_error(
                plan_id, record.record_id, "stage_result_missing"
            )
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name="complete_plan",
        commands=(
            UpdateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type="Plan",
                record_id=plan_id,
                expected_revision=expected_revision,
                operations=(SetOperation(field="execution_status", value="completed"),),
            ),
        ),
    )


def _reconstruct_plan_completion_historical_bundle(
    plan: McpTransactionPlanV3,
    *,
    workspace_id: UUID,
    request_id: str,
    plan_id: str,
    expected_revision: int,
) -> RecordBundleCommand:
    """Reconstruct the one plan-completion update proven by durable v3 history.

    This matcher never reads live records or a Registry.  It rejects any
    effect that could not have been issued by the one typed completion action,
    then hands the reconstructed raw command back to the standard evidence
    validator for exact paths, hashes, metadata, and before/after validation.
    """
    before, after = _decode_lifecycle_historical_update(plan)
    if (
        before.record_id != plan_id
        or after.record_id != plan_id
        or before.record_type != "Plan"
        or after.record_type != "Plan"
        or before.revision != expected_revision
        or after.revision != expected_revision + 1
        or before.data.get("execution_status") != "active"
        or after.data.get("execution_status") != "completed"
        or _changed_lifecycle_fields(before.data, after.data) != frozenset({"execution_status"})
    ):
        raise ValueError("completion history does not match the Plan transition")
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name="complete_plan",
        commands=(
            UpdateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type="Plan",
                record_id=plan_id,
                expected_revision=expected_revision,
                operations=(SetOperation(field="execution_status", value="completed"),),
            ),
        ),
    )


def _plan_completion_fingerprint(
    *,
    workspace_id: UUID,
    request_id: str,
    plan_id: str,
    expected_revision: int,
) -> str:
    """Bind a plan-completion request to its closed typed meaning, not raw writes."""
    return semantic_hash(
        {
            "schema": "asgs-mcp-completion-action/v1",
            "action": "complete_plan",
            "workspace_id": str(workspace_id),
            "request_id": request_id,
            "plan_id": plan_id,
            "expected_revision": expected_revision,
        }
    )


def complete_plan(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    plan_id: str,
    expected_revision: int,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Complete one active Plan whose every Stage is completed with a current StageResult.

    The Plan itself becomes ``completed`` (there is no PlanResult, per spec
    line 2271); the aggregate completion evidence is available through
    :func:`plan_completion_evidence` on the resulting records.
    """
    request_fingerprint = _plan_completion_fingerprint(
        workspace_id=workspace_id,
        request_id=request_id,
        plan_id=plan_id,
        expected_revision=expected_revision,
    )
    semantic_action = SemanticBundleAction(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name="complete_plan",
        request_fingerprint=request_fingerprint,
        resolve_bundle=lambda opened: _resolved_plan_completion_bundle(
            opened,
            workspace_id=workspace_id,
            request_id=request_id,
            plan_id=plan_id,
            expected_revision=expected_revision,
        ),
        historical_matcher=lambda plan: _reconstruct_plan_completion_historical_bundle(
            plan,
            workspace_id=workspace_id,
            request_id=request_id,
            plan_id=plan_id,
            expected_revision=expected_revision,
        ),
    )
    return commit_mcp_semantic_bundle_action(
        context,
        catalog,
        semantic_action,
        lock_timeout=lock_timeout,
    )


def plan_completion_evidence(records: RecordSet, plan_id: str) -> tuple[str, ...]:
    """Union of the current-valid StageResult evidence of every Stage of one Plan.

    Each Stage contributes the ``test_evidence_ids`` of its current-valid
    StageResult (the latest observed_at, per the minimal §2.3 ③ rule).  The
    union is deduplicated and returned in stable sorted order; a Plan without
    any StageResult yields the empty tuple.
    """
    stage_ids = frozenset(
        record.record_id
        for record in records.by_id.values()
        if record.type == "PlanStage" and record.data.get("plan_id") == plan_id
    )
    evidence: set[str] = set()
    for stage_id in stage_ids:
        current = _stage_current_valid_result(records, stage_id)
        if current is None:
            continue
        evidence_ids = current.data.get("test_evidence_ids")
        if not isinstance(evidence_ids, (list, tuple)):
            continue
        for evidence_id in evidence_ids:
            if type(evidence_id) is str:
                evidence.add(evidence_id)
    return tuple(sorted(evidence))


def _completion_fingerprint(
    *,
    workspace_id: UUID,
    request_id: str,
    action: CompletionAction,
    record_id: str,
    expected_revision: int,
    result_id: str,
    outcome: str,
    test_evidence_ids: Sequence[str],
    observed_at: str,
    summary: str | None,
    failure_class: str | None,
) -> str:
    """Bind a completion request to its closed typed meaning, not raw writes."""
    return semantic_hash(
        {
            "schema": "asgs-mcp-completion-action/v1",
            "action": action,
            "workspace_id": str(workspace_id),
            "request_id": request_id,
            "record_id": record_id,
            "expected_revision": expected_revision,
            "result_id": result_id,
            "outcome": outcome,
            "test_evidence_ids": list(test_evidence_ids),
            "observed_at": observed_at,
            "summary": summary,
            "failure_class": failure_class,
        }
    )


def _complete(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    action: CompletionAction,
    record_id: str,
    expected_revision: int,
    result_id: str,
    outcome: str,
    test_evidence_ids: Sequence[str],
    observed_at: str,
    summary: str | None = None,
    failure_class: str | None = None,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Issue one typed completion action through durable-first replay."""
    request_fingerprint = _completion_fingerprint(
        workspace_id=workspace_id,
        request_id=request_id,
        action=action,
        record_id=record_id,
        expected_revision=expected_revision,
        result_id=result_id,
        outcome=outcome,
        test_evidence_ids=test_evidence_ids,
        observed_at=observed_at,
        summary=summary,
        failure_class=failure_class,
    )
    semantic_action = SemanticBundleAction(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=action,
        request_fingerprint=request_fingerprint,
        resolve_bundle=lambda opened: _resolved_completion_bundle(
            opened,
            workspace_id=workspace_id,
            request_id=request_id,
            action=action,
            record_id=record_id,
            expected_revision=expected_revision,
            result_id=result_id,
            outcome=outcome,
            test_evidence_ids=test_evidence_ids,
            observed_at=observed_at,
            summary=summary,
            failure_class=failure_class,
        ),
        historical_matcher=lambda plan: _reconstruct_completion_historical_bundle(
            plan,
            workspace_id=workspace_id,
            request_id=request_id,
            action=action,
            record_id=record_id,
            expected_revision=expected_revision,
            result_id=result_id,
        ),
    )
    return commit_mcp_semantic_bundle_action(
        context,
        catalog,
        semantic_action,
        lock_timeout=lock_timeout,
    )


def complete_task(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    task_id: str,
    expected_revision: int,
    result_id: str,
    outcome: str,
    test_evidence_ids: Sequence[str],
    observed_at: str,
    summary: str | None = None,
    failure_class: str | None = None,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Complete one active/paused/blocked Task under an evidence gate."""
    return _complete(
        context,
        catalog,
        workspace_id,
        request_id=request_id,
        action="complete_task",
        record_id=task_id,
        expected_revision=expected_revision,
        result_id=result_id,
        outcome=outcome,
        test_evidence_ids=test_evidence_ids,
        observed_at=observed_at,
        summary=summary,
        failure_class=failure_class,
        lock_timeout=lock_timeout,
    )


def complete_stage(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    stage_id: str,
    expected_revision: int,
    result_id: str,
    outcome: str,
    test_evidence_ids: Sequence[str],
    observed_at: str,
    summary: str | None = None,
    failure_class: str | None = None,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Complete one active/paused/blocked Stage under an evidence gate."""
    return _complete(
        context,
        catalog,
        workspace_id,
        request_id=request_id,
        action="complete_stage",
        record_id=stage_id,
        expected_revision=expected_revision,
        result_id=result_id,
        outcome=outcome,
        test_evidence_ids=test_evidence_ids,
        observed_at=observed_at,
        summary=summary,
        failure_class=failure_class,
        lock_timeout=lock_timeout,
    )


def _resolved_evidence_bundle(
    opened: AsgsApplication,
    *,
    workspace_id: UUID,
    request_id: str,
    evidence_id: str,
    test_case_id: str,
    test_binding_id: str,
    outcome: str,
    evidence_kind: str,
    observed_at: str,
    artifact_location: str | None,
    artifact_digest: str | None,
    failure_class: str | None,
) -> RecordBundleCommand:
    """Resolve the one fresh system-only TestEvidence create under lock."""
    test_case = opened.records.by_id.get(test_case_id)
    if test_case is None or test_case.type not in TEST_CASE_RECORD_TYPES:
        raise _invalid_evidence_target(evidence_id, "test_case_missing")
    binding = opened.records.by_id.get(test_binding_id)
    if binding is None or binding.type != "TestBinding":
        raise _invalid_evidence_target(evidence_id, "test_binding_missing")
    if binding.data.get("test_case_id") != test_case_id:
        raise _invalid_evidence_target(evidence_id, "binding_test_case_mismatch")
    try:
        case_digest = test_case_definition_digest(test_case, opened.registry)
        binding_digest = test_binding_definition_digest(binding, opened.registry)
    except (TypeError, ValueError) as error:
        raise _invalid_evidence_target(evidence_id, "definition_digest_unavailable") from error
    fields: dict[str, JsonValue] = {
        "test_case_id": test_case_id,
        "test_binding_id": test_binding_id,
        "test_case_definition_digest": case_digest,
        "test_binding_definition_digest": binding_digest,
        "tested_commit": git_head(opened.context),
        "tested_tree_digest": git_tree_digest(opened.context),
        "outcome": outcome,
        "evidence_kind": evidence_kind,
        "observed_at": observed_at,
    }
    if artifact_location is not None:
        fields["artifact_location"] = artifact_location
    if artifact_digest is not None:
        fields["artifact_digest"] = artifact_digest
    if failure_class is not None:
        fields["failure_class"] = failure_class
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name="record_test_evidence",
        commands=(
            CreateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type="TestEvidence",
                record_id=evidence_id,
                expected_revision=0,
                fields=fields,
            ),
        ),
    )


def _reconstruct_evidence_historical_bundle(
    plan: McpTransactionPlanV3,
    *,
    workspace_id: UUID,
    request_id: str,
    evidence_id: str,
) -> RecordBundleCommand:
    """Reconstruct the one system-only TestEvidence create from durable history."""
    cards = _decode_historical_mutation_cards(plan)
    if len(cards) != 1:
        raise ValueError("evidence history must contain exactly one mutation")
    before, after = cards[0]
    if before is not None or after is None:
        raise ValueError("evidence history must contain one create mutation")
    if after.record_id != evidence_id or after.record_type != "TestEvidence":
        raise ValueError("evidence history create does not match the evidence")
    thawed = thaw_json(after.data)
    if type(thawed) is not dict:
        raise ValueError("evidence history create data must be a mapping")
    fields = cast(
        dict[str, JsonValue],
        {key: value for key, value in thawed.items() if key not in _IDENTITY_FIELDS},
    )
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name="record_test_evidence",
        commands=(
            CreateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type="TestEvidence",
                record_id=evidence_id,
                expected_revision=0,
                fields=fields,
            ),
        ),
    )


def _evidence_fingerprint(
    *,
    workspace_id: UUID,
    request_id: str,
    evidence_id: str,
    test_case_id: str,
    test_binding_id: str,
    outcome: str,
    evidence_kind: str,
    observed_at: str,
    artifact_location: str | None,
    artifact_digest: str | None,
    failure_class: str | None,
) -> str:
    """Bind an evidence request to its closed typed meaning, not raw writes."""
    return semantic_hash(
        {
            "schema": "asgs-mcp-record-test-evidence-action/v1",
            "action": "record_test_evidence",
            "workspace_id": str(workspace_id),
            "request_id": request_id,
            "evidence_id": evidence_id,
            "test_case_id": test_case_id,
            "test_binding_id": test_binding_id,
            "outcome": outcome,
            "evidence_kind": evidence_kind,
            "observed_at": observed_at,
            "artifact_location": artifact_location,
            "artifact_digest": artifact_digest,
            "failure_class": failure_class,
        }
    )


def record_test_evidence(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    evidence_id: str,
    test_case_id: str,
    test_binding_id: str,
    outcome: str,
    evidence_kind: str,
    observed_at: str,
    artifact_location: str | None = None,
    artifact_digest: str | None = None,
    failure_class: str | None = None,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Record one minimal system-only TestEvidence through durable-first replay."""
    request_fingerprint = _evidence_fingerprint(
        workspace_id=workspace_id,
        request_id=request_id,
        evidence_id=evidence_id,
        test_case_id=test_case_id,
        test_binding_id=test_binding_id,
        outcome=outcome,
        evidence_kind=evidence_kind,
        observed_at=observed_at,
        artifact_location=artifact_location,
        artifact_digest=artifact_digest,
        failure_class=failure_class,
    )
    semantic_action = SemanticBundleAction(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name="record_test_evidence",
        request_fingerprint=request_fingerprint,
        resolve_bundle=lambda opened: _resolved_evidence_bundle(
            opened,
            workspace_id=workspace_id,
            request_id=request_id,
            evidence_id=evidence_id,
            test_case_id=test_case_id,
            test_binding_id=test_binding_id,
            outcome=outcome,
            evidence_kind=evidence_kind,
            observed_at=observed_at,
            artifact_location=artifact_location,
            artifact_digest=artifact_digest,
            failure_class=failure_class,
        ),
        historical_matcher=lambda plan: _reconstruct_evidence_historical_bundle(
            plan,
            workspace_id=workspace_id,
            request_id=request_id,
            evidence_id=evidence_id,
        ),
    )
    return commit_mcp_semantic_bundle_action(
        context,
        catalog,
        semantic_action,
        lock_timeout=lock_timeout,
    )


__all__ = [
    "CompletionAction",
    "complete_plan",
    "complete_stage",
    "complete_task",
    "plan_completion_evidence",
    "record_test_evidence",
]
