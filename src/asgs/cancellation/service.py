"""Cancellation service: two-phase plan cancellation with a fence and reconciler.

``cancel_plan`` orchestrates one §9.3 two-phase cancellation: a ``prepared``
local action (the fence opens at this point) is written first, then the record
bundle (1 Plan update + every incomplete Stage/Task update, all to
``cancelled``) commits through the durable-first semantic path, then the
action becomes ``ready``.  The reconciler converges interrupted states:
``prepared`` resolves to ``ready`` only when a committed ``cancel_plan``
transaction with the same ``request_id`` exists, otherwise ``failed``;
``ready`` with no runtime targets (this slice always) resolves to
``completed``.  ``running`` / ``cleanup_pending`` are reserved for the Runtime
slice and are never entered here.

Lock order is fixed workspace → local, matching the approval service and the
v3 bundle writer: ``prepare_cancellation`` computes the member revisions from
a snapshot opened under the workspace write lock, then writes the action to
the local area.  The action update after the commit is local-only (no
snapshot needed), so it never takes the workspace lock and cannot deadlock.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Literal
from uuid import UUID

from asgs.application import AsgsApplication
from asgs.audit.inventory import git_head
from asgs.cancellation.models import (
    CancelPlanReply,
    CancellationAction,
    CancellationActionStatus,
    CancellationError,
)
from asgs.cancellation.store import CancellationActionStore
from asgs.commands import RecordBundleCommand, SetOperation, UpdateRecordCommand
from asgs.core_records.service import _changed_lifecycle_fields
from asgs.errors import AsgsError, ErrorCode
from asgs.local_store.store import LocalStore
from asgs.paths import normalize_repo_path
from asgs.project import ProjectContext
from asgs.transactions.bundle_writer import (
    McpBundleCommitResult,
    SemanticBundleAction,
    commit_mcp_semantic_bundle_action,
)
from asgs.transactions.evidence import DurableRecord, decode_historical_record
from asgs.transactions.hashing import semantic_hash
from asgs.transactions.journal import JournalState, TransactionJournal
from asgs.transactions.locking import WorkspaceWriteLock, record_revision
from asgs.transactions.mcp_models import McpTransactionPlanV3
from asgs.transactions.models import FileMutation
from asgs.workspaces import WorkspaceCatalog

_WRITE_LOCK_REL = Path("tmp") / "locks" / "write.lock"

# Completed/cancelled members never appear in a cancellation bundle.
_CANCELLED_STATES = frozenset({"completed", "cancelled"})
# §2.3 ② source sets mirrored by ``validate_cancellation_bundle_contexts``.
_PLAN_SOURCE_STATES = frozenset({"not_started", "active", "paused", "blocked"})
_MEMBER_SOURCE_STATES = frozenset({"planned", "active", "paused", "blocked"})


def _require_safe_request_id(request_id: str) -> None:
    """Reject request ids that cannot name a local action file.

    ``normalize_repo_path`` rejects ``..`` segments, absolute paths, Windows
    drives, reserved device names, and control characters — the same
    ``resolve_repo_path`` semantics ``LocalStore`` enforces on the rel, but
    surfaced before any action is created.  The action id is derived from the
    request id so that one request_id always maps to one action (idempotency).
    """
    if type(request_id) is not str or not request_id:
        raise CancellationError(
            ErrorCode.INVALID_RECORD,
            "Cancellation request_id must be a non-empty string.",
            details={"request_id": request_id},
        )
    normalize_repo_path(request_id)


def _require_safe_plan_id(plan_id: str) -> None:
    if type(plan_id) is not str or not plan_id:
        raise CancellationError(
            ErrorCode.INVALID_RECORD,
            "Cancellation plan_id must be a non-empty string.",
            details={"plan_id": plan_id},
        )
    normalize_repo_path(plan_id)


@contextmanager
def _workspace_locked(context: ProjectContext, lock_timeout: float) -> Iterator[AsgsApplication]:
    """Open a fresh snapshot under the workspace write lock."""
    lock_path = context.state_root / _WRITE_LOCK_REL
    with WorkspaceWriteLock(lock_path, timeout=lock_timeout):
        yield AsgsApplication.open(context.root)


def _incomplete_member_revisions(opened: AsgsApplication, plan_id: str) -> dict[str, int]:
    """Revisions of every incomplete Stage/Task of one Plan in the snapshot.

    The member set is captured once, at prepare time, and becomes the
    authoritative bundle member set: the resolver never rescans, so the fresh
    commit and the historical matcher always agree on the exact member set.
    """
    stage_ids: set[str] = set()
    members: dict[str, int] = {}
    for record in opened.records.by_id.values():
        if record.type == "PlanStage" and record.data.get("plan_id") == plan_id:
            stage_ids.add(record.record_id)
            if record.data.get("status") not in _CANCELLED_STATES:
                members[record.record_id] = record_revision(record.data)
    for record in opened.records.by_id.values():
        if (
            record.type == "Task"
            and record.data.get("stage_id") in stage_ids
            and record.data.get("status") not in _CANCELLED_STATES
        ):
            members[record.record_id] = record_revision(record.data)
    return members


def prepare_cancellation(
    context: ProjectContext,
    local_store: LocalStore,
    *,
    plan_id: str,
    request_id: str,
    expected_revision: int,
    expected_head: str,
    lock_timeout: float = 5.0,
) -> CancellationAction:
    """Write the ``prepared`` CancellationAction (the fence opens here).

    Preflight: the Plan exists, ``expected_revision`` matches its live
    revision, and ``expected_head`` matches the current workspace HEAD — any
    mismatch raises before anything is persisted.  Re-running with the same
    ``request_id`` returns the existing action unchanged (idempotent replay),
    so a crashed orchestration can be replayed safely.
    """
    _require_safe_plan_id(plan_id)
    _require_safe_request_id(request_id)
    action_id = f"cancel-{request_id}"
    store = CancellationActionStore(local_store, context.state_root)
    with _workspace_locked(context, lock_timeout) as opened:
        existing = store.get(action_id)
        if existing is not None:
            if existing.plan_id != plan_id:
                raise CancellationError(
                    ErrorCode.REQUEST_ID_REUSED,
                    "Cancellation request_id is already bound to another plan.",
                    details={
                        "request_id": request_id,
                        "action_id": existing.action_id,
                        "existing_plan_id": existing.plan_id,
                        "plan_id": plan_id,
                    },
                )
            return existing
        plan = opened.records.by_id.get(plan_id)
        if plan is None or plan.type != "Plan":
            raise CancellationError(
                ErrorCode.INVALID_RECORD,
                "Cancellation target Plan does not exist.",
                details={"plan_id": plan_id},
            )
        if record_revision(plan.data) != expected_revision:
            raise CancellationError(
                ErrorCode.REVISION_CONFLICT,
                "Cancellation Plan revision does not match the expected revision.",
                details={
                    "plan_id": plan_id,
                    "expected": expected_revision,
                    "actual": record_revision(plan.data),
                },
            )
        head = git_head(context)
        if expected_head != head:
            raise CancellationError(
                ErrorCode.REVISION_CONFLICT,
                "Cancellation expected_head does not match the current workspace HEAD.",
                details={"expected_head": expected_head, "head": head},
            )
        member_revisions = _incomplete_member_revisions(opened, plan_id)
        action = CancellationAction(
            action_id=action_id,
            plan_id=plan_id,
            request_id=request_id,
            expected_head=head,
            expected_record_revisions={plan_id: expected_revision, **member_revisions},
            revision=0,
            status="prepared",
        )
        store.put(action, expected_revision=0)
        return action


def _resolved_cancellation_bundle(
    opened: AsgsApplication,
    *,
    workspace_id: UUID,
    request_id: str,
    action: CancellationAction,
) -> RecordBundleCommand:
    """Resolve the one fresh cancellation bundle while the writer holds its lock.

    The member set and revisions come from the action captured at prepare
    time; the live snapshot is used only to re-verify each member still
    exists and still belongs to the Plan (the command's ``expected_revision``
    rejects any concurrent change).  The final shape and before-state source
    sets are enforced by ``validate_cancellation_bundle_contexts``.
    """
    plan_id = action.plan_id
    plan = opened.records.by_id.get(plan_id)
    if plan is None or plan.type != "Plan":
        raise CancellationError(
            ErrorCode.INVALID_RECORD,
            "Cancellation target Plan does not exist.",
            details={"plan_id": plan_id},
        )
    commands: list[UpdateRecordCommand] = [
        UpdateRecordCommand(
            workspace_id=workspace_id,
            request_id=request_id,
            record_type="Plan",
            record_id=plan_id,
            expected_revision=action.expected_record_revisions[plan_id],
            operations=(SetOperation(field="execution_status", value="cancelled"),),
        )
    ]
    for record_id in sorted(
        record_id for record_id in action.expected_record_revisions if record_id != plan_id
    ):
        record = opened.records.by_id.get(record_id)
        if record is None or record.type not in {"PlanStage", "Task"}:
            raise CancellationError(
                ErrorCode.INVALID_RECORD,
                "Cancellation member is not a PlanStage or Task.",
                details={"plan_id": plan_id, "record_id": record_id},
            )
        if record.type == "PlanStage":
            if record.data.get("plan_id") != plan_id:
                raise CancellationError(
                    ErrorCode.INVALID_RECORD,
                    "Cancellation Stage does not belong to the Plan.",
                    details={"plan_id": plan_id, "stage_id": record_id},
                )
        else:
            stage_id = record.data.get("stage_id")
            stage = opened.records.by_id.get(stage_id) if type(stage_id) is str else None
            if stage is None or stage.type != "PlanStage" or stage.data.get("plan_id") != plan_id:
                raise CancellationError(
                    ErrorCode.INVALID_RECORD,
                    "Cancellation Task does not belong to the Plan.",
                    details={"plan_id": plan_id, "task_id": record_id},
                )
        commands.append(
            UpdateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type=record.type,
                record_id=record_id,
                expected_revision=action.expected_record_revisions[record_id],
                operations=(SetOperation(field="status", value="cancelled"),),
            )
        )
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name="cancel_plan",
        commands=tuple(commands),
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
        raise ValueError("cancellation history contains invalid record bytes") from error
    return decode_historical_record(raw_bytes, mutation.repo_path, state="present")


def _decode_historical_mutation_cards(
    plan: McpTransactionPlanV3,
) -> tuple[tuple[DurableRecord | None, DurableRecord | None], ...]:
    if type(plan) is not McpTransactionPlanV3:
        raise ValueError("cancellation history must be a v3 plan")
    cards: list[tuple[DurableRecord | None, DurableRecord | None]] = []
    for mutation in plan.mutations:
        cards.append(
            (
                _decode_historical_side(mutation, "before"),
                _decode_historical_side(mutation, "after"),
            )
        )
    return tuple(cards)


def _reconstruct_cancellation_historical_bundle(
    plan: McpTransactionPlanV3,
    *,
    workspace_id: UUID,
    request_id: str,
    action: CancellationAction,
) -> RecordBundleCommand:
    """Reconstruct the cancellation bundle proven by durable v3 history.

    This matcher never reads live records or a Registry.  It proves the
    durable mutations could have been issued by the one typed cancellation
    action with the captured member set and revisions, then hands the
    reconstructed raw command back to the standard evidence validator for
    exact paths, hashes, metadata, and before/after operation validation.
    """
    expected_revisions = action.expected_record_revisions
    plan_id = action.plan_id
    member_ids = tuple(
        sorted(record_id for record_id in expected_revisions if record_id != plan_id)
    )
    cards = _decode_historical_mutation_cards(plan)
    if len(cards) != len(expected_revisions):
        raise ValueError("cancellation history does not match the member set")
    plan_before, plan_after = cards[0]
    if (
        plan_before is None
        or plan_after is None
        or plan_before.record_id != plan_id
        or plan_after.record_id != plan_id
        or plan_before.record_type != "Plan"
        or plan_after.record_type != "Plan"
        or plan_before.revision != expected_revisions[plan_id]
        or plan_after.revision != expected_revisions[plan_id] + 1
        or plan_before.data.get("execution_status") not in _PLAN_SOURCE_STATES
        or plan_after.data.get("execution_status") != "cancelled"
        or _changed_lifecycle_fields(plan_before.data, plan_after.data)
        != frozenset({"execution_status"})
    ):
        raise ValueError("cancellation history does not match the Plan transition")
    commands: list[UpdateRecordCommand] = [
        UpdateRecordCommand(
            workspace_id=workspace_id,
            request_id=request_id,
            record_type="Plan",
            record_id=plan_id,
            expected_revision=expected_revisions[plan_id],
            operations=(SetOperation(field="execution_status", value="cancelled"),),
        )
    ]
    for record_id, (before, after) in zip(member_ids, cards[1:], strict=True):
        if (
            before is None
            or after is None
            or before.record_id != record_id
            or after.record_id != record_id
            or before.record_type != after.record_type
            or before.record_type not in {"PlanStage", "Task"}
            or before.revision != expected_revisions[record_id]
            or after.revision != expected_revisions[record_id] + 1
            or before.data.get("status") not in _MEMBER_SOURCE_STATES
            or after.data.get("status") != "cancelled"
            or _changed_lifecycle_fields(before.data, after.data) != frozenset({"status"})
        ):
            raise ValueError("cancellation history does not match a member transition")
        if before.record_type == "PlanStage" and before.data.get("plan_id") != plan_id:
            raise ValueError("cancellation history Stage does not belong to the Plan")
        commands.append(
            UpdateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type=before.record_type,
                record_id=record_id,
                expected_revision=expected_revisions[record_id],
                operations=(SetOperation(field="status", value="cancelled"),),
            )
        )
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name="cancel_plan",
        commands=tuple(commands),
    )


def _cancellation_fingerprint(
    *,
    workspace_id: UUID,
    request_id: str,
    plan_id: str,
    expected_revision: int,
    expected_head: str,
    expected_record_revisions: Mapping[str, int],
) -> str:
    """Bind a cancellation request to its closed typed meaning, not raw writes."""
    return semantic_hash(
        {
            "schema": "asgs-mcp-cancellation-action/v1",
            "action": "cancel_plan",
            "workspace_id": str(workspace_id),
            "request_id": request_id,
            "plan_id": plan_id,
            "expected_revision": expected_revision,
            "expected_head": expected_head,
            "expected_record_revisions": dict(sorted(expected_record_revisions.items())),
        }
    )


def _transition_action_status(
    local_store: LocalStore,
    state_root: Path,
    action_id: str,
    status: CancellationActionStatus,
    *,
    failure_reason: str | None = None,
) -> CancellationAction:
    """Move one action to a new status, tolerating a concurrent transition.

    The read-CAS-write is retried on ``REVISION_CONFLICT`` so concurrent
    same-request orchestrations converge instead of failing.  A ``failed``
    transition never downgrades an action a concurrent retry already moved to
    ``ready``; ``completed`` is terminal.
    """
    store = CancellationActionStore(local_store, state_root)
    for _attempt in range(3):
        current = store.get(action_id)
        if current is None:
            raise CancellationError(
                ErrorCode.INVALID_RECORD,
                "Cancellation action does not exist.",
                details={"action_id": action_id},
            )
        if current.status == status:
            return current
        if current.status == "completed" or (status == "failed" and current.status != "prepared"):
            return current
        if status == "ready" and current.status not in {"prepared", "failed"}:
            raise CancellationError(
                ErrorCode.INVALID_STATE_TRANSITION,
                "Cancellation action cannot move to ready from its current state.",
                details={"action_id": action_id, "status": current.status},
            )
        updated = replace(
            current,
            status=status,
            failure_reason=failure_reason,
            revision=current.revision + 1,
        )
        try:
            store.put(updated, expected_revision=current.revision)
        except CancellationError as error:
            if error.code is not ErrorCode.REVISION_CONFLICT:
                raise
            continue
        return updated
    raise CancellationError(
        ErrorCode.REVISION_CONFLICT,
        "Cancellation action keeps changing under a concurrent writer.",
        details={"action_id": action_id},
    )


def _committed_cancellation_transaction(context: ProjectContext, request_id: str) -> bool:
    """Return whether a committed ``cancel_plan`` transaction used ``request_id``.

    Scans every discoverable journal (pending journals plus committed markers)
    and loads each through ``TransactionJournal`` so the committed state is
    re-verified from the immutable attestation chain.
    """
    journal = TransactionJournal(context.state_root)
    candidate_ids = set(journal.pending_transaction_ids())
    commits_dir = context.state_root / "transactions" / "commits"
    if commits_dir.is_dir():
        candidate_ids.update(path.stem for path in commits_dir.iterdir() if path.suffix == ".yaml")
    for transaction_id in sorted(candidate_ids):
        entry = journal.try_load(transaction_id)
        if entry is None or entry.state is not JournalState.COMMITTED:
            continue
        plan_context = getattr(entry.plan, "context", None)
        plan_request_id = getattr(plan_context, "request_id", None)
        plan_command_name = getattr(plan_context, "command_name", None)
        if plan_request_id == request_id and (
            plan_command_name is None or plan_command_name == "cancel_plan"
        ):
            return True
    return False


def cancel_plan(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    local_store: LocalStore,
    workspace_id: UUID,
    *,
    request_id: str,
    plan_id: str,
    expected_revision: int,
    expected_head: str,
    lock_timeout: float = 5.0,
) -> CancelPlanReply:
    """Cancel one Plan atomically through a prepared CancellationAction.

    The same ``request_id`` flows through the action and the record
    transaction: a replay returns the original ``transaction_id`` without
    rewriting either.  On a record-transaction failure the action is marked
    ``failed`` (``failure_reason`` records the error) and the error is
    re-raised so callers receive the stable policy error.
    """
    action = prepare_cancellation(
        context,
        local_store,
        plan_id=plan_id,
        request_id=request_id,
        expected_revision=expected_revision,
        expected_head=expected_head,
        lock_timeout=lock_timeout,
    )
    request_fingerprint = _cancellation_fingerprint(
        workspace_id=workspace_id,
        request_id=request_id,
        plan_id=plan_id,
        expected_revision=expected_revision,
        expected_head=expected_head,
        expected_record_revisions=action.expected_record_revisions,
    )
    semantic_action = SemanticBundleAction(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name="cancel_plan",
        request_fingerprint=request_fingerprint,
        resolve_bundle=lambda opened: _resolved_cancellation_bundle(
            opened,
            workspace_id=workspace_id,
            request_id=request_id,
            action=action,
        ),
        historical_matcher=lambda plan: _reconstruct_cancellation_historical_bundle(
            plan,
            workspace_id=workspace_id,
            request_id=request_id,
            action=action,
        ),
    )
    try:
        result: McpBundleCommitResult = commit_mcp_semantic_bundle_action(
            context,
            catalog,
            semantic_action,
            lock_timeout=lock_timeout,
        )
    except AsgsError as error:
        _transition_action_status(
            local_store,
            context.state_root,
            action.action_id,
            "failed",
            failure_reason=str(error),
        )
        raise
    _transition_action_status(local_store, context.state_root, action.action_id, "ready")
    return CancelPlanReply(
        transaction_id=result.transaction_id,
        action_id=action.action_id,
        status="ready",
        cancelled_count=len(action.expected_record_revisions),
        idempotent=result.idempotent,
    )


def reconcile_cancellation_actions(
    local_store: LocalStore, opened: AsgsApplication
) -> tuple[CancellationAction, ...]:
    """Converge interrupted actions toward their terminal states.

    ``prepared`` becomes ``ready`` only when a committed ``cancel_plan``
    transaction with the same ``request_id`` exists, otherwise ``failed``
    (``failure_reason = "no_committed_transaction"``).  ``ready`` with no
    runtime targets (always in this slice) becomes ``completed``.
    ``running`` / ``cleanup_pending`` are left for the Runtime slice.
    """
    state_root = opened.context.state_root
    updated: list[CancellationAction] = []
    for action in CancellationActionStore(local_store, state_root).list():
        if action.status == "prepared":
            if _committed_cancellation_transaction(opened.context, action.request_id):
                updated.append(
                    _transition_action_status(local_store, state_root, action.action_id, "ready")
                )
            else:
                updated.append(
                    _transition_action_status(
                        local_store,
                        state_root,
                        action.action_id,
                        "failed",
                        failure_reason="no_committed_transaction",
                    )
                )
        elif action.status == "ready" and not (
            action.target_runtime_receipt_ids
            or action.target_extreme_start_action_ids
            or action.target_reservation_ids
        ):
            updated.append(
                _transition_action_status(local_store, state_root, action.action_id, "completed")
            )
    return tuple(updated)


def cancellation_fence_open(local_store: LocalStore, state_root: Path, plan_id: str) -> str | None:
    """Return the action_id blocking execution for one Plan, or None.

    The fence is open while any CancellationAction for the Plan is in
    ``prepared``, ``ready``, ``running`` or ``cleanup_pending``; terminal
    ``completed`` / ``failed`` actions release it.  Read-only: no workspace
    lock is taken (callers invoke it under their own).
    """
    for action in CancellationActionStore(local_store, state_root).list():
        if action.plan_id == plan_id and action.status in (
            "prepared",
            "ready",
            "running",
            "cleanup_pending",
        ):
            return action.action_id
    return None


__all__ = [
    "cancel_plan",
    "cancellation_fence_open",
    "prepare_cancellation",
    "reconcile_cancellation_actions",
]
