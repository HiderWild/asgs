"""Local CancellationAction objects for two-phase plan cancellation.

Phase 2 follow-up Task 4: a CancellationAction is a local object (spec §9.3)
persisted under ``{state_root}/local/cancellations/`` — it never enters the
core Registry or ``.agent-state/records/``.  One action exists per
``request_id`` (``action_id = "cancel-" + request_id``); ``revision`` is the
object's own monotonic CAS token.

Status lifecycle: ``prepared`` (fence active) → ``ready`` (the record bundle
committed) → ``completed``/``failed`` via the reconciler; ``running`` and
``cleanup_pending`` are reserved for the Phase 5A/6A Runtime slice and are
never entered by this package.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, cast

from asgs.errors import AsgsError
from asgs.transactions.journal import _validated_transaction_id

CancellationActionStatus = Literal[
    "prepared",
    "ready",
    "running",
    "cleanup_pending",
    "completed",
    "failed",
]

CANCELLATION_ACTION_STATUSES: frozenset[str] = frozenset(
    {"prepared", "ready", "running", "cleanup_pending", "completed", "failed"}
)

# An action blocks execution commands for its Plan while in one of these states.
FENCE_STATUSES: frozenset[str] = frozenset({"prepared", "ready", "running", "cleanup_pending"})

_ACTION_SCHEMA = "asgs-cancellation-action/v1"


def _string_tuple(value: object, field: str) -> tuple[str, ...]:
    """Validate one persisted runtime-target field into a string tuple."""
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or any(type(item) is not str for item in value):
        raise ValueError(f"cancellation {field} must be a list of strings")
    return tuple(cast(str, item) for item in value)


class CancellationError(AsgsError):
    """A cancellation operation failed."""


class CorruptCancellationError(CancellationError):
    """A stored cancellation document violates the action object schema."""


@dataclass(frozen=True)
class CancellationAction:
    """One two-phase plan cancellation, durable in the local area."""

    action_id: str
    plan_id: str
    request_id: str
    expected_head: str
    expected_record_revisions: dict[str, int]
    revision: int
    status: CancellationActionStatus = "prepared"
    target_runtime_receipt_ids: tuple[str, ...] = ()
    target_extreme_start_action_ids: tuple[str, ...] = ()
    target_reservation_ids: tuple[str, ...] = ()
    failure_reason: str | None = None

    def __post_init__(self) -> None:
        if type(self.action_id) is not str or not self.action_id:
            raise TypeError("cancellation action_id must be a non-empty string")
        if type(self.plan_id) is not str or not self.plan_id:
            raise TypeError("cancellation plan_id must be a non-empty string")
        if type(self.request_id) is not str or not self.request_id:
            raise TypeError("cancellation request_id must be a non-empty string")
        if type(self.expected_head) is not str or not self.expected_head:
            raise TypeError("cancellation expected_head must be a non-empty string")
        if not isinstance(self.expected_record_revisions, dict) or any(
            type(key) is not str or type(value) is not int or value < 0
            for key, value in self.expected_record_revisions.items()
        ):
            raise ValueError(
                "cancellation expected_record_revisions must map ids to non-negative revisions"
            )
        if type(self.revision) is not int or self.revision < 0:
            raise ValueError("cancellation revision must be a non-negative integer")
        if type(self.status) is not str or self.status not in CANCELLATION_ACTION_STATUSES:
            raise ValueError(f"invalid cancellation action status: {self.status!r}")
        for field, value in (
            ("target_runtime_receipt_ids", self.target_runtime_receipt_ids),
            ("target_extreme_start_action_ids", self.target_extreme_start_action_ids),
            ("target_reservation_ids", self.target_reservation_ids),
        ):
            if not isinstance(value, tuple) or any(type(item) is not str for item in value):
                raise ValueError(f"cancellation {field} must be a tuple of strings")
        if self.failure_reason is not None and type(self.failure_reason) is not str:
            raise TypeError("cancellation failure_reason must be a string or null")

    def to_data(self) -> dict[str, object]:
        """Return the YAML-serializable mapping persisted for this action."""
        return {
            "schema": _ACTION_SCHEMA,
            "action_id": self.action_id,
            "plan_id": self.plan_id,
            "request_id": self.request_id,
            "expected_head": self.expected_head,
            "expected_record_revisions": dict(self.expected_record_revisions),
            "target_runtime_receipt_ids": list(self.target_runtime_receipt_ids),
            "target_extreme_start_action_ids": list(self.target_extreme_start_action_ids),
            "target_reservation_ids": list(self.target_reservation_ids),
            "status": self.status,
            "revision": self.revision,
            "failure_reason": self.failure_reason,
        }

    @classmethod
    def from_data(cls, data: Mapping[str, object]) -> CancellationAction:
        """Rebuild one CancellationAction from its stored mapping, validating shape."""
        if not isinstance(data, Mapping):
            raise TypeError("cancellation action data must be a mapping")
        if data.get("schema") != _ACTION_SCHEMA:
            raise ValueError("cancellation action data has an unknown schema")
        try:
            revisions = data.get("expected_record_revisions")
            if not isinstance(revisions, Mapping) or any(
                type(key) is not str or type(value) is not int for key, value in revisions.items()
            ):
                raise ValueError("expected_record_revisions is malformed")
            return cls(
                action_id=cast(str, data.get("action_id")),
                plan_id=cast(str, data.get("plan_id")),
                request_id=cast(str, data.get("request_id")),
                expected_head=cast(str, data.get("expected_head")),
                expected_record_revisions=dict(revisions),
                status=cast(CancellationActionStatus, data.get("status")),
                revision=cast(int, data.get("revision")),
                target_runtime_receipt_ids=_string_tuple(
                    data.get("target_runtime_receipt_ids"), "target_runtime_receipt_ids"
                ),
                target_extreme_start_action_ids=_string_tuple(
                    data.get("target_extreme_start_action_ids"),
                    "target_extreme_start_action_ids",
                ),
                target_reservation_ids=_string_tuple(
                    data.get("target_reservation_ids"), "target_reservation_ids"
                ),
                failure_reason=cast(str | None, data.get("failure_reason")),
            )
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise ValueError("malformed local CancellationAction data") from None


@dataclass(frozen=True)
class CancelPlanReply:
    """The durable reply of one ``cancel_plan`` orchestration."""

    transaction_id: str
    action_id: str
    status: CancellationActionStatus
    cancelled_count: int
    idempotent: bool

    def __post_init__(self) -> None:
        _validated_transaction_id(self.transaction_id, require_mcp_id=True)
        if type(self.action_id) is not str or not self.action_id:
            raise TypeError("cancellation reply action_id must be a non-empty string")
        if type(self.status) is not str or self.status not in CANCELLATION_ACTION_STATUSES:
            raise ValueError(f"invalid cancellation reply status: {self.status!r}")
        if type(self.cancelled_count) is not int or self.cancelled_count < 1:
            raise ValueError("cancellation reply cancelled_count must be a positive integer")
        if type(self.idempotent) is not bool:
            raise TypeError("cancellation reply idempotent must be a boolean")


__all__ = [
    "CANCELLATION_ACTION_STATUSES",
    "CancelPlanReply",
    "CancellationAction",
    "CancellationActionStatus",
    "CancellationError",
    "CorruptCancellationError",
    "FENCE_STATUSES",
]
