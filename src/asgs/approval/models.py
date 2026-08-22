"""Local Approval objects and their §8.8 state machine.

Phase 2 follow-up Task 1: an Approval is a local object (spec table at line
111) persisted under ``{state_root}/local/approvals/`` — it never enters the
core Registry or ``.agent-state/records/``.  One current Approval exists per
``(subject_type, subject_id)``; ``revision`` is the object's own monotonic
CAS token.  ``ApprovalView`` adds the computed ``stale`` flag (current digest
vs ``subject_digest``), which is never persisted.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, cast

from asgs.errors import AsgsError

ApprovalState = Literal["pending", "approved", "changes_requested", "rejected", "withdrawn"]
SubjectType = Literal["requirement", "plan"]

APPROVAL_STATES: frozenset[str] = frozenset(
    {"pending", "approved", "changes_requested", "rejected", "withdrawn"}
)
SUBJECT_TYPES: frozenset[str] = frozenset({"requirement", "plan"})

_APPROVAL_SCHEMA = "asgs-local-approval/v1"


class ApprovalError(AsgsError):
    """An approval operation failed."""


class CorruptApprovalError(ApprovalError):
    """A stored approval document violates the approval object schema."""


@dataclass(frozen=True)
class LocalApproval:
    """One current local Approval for a requirement or plan subject."""

    id: str
    subject_type: SubjectType
    subject_id: str
    subject_digest: str
    subject_commit: str | None
    state: ApprovalState
    revision: int
    created_at: str
    updated_at: str
    note: str | None

    def __post_init__(self) -> None:
        if type(self.id) is not str or not self.id:
            raise TypeError("approval id must be a non-empty string")
        if type(self.subject_type) is not str or self.subject_type not in SUBJECT_TYPES:
            raise ValueError(f"invalid approval subject type: {self.subject_type!r}")
        if type(self.subject_id) is not str or not self.subject_id:
            raise TypeError("approval subject_id must be a non-empty string")
        if type(self.subject_digest) is not str or not self.subject_digest:
            raise TypeError("approval subject_digest must be a non-empty string")
        if self.subject_commit is not None and type(self.subject_commit) is not str:
            raise TypeError("approval subject_commit must be a string or null")
        if type(self.state) is not str or self.state not in APPROVAL_STATES:
            raise ValueError(f"invalid approval state: {self.state!r}")
        if type(self.revision) is not int or self.revision < 0:
            raise ValueError("approval revision must be a non-negative integer")
        if type(self.created_at) is not str or not self.created_at:
            raise TypeError("approval created_at must be a non-empty string")
        if type(self.updated_at) is not str or not self.updated_at:
            raise TypeError("approval updated_at must be a non-empty string")
        if self.note is not None and type(self.note) is not str:
            raise TypeError("approval note must be a string or null")

    def to_data(self) -> dict[str, object]:
        """Return the YAML-serializable mapping persisted for this Approval."""
        return {
            "schema": _APPROVAL_SCHEMA,
            "id": self.id,
            "subject_type": self.subject_type,
            "subject_id": self.subject_id,
            "subject_digest": self.subject_digest,
            "subject_commit": self.subject_commit,
            "state": self.state,
            "revision": self.revision,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "note": self.note,
        }

    @classmethod
    def from_data(cls, data: Mapping[str, object]) -> LocalApproval:
        """Rebuild one LocalApproval from its stored mapping, validating shape."""
        if not isinstance(data, Mapping):
            raise TypeError("approval data must be a mapping")
        if data.get("schema") != _APPROVAL_SCHEMA:
            raise ValueError("approval data has an unknown schema")
        try:
            return cls(
                id=cast(str, data.get("id")),
                subject_type=cast(SubjectType, data.get("subject_type")),
                subject_id=cast(str, data.get("subject_id")),
                subject_digest=cast(str, data.get("subject_digest")),
                subject_commit=cast(str | None, data.get("subject_commit")),
                state=cast(ApprovalState, data.get("state")),
                revision=cast(int, data.get("revision")),
                created_at=cast(str, data.get("created_at")),
                updated_at=cast(str, data.get("updated_at")),
                note=cast(str | None, data.get("note")),
            )
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise ValueError("malformed local Approval data") from None


@dataclass(frozen=True)
class ApprovalView:
    """A current Approval plus the computed, never-persisted ``stale`` flag."""

    id: str
    subject_type: SubjectType
    subject_id: str
    subject_digest: str
    subject_commit: str | None
    state: ApprovalState
    revision: int
    created_at: str
    updated_at: str
    note: str | None
    stale: bool

    @classmethod
    def from_approval(cls, approval: LocalApproval, *, stale: bool) -> ApprovalView:
        """Project one stored Approval into its view, attaching ``stale``."""
        if type(approval) is not LocalApproval:
            raise TypeError("approval must be an exact LocalApproval")
        if type(stale) is not bool:
            raise TypeError("stale must be a boolean")
        return cls(
            id=approval.id,
            subject_type=approval.subject_type,
            subject_id=approval.subject_id,
            subject_digest=approval.subject_digest,
            subject_commit=approval.subject_commit,
            state=approval.state,
            revision=approval.revision,
            created_at=approval.created_at,
            updated_at=approval.updated_at,
            note=approval.note,
            stale=stale,
        )


__all__ = [
    "APPROVAL_STATES",
    "ApprovalError",
    "ApprovalState",
    "ApprovalView",
    "CorruptApprovalError",
    "LocalApproval",
    "SUBJECT_TYPES",
    "SubjectType",
]
