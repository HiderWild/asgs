"""Local Approval objects with digest binding (Phase 2 follow-up Task 1).

Approvals are local objects persisted under ``{state_root}/local/approvals/``
(Git-ignored); they never enter the core Registry.  One current Approval
exists per ``(subject_type, subject_id)`` with its own monotonic revision,
a digest bound to the current committed record snapshot (requirement →
``definition_digest``, plan → ``plan_aggregate_digest``), and the §8.8 state
machine.
"""

from __future__ import annotations

from asgs.approval.models import (
    APPROVAL_STATES,
    ApprovalError,
    ApprovalState,
    ApprovalView,
    CorruptApprovalError,
    LocalApproval,
    SUBJECT_TYPES,
    SubjectType,
)
from asgs.approval.service import (
    approval_pending_list,
    current_approval,
    resubmit_stale_approval,
    set_approval_pending,
    set_approval_state,
)
from asgs.approval.store import ApprovalStore

__all__ = [
    "APPROVAL_STATES",
    "ApprovalError",
    "ApprovalState",
    "ApprovalStore",
    "ApprovalView",
    "CorruptApprovalError",
    "LocalApproval",
    "SUBJECT_TYPES",
    "SubjectType",
    "approval_pending_list",
    "current_approval",
    "resubmit_stale_approval",
    "set_approval_pending",
    "set_approval_state",
]
