"""Steer service: the deterministic classifier and the record path.

``classify_steer`` is a pure function implementing the §2.2 rule table; it
never touches I/O and never reads the store.  ``record_steer`` validates
that the subject record exists in the core registry (opened under the
workspace write lock), the reason is non-empty, and the decision × subject
compatibility table (§2.4 ①) permits the decision, then appends one
LocalSteer event.  **Lock order is fixed workspace → local** — the v3
bundle writer and the architecture adapters (``mcp/tools``) already take the
same order, so steer writes cannot deadlock against them.  This task
implements the pure record path only; dispatching ``retry`` / ``skip`` to
the execution commands is Task 3.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from asgs.application import AsgsApplication
from asgs.errors import ErrorCode
from asgs.local_store.store import LocalStore
from asgs.paths import normalize_repo_path
from asgs.project import ProjectContext
from asgs.records import LoadedRecord
from asgs.steer.models import (
    LocalSteer,
    PRIOR_STATES,
    SteerDecision,
    SteerError,
    SteerSuggestion,
    SteerView,
    SUBJECT_TYPES,
)
from asgs.steer.store import SteerStore, _require_decision, _require_prior_state, _require_reason
from asgs.transactions.locking import WorkspaceWriteLock

_WRITE_LOCK_REL = Path("tmp") / "locks" / "write.lock"

# The core registry type backing each steer subject kind.
_EXPECTED_RECORD_TYPES: dict[str, str] = {
    "plan": "Plan",
    "stage": "PlanStage",
    "task": "Task",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _compat_legal(
    subject_type: str,
    current_state: str,
    completion_requirement: str | None,
) -> frozenset[str]:
    """The §2.4 ① decision × subject compatibility table as a legal set.

    ``replan`` / ``escalate`` are recordable for every subject; ``retry`` is
    rejected for plan subjects (D3 — plan-level retry has no transition);
    ``skip`` is only legal for a blocked task whose ``completion_requirement``
    is ``optional``.
    """
    legal = {"replan", "escalate"}
    if subject_type != "plan":
        legal.add("retry")
    if (
        subject_type == "task"
        and current_state == "blocked"
        and completion_requirement == "optional"
    ):
        legal.add("skip")
    return frozenset(legal)


def classify_steer(
    subject_type: str,
    current_state: str,
    *,
    completion_requirement: str | None = None,
    reason_present: bool,
    retry_count: int,
) -> SteerSuggestion:
    """Classify one subject with the deterministic §2.2 rule table.

    Pure function: no store access, no workspace lock, no text analysis.
    Rules fire in order and the first hit yields the suggestion set; the set
    is then filtered through the §2.4 ① compatibility table (so ``retry``
    never survives for a plan, and ``skip`` only for a blocked optional
    task).  Identical inputs always produce identical output.  ``retry_count``
    is the subject's prior ``retry`` decisions (0 for none), supplied by the
    caller; ``completion_requirement`` only matters for task subjects.
    """
    _require_classify_inputs(
        subject_type, current_state, completion_requirement, reason_present, retry_count
    )
    available: tuple[str, ...]
    basis: tuple[str, ...]
    if not reason_present:
        # rule 1: a stuck subject without any recorded reason must be judged
        # by a human — no automatic suggestion.
        available = ("escalate",)
        basis = ("rule:1", "reason_present:false")
    elif retry_count >= 2:
        # rule 2: repeated retries have not resolved the stall; stop
        # suggesting automatic directions.
        available = ("escalate",)
        basis = ("rule:2", f"retry_count:{retry_count}")
    elif current_state == "rework_required":
        # rule 3: rework keeps the old result, so skipping would leave it
        # dangling — skip is never suggested (the compatibility filter also
        # rejects it for rework_required).
        available = ("retry", "replan", "escalate")
        basis = ("rule:3", f"state:{current_state}")
    elif subject_type == "plan":
        # rule 4 (plan): plan-level retry has no transition this phase (D3).
        available = ("replan", "escalate")
        basis = ("rule:4", f"state:{current_state}", f"subject_type:{subject_type}")
    elif subject_type == "task":
        # rule 4 (task): skip is only suggested for blocked optional tasks.
        if completion_requirement == "optional":
            available = ("retry", "skip", "escalate")
            requirement_basis = "completion_requirement:optional"
        else:
            available = ("retry", "escalate")
            requirement_basis = "completion_requirement:required"
        basis = (
            "rule:4",
            f"state:{current_state}",
            f"subject_type:{subject_type}",
            requirement_basis,
        )
    else:
        # rule 4 (stage).
        available = ("retry", "replan", "escalate")
        basis = ("rule:4", f"state:{current_state}", f"subject_type:{subject_type}")
    legal = _compat_legal(subject_type, current_state, completion_requirement)
    filtered = tuple(decision for decision in available if decision in legal)
    if "retry" in filtered:
        suggested: SteerDecision | None = "retry"
    elif "replan" in filtered:
        suggested = "replan"
    else:
        suggested = None
    return SteerSuggestion(
        subject_type=subject_type,
        subject_id="",
        current_state=current_state,
        reason_present=reason_present,
        retry_count=retry_count,
        suggested_decision=suggested,
        available_decisions=filtered,
        basis=basis,
    )


def _require_classify_inputs(
    subject_type: object,
    current_state: object,
    completion_requirement: object,
    reason_present: object,
    retry_count: object,
) -> None:
    if type(subject_type) is not str or subject_type not in SUBJECT_TYPES:
        raise ValueError(f"invalid steer subject type: {subject_type!r}")
    if type(current_state) is not str or current_state not in PRIOR_STATES:
        raise ValueError(f"invalid steer current_state: {current_state!r}")
    if completion_requirement is not None and (
        type(completion_requirement) is not str
        or completion_requirement not in ("required", "optional")
    ):
        raise ValueError(f"invalid completion_requirement: {completion_requirement!r}")
    if type(reason_present) is not bool:
        raise TypeError("reason_present must be a boolean")
    if type(retry_count) is not int or retry_count < 0:
        raise ValueError("retry_count must be a non-negative integer")


def _require_subject_type(subject_type: str) -> None:
    if type(subject_type) is not str or subject_type not in SUBJECT_TYPES:
        raise SteerError(
            ErrorCode.INVALID_RECORD,
            "Steer subject type is not supported.",
            details={"subject_type": subject_type},
        )


def _require_safe_subject_id(subject_id: str) -> None:
    """Reject subject ids that cannot be a portable repository-relative path.

    ``normalize_repo_path`` rejects ``..`` segments, absolute paths, Windows
    drives, reserved device names, and control characters — the same
    ``resolve_repo_path`` semantics ``LocalStore`` enforces on the rel, but
    surfaced before any record lookup or store access.
    """
    if type(subject_id) is not str or not subject_id:
        raise SteerError(
            ErrorCode.INVALID_RECORD,
            "Steer subject_id must be a non-empty string.",
            details={"subject_id": subject_id},
        )
    normalize_repo_path(subject_id)


def _subject_record(opened: AsgsApplication, subject_type: str, subject_id: str) -> LoadedRecord:
    """Return the core record backing one subject, or refuse (INVALID_RECORD)."""
    record = opened.records.by_id.get(subject_id)
    if record is None or record.type != _EXPECTED_RECORD_TYPES[subject_type]:
        raise SteerError(
            ErrorCode.INVALID_RECORD,
            "Steer subject record does not exist.",
            details={"subject_type": subject_type, "subject_id": subject_id},
        )
    return record


def _require_compatible(
    subject_type: str,
    prior_state: str,
    decision: str,
    record: LoadedRecord,
) -> None:
    """Reject any decision the §2.4 ① table forbids for this subject.

    ``retry`` × plan, ``skip`` × stage, ``skip`` × task(required) and
    ``skip`` × task(rework_required) are not applicable; ``replan`` and
    ``escalate`` are recordable for every subject.
    """
    requirement = cast(
        str | None, record.data.get("completion_requirement") if subject_type == "task" else None
    )
    if decision in _compat_legal(subject_type, prior_state, requirement):
        return
    raise SteerError(
        ErrorCode.INVALID_STATE_TRANSITION,
        "Steer decision is not applicable to this subject (decision_not_applicable).",
        details={
            "subject_type": subject_type,
            "subject_id": record.record_id,
            "prior_state": prior_state,
            "decision": decision,
        },
    )


@contextmanager
def _workspace_locked(
    context: ProjectContext, local_store: LocalStore, lock_timeout: float
) -> Iterator[tuple[AsgsApplication, SteerStore]]:
    """Open a fresh snapshot and steer store under the workspace lock.

    Lock order is fixed as workspace write lock → local store lock: the
    subject-record check reads the snapshot opened inside the workspace lock
    and the steer event is then appended to the local area.  The v3 bundle
    writer and the architecture adapters take the same order, so steer
    writes can never deadlock against them.
    """
    lock_path = context.state_root / _WRITE_LOCK_REL
    with WorkspaceWriteLock(lock_path, timeout=lock_timeout):
        opened = AsgsApplication.open(context.root)
        yield opened, SteerStore(local_store, context.state_root)


def record_steer(
    context: ProjectContext,
    local_store: LocalStore,
    *,
    subject_type: str,
    subject_id: str,
    prior_state: str,
    decision: str,
    reason: str,
    lock_timeout: float = 5.0,
) -> LocalSteer:
    """Record one steer decision event for a real, stuck subject.

    Rejects an unsupported subject type (``INVALID_RECORD``), an unsafe
    ``subject_id`` (``INVALID_REPO_PATH``), a blank ``reason``, a subject
    whose core record is missing or of the wrong type (``INVALID_RECORD``),
    and any decision the §2.4 ① compatibility table forbids for this subject
    (``INVALID_STATE_TRANSITION`` — ``decision_not_applicable``).  The
    appended sequence is CAS-guarded inside the store: a concurrent append
    between the latest read and the write raises ``REVISION_CONFLICT`` and
    nothing is written.  This task records decisions only — dispatching
    ``retry`` / ``skip`` transitions is Task 3.
    """
    _require_subject_type(subject_type)
    _require_safe_subject_id(subject_id)
    _require_prior_state(prior_state)
    _require_decision(decision)
    _require_reason(reason)
    with _workspace_locked(context, local_store, lock_timeout) as (opened, store):
        record = _subject_record(opened, subject_type, subject_id)
        _require_compatible(subject_type, prior_state, decision, record)
        current = store.get_latest(subject_type, subject_id)
        expected = current.sequence if current is not None else 0
        return store.put(
            subject_type,
            subject_id,
            prior_state=prior_state,
            decision=decision,
            reason=reason,
            expected_sequence=expected,
        )


def latest_steer(
    context: ProjectContext,
    local_store: LocalStore,
    *,
    subject_type: str,
    subject_id: str,
) -> SteerView | None:
    """Return the newest steer record for one subject, or None if absent.

    Read-only: no workspace lock is taken; the store's own
    ``local_store_lock`` keeps the read consistent.
    """
    _require_subject_type(subject_type)
    _require_safe_subject_id(subject_id)
    store = SteerStore(local_store, context.state_root)
    latest = store.get_latest(subject_type, subject_id)
    return SteerView.from_steer(latest) if latest is not None else None


def steer_list(
    context: ProjectContext,
    local_store: LocalStore,
    *,
    subject_type: str | None = None,
    subject_id: str | None = None,
) -> tuple[SteerView, ...]:
    """Return every steer record, optionally filtered, in stable order.

    Read-only: records are ordered by ``(subject_type, subject_id,
    sequence)``, so one subject's history reads sequence-ascending and the
    unhandled ``escalate`` / ``replan`` decisions stay visible in order.
    """
    store = SteerStore(local_store, context.state_root)
    return tuple(
        SteerView.from_steer(event)
        for event in store.list(subject_type=subject_type, subject_id=subject_id)
    )


__all__ = [
    "classify_steer",
    "latest_steer",
    "record_steer",
    "steer_list",
]
