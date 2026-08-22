"""Approval service: digest-bound local approvals with the §8.8 state machine.

Every write runs inside the workspace write lock that the v3 bundle writer
holds (``{state_root}/tmp/locks/write.lock``): the digest is computed from a
fresh ``AsgsApplication`` snapshot opened under that lock, then the Approval
object is written to the local area.  **Lock order is fixed workspace →
local** — the v3 writer and the architecture adapters
(``mcp/tools._architecture_write_lock``) already take the same order, so
approval writes cannot deadlock against them.

Digest binding reuses the committed core-record projections:
``requirement`` subjects bind ``definition_digest`` and ``plan`` subjects
bind ``plan_aggregate_digest`` (``src/asgs/definitions/digest.py``).
``stale`` is always computed by comparing the current snapshot digest with
``subject_digest``; it is never persisted.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from asgs.application import AsgsApplication
from asgs.approval.models import (
    ApprovalError,
    ApprovalState,
    ApprovalView,
    LocalApproval,
    SUBJECT_TYPES,
    SubjectType,
)
from asgs.approval.store import ApprovalStore
from asgs.audit.inventory import git_head
from asgs.core_records.models import TEST_CASE_RECORD_TYPES
from asgs.definitions.digest import definition_digest, plan_aggregate_digest
from asgs.errors import ErrorCode
from asgs.local_store.store import LocalStore
from asgs.paths import normalize_repo_path
from asgs.project import ProjectContext
from asgs.transactions.locking import WorkspaceWriteLock

_WRITE_LOCK_REL = Path("tmp") / "locks" / "write.lock"

# §2.3 ①: the only legal ``set_approval_state`` target per current state.
# Transitions back to ``pending`` run through ``set_approval_pending`` or
# ``resubmit_stale_approval`` (which rebind the current digest).
_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"approved", "changes_requested", "rejected", "withdrawn"}),
    "approved": frozenset({"withdrawn"}),
    "changes_requested": frozenset(),
    "rejected": frozenset(),
    "withdrawn": frozenset(),
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_subject_type(subject_type: str) -> SubjectType:
    if type(subject_type) is not str or subject_type not in SUBJECT_TYPES:
        raise ApprovalError(
            ErrorCode.INVALID_RECORD,
            "Approval subject type is not supported (public_publish is deferred).",
            details={"subject_type": subject_type},
        )
    return cast(SubjectType, subject_type)


def _require_safe_subject_id(subject_id: str) -> None:
    """Reject subject ids that cannot be a portable repository-relative path.

    ``normalize_repo_path`` rejects ``..`` segments, absolute paths, Windows
    drives, reserved device names, and control characters — the same
    ``resolve_repo_path`` semantics ``LocalStore`` enforces on the rel, but
    surfaced before any record lookup or store access.
    """
    if type(subject_id) is not str or not subject_id:
        raise ApprovalError(
            ErrorCode.INVALID_RECORD,
            "Approval subject_id must be a non-empty string.",
            details={"subject_id": subject_id},
        )
    normalize_repo_path(subject_id)


def _subject_digest(opened: AsgsApplication, subject_type: str, subject_id: str) -> str:
    """Compute the current digest of one approval subject from the snapshot."""
    _require_subject_type(subject_type)
    _require_safe_subject_id(subject_id)
    if subject_type == "requirement":
        record = opened.records.by_id.get(subject_id)
        if record is None or record.type != "Requirement":
            raise ApprovalError(
                ErrorCode.INVALID_RECORD,
                "Approval subject record does not exist.",
                details={"subject_type": subject_type, "subject_id": subject_id},
            )
        return definition_digest(record, opened.registry)
    try:
        return plan_aggregate_digest(opened.records, subject_id, opened.registry)
    except ValueError as error:
        raise ApprovalError(
            ErrorCode.INVALID_RECORD,
            "Plan approval subject is not resolvable.",
            details={
                "subject_type": subject_type,
                "subject_id": subject_id,
                "reason": str(error),
            },
        ) from error


def _current_digest_or_none(
    opened: AsgsApplication, subject_type: str, subject_id: str
) -> str | None:
    """Digest for read views; a missing subject surfaces as ``stale``."""
    try:
        return _subject_digest(opened, subject_type, subject_id)
    except ApprovalError:
        return None


def _sequence(data: Mapping[str, object], field: str) -> tuple[object, ...]:
    value = data.get(field)
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(value)


def _plan_criterion_coverage_gaps(
    opened: AsgsApplication, plan_id: str
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return active-requirement criteria missing Task or active TestCase coverage.

    Per spec §10.3 (line 1210), every criterion of every active Requirement
    referenced by the Plan must be assigned to at least one Task
    (``satisfies_criterion_ids``) and pointed at by at least one active
    TestCase (``verifies_criterion_ids``).  Reference validity is already
    guaranteed by core final-record-set validation, so only existence is
    checked here.  The full missing lists are returned together — never
    stopping at the first miss — as ``(missing_task_coverage,
    missing_case_coverage)`` in stable anchor order.
    """
    plan = opened.records.by_id.get(plan_id)
    if plan is None or plan.type != "Plan":
        return (), ()
    criteria: set[str] = set()
    for requirement_id in _sequence(plan.data, "requirement_ids"):
        requirement = (
            opened.records.by_id.get(requirement_id) if type(requirement_id) is str else None
        )
        if (
            requirement is None
            or requirement.type != "Requirement"
            or requirement.data.get("lifecycle_status") != "active"
        ):
            continue
        for criterion in _sequence(requirement.data, "acceptance_criteria"):
            if not isinstance(criterion, Mapping) or type(criterion.get("criterion_id")) is not str:
                continue
            criteria.add(f"{requirement.record_id}#{criterion['criterion_id']}")
    covered_by_task: set[str] = set()
    covered_by_active_case: set[str] = set()
    for record in opened.records.by_id.values():
        if record.type == "Task":
            for reference in _sequence(record.data, "satisfies_criterion_ids"):
                if type(reference) is str:
                    covered_by_task.add(reference)
        elif (
            record.type in TEST_CASE_RECORD_TYPES
            and record.data.get("definition_status") == "active"
        ):
            for reference in _sequence(record.data, "verifies_criterion_ids"):
                if type(reference) is str:
                    covered_by_active_case.add(reference)
    return tuple(sorted(criteria - covered_by_task)), tuple(
        sorted(criteria - covered_by_active_case)
    )


def _verify_subject_commit(context: ProjectContext, subject_commit: str) -> None:
    """Check the soft ``subject_commit`` credential against the current HEAD.

    The digest is computed from the snapshot at the current HEAD, so the
    credential must name that commit.  The full spec §8.8 semantics — reading
    the target record at an arbitrary historical commit and re-deriving its
    digest — have no shared helper yet (``records/`` has no commit reader);
    that historical read-back is deferred and noted in the slice's commit
    message.  The stored credential still records which commit the approval
    was submitted against.
    """
    if type(subject_commit) is not str or not subject_commit:
        raise ApprovalError(
            ErrorCode.INVALID_RECORD,
            "subject_commit must be a non-empty commit id.",
            details={"subject_commit": subject_commit},
        )
    head = git_head(context)
    if subject_commit != head:
        raise ApprovalError(
            ErrorCode.INVALID_RECORD,
            "subject_commit does not match the current workspace HEAD.",
            details={"subject_commit": subject_commit, "head": head},
        )


@contextmanager
def _workspace_locked(
    context: ProjectContext, local_store: LocalStore, lock_timeout: float
) -> Iterator[tuple[AsgsApplication, ApprovalStore]]:
    """Open a fresh snapshot and approval store under the workspace lock.

    Lock order is fixed as workspace write lock → local store lock: the
    digest comes from the snapshot opened inside the workspace lock and the
    approval object is then written to the local area.  The v3 bundle writer
    and the architecture adapters take the same order, so approval writes can
    never deadlock against them.
    """
    lock_path = context.state_root / _WRITE_LOCK_REL
    with WorkspaceWriteLock(lock_path, timeout=lock_timeout):
        opened = AsgsApplication.open(context.root)
        yield opened, ApprovalStore(local_store, context.state_root)


def set_approval_pending(
    context: ProjectContext,
    local_store: LocalStore,
    *,
    subject_type: str,
    subject_id: str,
    subject_commit: str | None = None,
    lock_timeout: float = 5.0,
) -> ApprovalView:
    """Create the first pending Approval for a subject or refresh the binding.

    Re-running on an existing Approval rebinds ``subject_digest`` to the
    current snapshot digest and returns it to ``pending`` (revision +1); it
    never creates a second object.  A provided ``subject_commit`` must match
    the current workspace HEAD.
    """
    typed_subject = _require_subject_type(subject_type)
    with _workspace_locked(context, local_store, lock_timeout) as (opened, store):
        digest = _subject_digest(opened, subject_type, subject_id)
        if subject_commit is not None:
            _verify_subject_commit(context, subject_commit)
        now = _utc_now()
        current = store.get(subject_type, subject_id)
        if current is None:
            approval = LocalApproval(
                id=f"{subject_type}:{subject_id}",
                subject_type=typed_subject,
                subject_id=subject_id,
                subject_digest=digest,
                subject_commit=subject_commit,
                state="pending",
                revision=0,
                created_at=now,
                updated_at=now,
                note=None,
            )
            store.put(approval, expected_revision=0)
        else:
            approval = replace(
                current,
                subject_digest=digest,
                subject_commit=subject_commit,
                state="pending",
                revision=current.revision + 1,
                updated_at=now,
                note=None,
            )
            store.put(approval, expected_revision=current.revision)
        return ApprovalView.from_approval(approval, stale=False)


def set_approval_state(
    context: ProjectContext,
    local_store: LocalStore,
    *,
    subject_type: str,
    subject_id: str,
    expected_revision: int,
    state: str,
    note: str | None = None,
    lock_timeout: float = 5.0,
) -> ApprovalView:
    """Move the current Approval along the §2.3 ① state machine.

    ``pending`` may become ``approved``, ``changes_requested``, ``rejected``
    or ``withdrawn``; only ``approved → withdrawn`` is legal afterwards.
    Targeting ``approved`` recomputes the subject digest inside the lock and
    rejects a stale approval (``approval_stale``, ``REVISION_CONFLICT`` with
    the computed value in details).  A Plan approval is additionally gated on
    criterion coverage (spec §10.3 line 1210): every criterion of every
    active Requirement the Plan references must be assigned to a Task and
    pointed at by an active TestCase; the full missing lists are returned at
    once as ``INVALID_STATE_TRANSITION``.  ``changes_requested`` requires a
    non-empty ``note``.
    """
    _require_subject_type(subject_type)
    with _workspace_locked(context, local_store, lock_timeout) as (opened, store):
        digest = _subject_digest(opened, subject_type, subject_id)
        current = store.get(subject_type, subject_id)
        if current is None:
            raise ApprovalError(
                ErrorCode.INVALID_RECORD,
                "No current Approval exists for this subject.",
                details={"subject_type": subject_type, "subject_id": subject_id},
            )
        allowed = _TRANSITIONS[current.state]
        if state not in allowed:
            raise ApprovalError(
                ErrorCode.INVALID_STATE_TRANSITION,
                "Approval state transition is not allowed.",
                details={
                    "subject": current.id,
                    "from": current.state,
                    "to": state,
                    "expected_revision": expected_revision,
                },
            )
        if state == "changes_requested" and (note is None or not note.strip()):
            raise ApprovalError(
                ErrorCode.INVALID_RECORD,
                "changes_requested requires a non-empty note.",
                details={"subject": current.id},
            )
        if state == "approved" and digest != current.subject_digest:
            raise ApprovalError(
                ErrorCode.REVISION_CONFLICT,
                "Approval is stale: the subject digest changed since submission.",
                details={
                    "subject_type": subject_type,
                    "subject_id": subject_id,
                    "subject_digest": current.subject_digest,
                    "computed_digest": digest,
                },
            )
        if state == "approved" and subject_type == "plan":
            missing_tasks, missing_cases = _plan_criterion_coverage_gaps(opened, subject_id)
            if missing_tasks or missing_cases:
                raise ApprovalError(
                    ErrorCode.INVALID_STATE_TRANSITION,
                    "Plan approval requires every active requirement criterion to be "
                    "covered by a Task and an active TestCase.",
                    details={
                        "subject": current.id,
                        "from": current.state,
                        "to": state,
                        "criterion_not_covered_by_task": list(missing_tasks),
                        "criterion_not_covered_by_active_test_case": list(missing_cases),
                    },
                )
        updated = replace(
            current,
            state=cast(ApprovalState, state),
            note=note,
            revision=current.revision + 1,
            updated_at=_utc_now(),
        )
        store.put(updated, expected_revision=expected_revision)
        return ApprovalView.from_approval(updated, stale=digest != updated.subject_digest)


def resubmit_stale_approval(
    context: ProjectContext,
    local_store: LocalStore,
    *,
    subject_type: str,
    subject_id: str,
    expected_revision: int,
    lock_timeout: float = 5.0,
) -> ApprovalView:
    """Rebind a stale Approval to the current digest and return it to pending.

    The digest is recomputed inside the workspace lock; the binding is
    refreshed to that value and the object returns to ``pending``.  If the
    object changed during the check (constructed by a concurrent write), the
    ``expected_revision`` CAS in ``put`` raises ``REVISION_CONFLICT``.
    """
    _require_subject_type(subject_type)
    with _workspace_locked(context, local_store, lock_timeout) as (opened, store):
        digest = _subject_digest(opened, subject_type, subject_id)
        current = store.get(subject_type, subject_id)
        if current is None:
            raise ApprovalError(
                ErrorCode.INVALID_RECORD,
                "No current Approval exists for this subject.",
                details={"subject_type": subject_type, "subject_id": subject_id},
            )
        updated = replace(
            current,
            subject_digest=digest,
            state="pending",
            revision=current.revision + 1,
            updated_at=_utc_now(),
            note=None,
        )
        store.put(updated, expected_revision=expected_revision)
        return ApprovalView.from_approval(updated, stale=False)


def current_approval(
    context: ProjectContext,
    local_store: LocalStore,
    *,
    subject_type: str,
    subject_id: str,
) -> ApprovalView | None:
    """Return the current Approval view for one subject, or None if absent.

    Read-only: no workspace lock is taken.  ``stale`` compares the stored
    ``subject_digest`` against the digest of the current snapshot; a subject
    whose record no longer exists reads as stale (it cannot be verified).
    """
    opened = AsgsApplication.open(context.root)
    store = ApprovalStore(local_store, context.state_root)
    current = store.get(subject_type, subject_id)
    if current is None:
        return None
    digest = _current_digest_or_none(opened, subject_type, subject_id)
    return ApprovalView.from_approval(current, stale=digest != current.subject_digest)


def approval_pending_list(
    context: ProjectContext, local_store: LocalStore
) -> tuple[ApprovalView, ...]:
    """Return every current Approval as a view, in stable subject order.

    Read-only: one snapshot is opened for all ``stale`` computations, and
    views are ordered by ``(subject_type, subject_id)``.
    """
    opened = AsgsApplication.open(context.root)
    store = ApprovalStore(local_store, context.state_root)
    views: list[ApprovalView] = []
    for subject_type in sorted(SUBJECT_TYPES):
        directory = context.state_root / "local" / "approvals" / subject_type
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.yaml")):
            subject_id = path.stem
            current = store.get(subject_type, subject_id)
            if current is None:
                continue
            digest = _current_digest_or_none(opened, subject_type, subject_id)
            views.append(
                ApprovalView.from_approval(current, stale=digest != current.subject_digest)
            )
    return tuple(views)


__all__ = [
    "approval_pending_list",
    "current_approval",
    "resubmit_stale_approval",
    "set_approval_pending",
    "set_approval_state",
]
