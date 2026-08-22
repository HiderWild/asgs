"""Local steer decision records and the classifier output shapes.

Phase 2 slice "steer 分类": a steer is a recorded direction decision
(``retry`` / ``skip`` / ``replan`` / ``escalate``) for a Plan/Stage/Task
subject stuck in ``blocked`` or ``rework_required``.  Steer records are
local objects (design §2.3) persisted under ``{state_root}/local/steers/`` —
they never enter the core Registry.  Decisions are event-appended: the same
subject may be steered many times, and ``sequence`` is the per-subject
monotonic CAS token starting at 1.  ``SteerSuggestion`` is the output of the
pure ``classify_steer`` function (§2.2 rule table) and is never persisted.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, cast

from asgs.errors import AsgsError

SteerDecision = Literal["retry", "skip", "replan", "escalate"]
PriorState = Literal["blocked", "rework_required"]
SubjectType = Literal["plan", "stage", "task"]

STEER_DECISIONS: frozenset[str] = frozenset({"retry", "skip", "replan", "escalate"})
PRIOR_STATES: frozenset[str] = frozenset({"blocked", "rework_required"})
SUBJECT_TYPES: frozenset[str] = frozenset({"plan", "stage", "task"})

_STEER_SCHEMA = "asgs-local-steer/v1"


class SteerError(AsgsError):
    """A steer classification or recording operation failed."""


@dataclass(frozen=True)
class LocalSteer:
    """One appended steer decision event for one subject."""

    id: str  # f"{subject_type}:{subject_id}:{sequence}"
    subject_type: SubjectType
    subject_id: str
    prior_state: PriorState
    decision: SteerDecision
    reason: str  # 必填、非空
    sequence: int  # 同一 subject 的单调序号（CAS 依据），从 1 开始
    created_at: str

    def __post_init__(self) -> None:
        if type(self.id) is not str or not self.id:
            raise TypeError("steer id must be a non-empty string")
        if type(self.subject_type) is not str or self.subject_type not in SUBJECT_TYPES:
            raise ValueError(f"invalid steer subject type: {self.subject_type!r}")
        if type(self.subject_id) is not str or not self.subject_id:
            raise TypeError("steer subject_id must be a non-empty string")
        if type(self.prior_state) is not str or self.prior_state not in PRIOR_STATES:
            raise ValueError(f"invalid steer prior_state: {self.prior_state!r}")
        if type(self.decision) is not str or self.decision not in STEER_DECISIONS:
            raise ValueError(f"invalid steer decision: {self.decision!r}")
        if type(self.reason) is not str or not self.reason.strip():
            raise TypeError("steer reason must be a non-empty string")
        if type(self.sequence) is not int or self.sequence < 1:
            raise ValueError("steer sequence must be a positive integer")
        if type(self.created_at) is not str or not self.created_at:
            raise TypeError("steer created_at must be a non-empty string")

    def to_data(self) -> dict[str, object]:
        """Return the YAML-serializable mapping persisted for this steer."""
        return {
            "schema": _STEER_SCHEMA,
            "id": self.id,
            "subject_type": self.subject_type,
            "subject_id": self.subject_id,
            "prior_state": self.prior_state,
            "decision": self.decision,
            "reason": self.reason,
            "sequence": self.sequence,
            "created_at": self.created_at,
        }

    @classmethod
    def from_data(cls, data: Mapping[str, object]) -> LocalSteer:
        """Rebuild one LocalSteer from its stored mapping, validating shape."""
        if not isinstance(data, Mapping):
            raise TypeError("steer data must be a mapping")
        if data.get("schema") != _STEER_SCHEMA:
            raise ValueError("steer data has an unknown schema")
        try:
            return cls(
                id=cast(str, data.get("id")),
                subject_type=cast(SubjectType, data.get("subject_type")),
                subject_id=cast(str, data.get("subject_id")),
                prior_state=cast(PriorState, data.get("prior_state")),
                decision=cast(SteerDecision, data.get("decision")),
                reason=cast(str, data.get("reason")),
                sequence=cast(int, data.get("sequence")),
                created_at=cast(str, data.get("created_at")),
            )
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise ValueError("malformed local steer data") from None


@dataclass(frozen=True)
class SteerView:
    """Read-side projection of one stored LocalSteer (display shape)."""

    id: str
    subject_type: SubjectType
    subject_id: str
    prior_state: PriorState
    decision: SteerDecision
    reason: str
    sequence: int
    created_at: str

    def __post_init__(self) -> None:
        if type(self.id) is not str or not self.id:
            raise TypeError("steer view id must be a non-empty string")
        if type(self.subject_type) is not str or self.subject_type not in SUBJECT_TYPES:
            raise ValueError(f"invalid steer subject type: {self.subject_type!r}")
        if type(self.subject_id) is not str or not self.subject_id:
            raise TypeError("steer view subject_id must be a non-empty string")
        if type(self.prior_state) is not str or self.prior_state not in PRIOR_STATES:
            raise ValueError(f"invalid steer prior_state: {self.prior_state!r}")
        if type(self.decision) is not str or self.decision not in STEER_DECISIONS:
            raise ValueError(f"invalid steer decision: {self.decision!r}")
        if type(self.reason) is not str or not self.reason.strip():
            raise TypeError("steer view reason must be a non-empty string")
        if type(self.sequence) is not int or self.sequence < 1:
            raise ValueError("steer view sequence must be a positive integer")
        if type(self.created_at) is not str or not self.created_at:
            raise TypeError("steer view created_at must be a non-empty string")

    @classmethod
    def from_steer(cls, steer: LocalSteer) -> SteerView:
        """Project one stored LocalSteer into its read-side view."""
        if type(steer) is not LocalSteer:
            raise TypeError("steer must be an exact LocalSteer")
        return cls(
            id=steer.id,
            subject_type=steer.subject_type,
            subject_id=steer.subject_id,
            prior_state=steer.prior_state,
            decision=steer.decision,
            reason=steer.reason,
            sequence=steer.sequence,
            created_at=steer.created_at,
        )


@dataclass(frozen=True)
class SteerSuggestion:
    """The deterministic classifier output for one subject (never persisted).

    ``classify_steer`` is a pure function and takes no ``subject_id``, so the
    field is left empty here and filled in by the read projection (the MCP
    layer) that knows the queried subject.  ``suggested_decision`` is the
    rule table's default — "retry" wherever a rule states it, "replan" for
    plan-level suggestions that never contain retry — and None only when the
    sole available decision is ``escalate``.  ``available_decisions`` is the
    hit rule's set filtered through the decision × subject compatibility
    table (§2.4 ①).  ``basis`` names the hit rule and its key inputs.
    """

    subject_type: str
    subject_id: str
    current_state: str
    reason_present: bool
    retry_count: int
    suggested_decision: SteerDecision | None
    available_decisions: tuple[str, ...]
    basis: tuple[str, ...]

    def __post_init__(self) -> None:
        if type(self.subject_type) is not str or self.subject_type not in SUBJECT_TYPES:
            raise ValueError(f"invalid steer subject type: {self.subject_type!r}")
        if type(self.subject_id) is not str:
            raise TypeError("steer suggestion subject_id must be a string")
        if type(self.current_state) is not str or self.current_state not in PRIOR_STATES:
            raise ValueError(f"invalid steer current_state: {self.current_state!r}")
        if type(self.reason_present) is not bool:
            raise TypeError("reason_present must be a boolean")
        if type(self.retry_count) is not int or self.retry_count < 0:
            raise ValueError("retry_count must be a non-negative integer")
        if self.suggested_decision is not None and (
            type(self.suggested_decision) is not str
            or self.suggested_decision not in STEER_DECISIONS
        ):
            raise ValueError(f"invalid suggested decision: {self.suggested_decision!r}")
        if self.suggested_decision is not None and self.suggested_decision not in (
            self.available_decisions
        ):
            raise ValueError("suggested_decision must be one of the available decisions")
        if type(self.available_decisions) is not tuple or any(
            type(decision) is not str or decision not in STEER_DECISIONS
            for decision in self.available_decisions
        ):
            raise ValueError("available_decisions must be a tuple of steer decisions")
        if type(self.basis) is not tuple or any(type(item) is not str for item in self.basis):
            raise ValueError("basis must be a tuple of strings")


__all__ = [
    "LocalSteer",
    "PRIOR_STATES",
    "PriorState",
    "STEER_DECISIONS",
    "SteerDecision",
    "SteerError",
    "SteerSuggestion",
    "SteerView",
    "SUBJECT_TYPES",
    "SubjectType",
]
