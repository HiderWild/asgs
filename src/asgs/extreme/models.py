"""Local ExtremePreparation objects and their read views (Phase 6B Task B2).

An ExtremePreparation is a local object (design §11, plan §2.1) persisted
under ``{state_root}/local/extreme/`` — it never enters the core Registry or
Git.  One preparation exists per Plan; ``revision`` is the object's own
monotonic CAS token.  ``mock_bindings`` is a derived read-side projection
keyed by ``(consumer_stage_id, dependency_stage_id)`` (the B1 duck-typed
``PreparationView`` shape ``compute_ready_frontier(mode="extreme")`` reads),
never persisted.  ``PreparationIssue`` records one direct-dependency gap:
``mock_needed`` for a non-forbidden consumer without a real result, or
``waiting_for_dependency`` for a ``speculative_start_forbidden=true`` Stage
(design §11 — never a ``not_supported`` and never a mock proposal).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, cast

from asgs.errors import AsgsError

PreparationStatus = Literal[
    "analyzing",
    "repair_needed",
    "ready",
    "starting",
    "running",
    "completed",
    "invalidated",
    "discarded",
]
IssueKind = Literal["mock_needed", "waiting_for_dependency"]
InspectionClassification = Literal["ready", "repairable", "warning", "not_supported"]
DependencyInputSource = Literal["result", "mock"]
StartActionStatus = Literal["starting", "running", "completed", "failed", "interrupted"]

PREPARATION_STATUSES: frozenset[str] = frozenset(
    {
        "analyzing",
        "repair_needed",
        "ready",
        "starting",
        "running",
        "completed",
        "invalidated",
        "discarded",
    }
)
ISSUE_KINDS: frozenset[str] = frozenset({"mock_needed", "waiting_for_dependency"})
CLASSIFICATIONS: frozenset[str] = frozenset({"ready", "repairable", "warning", "not_supported"})
DEPENDENCY_INPUT_SOURCES: frozenset[str] = frozenset({"result", "mock"})
START_ACTION_STATUSES: frozenset[str] = frozenset(
    {"starting", "running", "completed", "failed", "interrupted"}
)
#: The statuses under which a StartAction's frozen assignments are
#: authoritative for the completion read: a ``failed`` or ``interrupted``
#: action never activated its Stages (atomicity), so its assignments must not
#: attach to a Stage that completes through some other path.
START_ACTION_ACTIVE_STATUSES: frozenset[str] = frozenset({"starting", "running", "completed"})
START_ACTION_TERMINAL_STATUSES: frozenset[str] = frozenset({"completed", "failed", "interrupted"})

#: Terminal statuses.  A preparation in any other status is "open": the
#: idempotent ``extreme_prepare`` returns the original result instead of
#: creating a new object.
TERMINAL_STATUSES: frozenset[str] = frozenset({"completed", "invalidated", "discarded"})

_PREPARATION_SCHEMA = "asgs-local-extreme-preparation/v1"
_MOCK_SCHEMA = "asgs-local-extreme-mock/v1"
_ACTION_SCHEMA = "asgs-local-extreme-start-action/v1"


def _string_tuple(raw: object) -> tuple[str, ...]:
    """The stored list of strings, rejecting anything malformed."""
    if not isinstance(raw, (list, tuple)) or any(type(item) is not str for item in raw):
        raise ValueError("malformed local preparation data")
    return tuple(raw)


class ExtremePreparationError(AsgsError):
    """An extreme preparation operation failed."""


class CorruptExtremePreparationError(ExtremePreparationError):
    """A stored extreme document violates the extreme object schema."""


@dataclass(frozen=True)
class PreparationIssue:
    """One direct-dependency gap of one consumer Stage at analysis time."""

    consumer_stage_id: str
    dependency_stage_id: str
    kind: IssueKind

    def __post_init__(self) -> None:
        if type(self.consumer_stage_id) is not str or not self.consumer_stage_id:
            raise TypeError("issue consumer_stage_id must be a non-empty string")
        if type(self.dependency_stage_id) is not str or not self.dependency_stage_id:
            raise TypeError("issue dependency_stage_id must be a non-empty string")
        if type(self.kind) is not str or self.kind not in ISSUE_KINDS:
            raise ValueError(f"invalid issue kind: {self.kind!r}")

    def to_data(self) -> dict[str, object]:
        """Return the YAML-serializable mapping persisted for this issue."""
        return {
            "consumer_stage_id": self.consumer_stage_id,
            "dependency_stage_id": self.dependency_stage_id,
            "kind": self.kind,
        }

    @classmethod
    def from_data(cls, data: Mapping[str, object]) -> PreparationIssue:
        """Rebuild one issue from its stored mapping, validating shape."""
        if not isinstance(data, Mapping):
            raise TypeError("issue data must be a mapping")
        try:
            return cls(
                consumer_stage_id=cast(str, data.get("consumer_stage_id")),
                dependency_stage_id=cast(str, data.get("dependency_stage_id")),
                kind=cast(IssueKind, data.get("kind")),
            )
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise ValueError("malformed local preparation issue data") from None


@dataclass(frozen=True)
class MockBindingInfo:
    """One mock binding as exposed per consumer edge (B1 duck-typed shape).

    ``mock_bindings: Mapping[tuple[str, str], MockBindingInfo]`` keyed by
    ``(consumer_stage_id, dependency_stage_id)``; the B1 frontier reads
    ``mock_digest`` and ``contract_digest`` only.
    """

    dependency_stage_id: str
    mock_digest: str
    contract_digest: str | None

    def __post_init__(self) -> None:
        if type(self.dependency_stage_id) is not str or not self.dependency_stage_id:
            raise TypeError("binding dependency_stage_id must be a non-empty string")
        if type(self.mock_digest) is not str or not self.mock_digest:
            raise TypeError("binding mock_digest must be a non-empty string")
        if self.contract_digest is not None and type(self.contract_digest) is not str:
            raise TypeError("binding contract_digest must be a string or null")


@dataclass(frozen=True)
class MockArtifact:
    """One stored mock payload, addressed by its canonical-YAML digest."""

    digest: str
    consumer_stage_id: str
    dependency_stage_id: str
    contract_digest: str | None
    payload: Mapping[str, object]
    created_at: str

    def __post_init__(self) -> None:
        if type(self.digest) is not str or not self.digest:
            raise TypeError("mock digest must be a non-empty string")
        if type(self.consumer_stage_id) is not str or not self.consumer_stage_id:
            raise TypeError("mock consumer_stage_id must be a non-empty string")
        if type(self.dependency_stage_id) is not str or not self.dependency_stage_id:
            raise TypeError("mock dependency_stage_id must be a non-empty string")
        if self.contract_digest is not None and type(self.contract_digest) is not str:
            raise TypeError("mock contract_digest must be a string or null")
        if not isinstance(self.payload, Mapping):
            raise TypeError("mock payload must be a mapping")
        if type(self.created_at) is not str or not self.created_at:
            raise TypeError("mock created_at must be a non-empty string")

    def to_data(self) -> dict[str, object]:
        """Return the YAML-serializable mapping persisted for this mock."""
        return {
            "schema": _MOCK_SCHEMA,
            "digest": self.digest,
            "consumer_stage_id": self.consumer_stage_id,
            "dependency_stage_id": self.dependency_stage_id,
            "contract_digest": self.contract_digest,
            "payload": dict(self.payload),
            "created_at": self.created_at,
        }

    @classmethod
    def from_data(cls, data: Mapping[str, object]) -> MockArtifact:
        """Rebuild one MockArtifact from its stored mapping, validating shape."""
        if not isinstance(data, Mapping):
            raise TypeError("mock data must be a mapping")
        if data.get("schema") != _MOCK_SCHEMA:
            raise ValueError("mock data has an unknown schema")
        try:
            return cls(
                digest=cast(str, data.get("digest")),
                consumer_stage_id=cast(str, data.get("consumer_stage_id")),
                dependency_stage_id=cast(str, data.get("dependency_stage_id")),
                contract_digest=cast(str | None, data.get("contract_digest")),
                payload=cast(Mapping[str, object], data.get("payload")),
                created_at=cast(str, data.get("created_at")),
            )
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise ValueError("malformed local mock data") from None


@dataclass(frozen=True)
class PreparationView:
    """One current ExtremePreparation (stored) plus its mock bindings.

    Persisted at ``{state_root}/local/extreme/preparations/{preparation_id}
    .yaml``.  ``mock_bindings`` is the authoritative per-edge binding table:
    two consumers may bind the same content-addressed mock digest as two
    consumer-local inputs (design §8 — "两个消费方局部绑定，共享同一 mock
    条目"), so the edge identity lives here, not in the shared artifact.
    ``mock_digests[]`` is the deduplicated list of referenced artifacts and
    backs the store's reference-completeness self-check.  ``preparation_id``
    names the Plan (one preparation per Plan; a terminal preparation may be
    replaced).
    """

    preparation_id: str
    plan_id: str
    plan_digest: str
    source_commit: str | None
    revision: int
    status: PreparationStatus
    issues: tuple[PreparationIssue, ...]
    assumptions: tuple[str, ...]
    contract_digests: tuple[str, ...]
    mock_digests: tuple[str, ...]
    allowed_task_ids: tuple[str, ...]
    max_concurrent_agents: int
    created_at: str
    updated_at: str
    expires_at: str | None
    #: (consumer_stage_id, dependency_stage_id) → binding.  Persisted as a
    #: list of mappings (tuple keys are not YAML-safe) and rebuilt on read.
    mock_bindings: Mapping[tuple[str, str], MockBindingInfo] = field(
        default_factory=dict, hash=False
    )

    def __post_init__(self) -> None:
        if type(self.preparation_id) is not str or not self.preparation_id:
            raise TypeError("preparation_id must be a non-empty string")
        if type(self.plan_id) is not str or not self.plan_id:
            raise TypeError("plan_id must be a non-empty string")
        if type(self.plan_digest) is not str or not self.plan_digest:
            raise TypeError("plan_digest must be a non-empty string")
        if self.source_commit is not None and type(self.source_commit) is not str:
            raise TypeError("source_commit must be a string or null")
        if type(self.revision) is not int or self.revision < 0:
            raise ValueError("preparation revision must be a non-negative integer")
        if type(self.status) is not str or self.status not in PREPARATION_STATUSES:
            raise ValueError(f"invalid preparation status: {self.status!r}")
        if type(self.issues) is not tuple or any(
            type(issue) is not PreparationIssue for issue in self.issues
        ):
            raise TypeError("issues must be a tuple of PreparationIssue")
        if type(self.assumptions) is not tuple or any(
            type(assumption) is not str for assumption in self.assumptions
        ):
            raise TypeError("assumptions must be a tuple of strings")
        if type(self.contract_digests) is not tuple or any(
            type(digest) is not str for digest in self.contract_digests
        ):
            raise TypeError("contract_digests must be a tuple of strings")
        if type(self.mock_digests) is not tuple or any(
            type(digest) is not str for digest in self.mock_digests
        ):
            raise TypeError("mock_digests must be a tuple of strings")
        if type(self.allowed_task_ids) is not tuple or any(
            type(task_id) is not str for task_id in self.allowed_task_ids
        ):
            raise TypeError("allowed_task_ids must be a tuple of strings")
        if type(self.max_concurrent_agents) is not int or self.max_concurrent_agents < 1:
            raise ValueError("max_concurrent_agents must be a positive integer")
        if type(self.created_at) is not str or not self.created_at:
            raise TypeError("preparation created_at must be a non-empty string")
        if type(self.updated_at) is not str or not self.updated_at:
            raise TypeError("preparation updated_at must be a non-empty string")
        if self.expires_at is not None and type(self.expires_at) is not str:
            raise TypeError("expires_at must be a string or null")
        if not isinstance(self.mock_bindings, Mapping):
            raise TypeError("mock_bindings must be a mapping")

    def to_data(self) -> dict[str, object]:
        """Return the YAML-serializable mapping persisted for this preparation."""
        return {
            "schema": _PREPARATION_SCHEMA,
            "preparation_id": self.preparation_id,
            "plan_id": self.plan_id,
            "plan_digest": self.plan_digest,
            "source_commit": self.source_commit,
            "revision": self.revision,
            "status": self.status,
            "issues": [issue.to_data() for issue in self.issues],
            "assumptions": list(self.assumptions),
            "contract_digests": list(self.contract_digests),
            "mock_digests": list(self.mock_digests),
            "allowed_task_ids": list(self.allowed_task_ids),
            "max_concurrent_agents": self.max_concurrent_agents,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
            "mock_bindings": [
                {
                    "consumer_stage_id": consumer_stage_id,
                    "dependency_stage_id": binding.dependency_stage_id,
                    "mock_digest": binding.mock_digest,
                    "contract_digest": binding.contract_digest,
                }
                for (consumer_stage_id, _dependency_stage_id), binding in self.mock_bindings.items()
            ],
        }

    @classmethod
    def from_data(cls, data: Mapping[str, object]) -> PreparationView:
        """Rebuild one PreparationView from its stored mapping, validating shape."""
        if not isinstance(data, Mapping):
            raise TypeError("preparation data must be a mapping")
        if data.get("schema") != _PREPARATION_SCHEMA:
            raise ValueError("preparation data has an unknown schema")
        try:
            raw_issues = data.get("issues", ())
            if not isinstance(raw_issues, (list, tuple)):
                raise ValueError("malformed local preparation data")
            issues = tuple(PreparationIssue.from_data(issue) for issue in raw_issues)
            bindings: dict[tuple[str, str], MockBindingInfo] = {}
            raw_bindings = data.get("mock_bindings", ())
            if not isinstance(raw_bindings, (list, tuple)):
                raise ValueError("malformed local preparation data")
            for entry in raw_bindings:
                if not isinstance(entry, Mapping):
                    raise ValueError("malformed local preparation data")
                consumer = entry.get("consumer_stage_id")
                dependency = entry.get("dependency_stage_id")
                digest = entry.get("mock_digest")
                contract = entry.get("contract_digest")
                if (
                    type(consumer) is not str
                    or type(dependency) is not str
                    or type(digest) is not str
                ):
                    raise ValueError("malformed local preparation data")
                bindings[(consumer, dependency)] = MockBindingInfo(
                    dependency_stage_id=dependency,
                    mock_digest=digest,
                    contract_digest=contract if type(contract) is str else None,
                )
            return cls(
                preparation_id=cast(str, data.get("preparation_id")),
                plan_id=cast(str, data.get("plan_id")),
                plan_digest=cast(str, data.get("plan_digest")),
                source_commit=cast(str | None, data.get("source_commit")),
                revision=cast(int, data.get("revision")),
                status=cast(PreparationStatus, data.get("status")),
                issues=issues,
                assumptions=_string_tuple(data.get("assumptions", ())),
                contract_digests=_string_tuple(data.get("contract_digests", ())),
                mock_digests=_string_tuple(data.get("mock_digests", ())),
                allowed_task_ids=_string_tuple(data.get("allowed_task_ids", ())),
                max_concurrent_agents=cast(int, data.get("max_concurrent_agents")),
                created_at=cast(str, data.get("created_at")),
                updated_at=cast(str, data.get("updated_at")),
                expires_at=cast(str | None, data.get("expires_at")),
                mock_bindings=bindings,
            )
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise ValueError("malformed local preparation data") from None


@dataclass(frozen=True)
class InspectionIssue:
    """One read-side classification row of one consumer Stage.

    ``classification`` is ``ready`` when the Stage has no open dependency gap
    (every direct dependency has a current result or a bound mock for a
    non-forbidden consumer), ``repairable`` for a gap — a missing mock
    (``kind=mock_needed``, add-mock guidance) or a forbidden Stage waiting
    for a real result (``kind=waiting_for_dependency``, note
    "等待直接依赖").  ``not_supported`` is reserved for real resource
    problems and is never emitted this phase (design §11).
    """

    consumer_stage_id: str
    dependency_stage_id: str | None
    classification: InspectionClassification
    kind: IssueKind | None
    note: str

    def __post_init__(self) -> None:
        if type(self.consumer_stage_id) is not str or not self.consumer_stage_id:
            raise TypeError("inspection consumer_stage_id must be a non-empty string")
        if self.dependency_stage_id is not None and (
            type(self.dependency_stage_id) is not str or not self.dependency_stage_id
        ):
            raise TypeError("inspection dependency_stage_id must be a string or null")
        if type(self.classification) is not str or self.classification not in CLASSIFICATIONS:
            raise ValueError(f"invalid inspection classification: {self.classification!r}")
        if self.kind is not None and (type(self.kind) is not str or self.kind not in ISSUE_KINDS):
            raise ValueError(f"invalid inspection kind: {self.kind!r}")
        if type(self.note) is not str or not self.note:
            raise TypeError("inspection note must be a non-empty string")


@dataclass(frozen=True)
class DependencyInput:
    """One direct-dependency binding frozen at extreme activation (§2.3 ⑤).

    The stage form is the only shape this phase emits: ``dependency_stage_id``
    plus ``source`` — ``result`` (only ``result_id``) or ``mock`` (always
    ``mock_digest``, ``contract_digest`` optional).  The task discriminator
    (``dependency_task_id``) belongs to a later Task-level slice; the
    structure validator rejects any mixing, and this DTO keeps the same
    purity so the frozen document and the recorded result cannot diverge.
    """

    dependency_stage_id: str
    source: DependencyInputSource
    result_id: str | None = None
    mock_digest: str | None = None
    contract_digest: str | None = None

    def __post_init__(self) -> None:
        if type(self.dependency_stage_id) is not str or not self.dependency_stage_id:
            raise TypeError("input dependency_stage_id must be a non-empty string")
        if type(self.source) is not str or self.source not in DEPENDENCY_INPUT_SOURCES:
            raise ValueError(f"invalid dependency input source: {self.source!r}")
        if self.source == "result":
            if type(self.result_id) is not str or not self.result_id:
                raise TypeError("a result input must carry a non-empty result_id")
            if self.mock_digest is not None or self.contract_digest is not None:
                raise TypeError("a result input never carries mock fields")
        else:
            if type(self.mock_digest) is not str or not self.mock_digest:
                raise TypeError("a mock input must carry a non-empty mock_digest")
            if self.result_id is not None:
                raise TypeError("a mock input never carries a result_id")
            if self.contract_digest is not None and type(self.contract_digest) is not str:
                raise TypeError("input contract_digest must be a string or null")

    def to_data(self) -> dict[str, object]:
        """Return the YAML/JSON-serializable mapping of one frozen input."""
        data: dict[str, object] = {
            "dependency_stage_id": self.dependency_stage_id,
            "source": self.source,
        }
        if self.source == "result":
            data["result_id"] = self.result_id
        else:
            data["mock_digest"] = self.mock_digest
            if self.contract_digest is not None:
                data["contract_digest"] = self.contract_digest
        return data

    @classmethod
    def from_data(cls, data: Mapping[str, object]) -> DependencyInput:
        """Rebuild one frozen input from its stored mapping, validating shape."""
        if not isinstance(data, Mapping):
            raise TypeError("input data must be a mapping")
        try:
            source = cast(DependencyInputSource, data.get("source"))
            result_id = data.get("result_id")
            mock_digest = data.get("mock_digest")
            contract_digest = data.get("contract_digest")
            if source == "result":
                if result_id is None:
                    raise ValueError("malformed local start action data")
                return cls(
                    dependency_stage_id=cast(str, data.get("dependency_stage_id")),
                    source=source,
                    result_id=cast(str, result_id),
                )
            if source == "mock":
                if mock_digest is None:
                    raise ValueError("malformed local start action data")
                return cls(
                    dependency_stage_id=cast(str, data.get("dependency_stage_id")),
                    source=source,
                    mock_digest=cast(str, mock_digest),
                    contract_digest=(contract_digest if type(contract_digest) is str else None),
                )
            raise ValueError("malformed local start action data")
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise ValueError("malformed local start action data") from None


@dataclass(frozen=True)
class WorkerAssignment:
    """One claimed Stage's frozen dependency inputs of one StartAction.

    ``status_before`` is the Stage's lifecycle status at freeze time
    (``planned`` for every extreme claim); ``dependency_inputs`` carries every
    direct dependency exactly once in graph-stable order and never changes
    while the worker runs (frozen at activation, no hot-swap).
    """

    consumer_stage_id: str
    status_before: str
    dependency_inputs: tuple[DependencyInput, ...]

    def __post_init__(self) -> None:
        if type(self.consumer_stage_id) is not str or not self.consumer_stage_id:
            raise TypeError("assignment consumer_stage_id must be a non-empty string")
        if type(self.status_before) is not str or not self.status_before:
            raise TypeError("assignment status_before must be a non-empty string")
        if type(self.dependency_inputs) is not tuple or any(
            type(item) is not DependencyInput for item in self.dependency_inputs
        ):
            raise TypeError("assignment dependency_inputs must be a tuple of DependencyInput")

    def to_data(self) -> dict[str, object]:
        """Return the YAML-serializable mapping persisted for this assignment."""
        return {
            "consumer_stage_id": self.consumer_stage_id,
            "status_before": self.status_before,
            "dependency_inputs": [item.to_data() for item in self.dependency_inputs],
        }

    @classmethod
    def from_data(cls, data: Mapping[str, object]) -> WorkerAssignment:
        """Rebuild one assignment from its stored mapping, validating shape."""
        if not isinstance(data, Mapping):
            raise TypeError("assignment data must be a mapping")
        try:
            raw_inputs = data.get("dependency_inputs", ())
            if not isinstance(raw_inputs, (list, tuple)):
                raise ValueError("malformed local start action data")
            return cls(
                consumer_stage_id=cast(str, data.get("consumer_stage_id")),
                status_before=cast(str, data.get("status_before")),
                dependency_inputs=tuple(DependencyInput.from_data(item) for item in raw_inputs),
            )
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise ValueError("malformed local start action data") from None


@dataclass(frozen=True)
class StartActionView:
    """One durable extreme start action (frozen at activation, B3).

    Persisted at ``{state_root}/local/extreme/actions/{start_action_id}.yaml``
    when the freeze happens; the worker assignments never change afterwards
    (no hot-swap), so the completion path reads this document — the latest
    action claiming a Stage by ``created_at`` — and writes
    ``StageResult.dependency_inputs`` item-for-item identical to the frozen
    assignment.  ``preparation_revision`` is the preparation revision the
    freeze was CAS-ed against; ``revision`` is the action document's own
    monotonic CAS token.
    """

    start_action_id: str
    preparation_id: str
    preparation_revision: int
    request_id: str
    claimed_stage_ids: tuple[str, ...]
    worker_assignments: tuple[WorkerAssignment, ...]
    status: StartActionStatus
    revision: int
    created_at: str
    updated_at: str

    def __post_init__(self) -> None:
        if type(self.start_action_id) is not str or not self.start_action_id:
            raise TypeError("start_action_id must be a non-empty string")
        if type(self.preparation_id) is not str or not self.preparation_id:
            raise TypeError("action preparation_id must be a non-empty string")
        if type(self.preparation_revision) is not int or self.preparation_revision < 0:
            raise ValueError("action preparation_revision must be a non-negative integer")
        if type(self.request_id) is not str or not self.request_id:
            raise TypeError("action request_id must be a non-empty string")
        if type(self.claimed_stage_ids) is not tuple or any(
            type(stage_id) is not str or not stage_id for stage_id in self.claimed_stage_ids
        ):
            raise TypeError("claimed_stage_ids must be a tuple of non-empty strings")
        if type(self.worker_assignments) is not tuple or any(
            type(assignment) is not WorkerAssignment for assignment in self.worker_assignments
        ):
            raise TypeError("worker_assignments must be a tuple of WorkerAssignment")
        if type(self.status) is not str or self.status not in START_ACTION_STATUSES:
            raise ValueError(f"invalid start action status: {self.status!r}")
        if type(self.revision) is not int or self.revision < 0:
            raise ValueError("action revision must be a non-negative integer")
        if type(self.created_at) is not str or not self.created_at:
            raise TypeError("action created_at must be a non-empty string")
        if type(self.updated_at) is not str or not self.updated_at:
            raise TypeError("action updated_at must be a non-empty string")

    def to_data(self) -> dict[str, object]:
        """Return the YAML-serializable mapping persisted for this action."""
        return {
            "schema": _ACTION_SCHEMA,
            "start_action_id": self.start_action_id,
            "preparation_id": self.preparation_id,
            "preparation_revision": self.preparation_revision,
            "request_id": self.request_id,
            "claimed_stage_ids": list(self.claimed_stage_ids),
            "worker_assignments": [assignment.to_data() for assignment in self.worker_assignments],
            "status": self.status,
            "revision": self.revision,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_data(cls, data: Mapping[str, object]) -> StartActionView:
        """Rebuild one StartActionView from its stored mapping, validating shape."""
        if not isinstance(data, Mapping):
            raise TypeError("action data must be a mapping")
        if data.get("schema") != _ACTION_SCHEMA:
            raise ValueError("action data has an unknown schema")
        try:
            raw_stages = data.get("claimed_stage_ids", ())
            if not isinstance(raw_stages, (list, tuple)):
                raise ValueError("malformed local start action data")
            raw_assignments = data.get("worker_assignments", ())
            if not isinstance(raw_assignments, (list, tuple)):
                raise ValueError("malformed local start action data")
            return cls(
                start_action_id=cast(str, data.get("start_action_id")),
                preparation_id=cast(str, data.get("preparation_id")),
                preparation_revision=cast(int, data.get("preparation_revision")),
                request_id=cast(str, data.get("request_id")),
                claimed_stage_ids=_string_tuple(raw_stages),
                worker_assignments=tuple(
                    WorkerAssignment.from_data(assignment) for assignment in raw_assignments
                ),
                status=cast(StartActionStatus, data.get("status")),
                revision=cast(int, data.get("revision")),
                created_at=cast(str, data.get("created_at")),
                updated_at=cast(str, data.get("updated_at")),
            )
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            raise ValueError("malformed local start action data") from None


@dataclass(frozen=True)
class InspectionView:
    """The read-only preparation view with per-stage gap classification."""

    preparation_id: str
    plan_id: str
    status: PreparationStatus
    issues: tuple[InspectionIssue, ...]
    mock_bindings: Mapping[tuple[str, str], MockBindingInfo]

    def __post_init__(self) -> None:
        if type(self.preparation_id) is not str or not self.preparation_id:
            raise TypeError("inspection preparation_id must be a non-empty string")
        if type(self.plan_id) is not str or not self.plan_id:
            raise TypeError("inspection plan_id must be a non-empty string")
        if type(self.status) is not str or self.status not in PREPARATION_STATUSES:
            raise ValueError(f"invalid inspection status: {self.status!r}")
        if type(self.issues) is not tuple or any(
            type(issue) is not InspectionIssue for issue in self.issues
        ):
            raise TypeError("inspection issues must be a tuple of InspectionIssue")
        if not isinstance(self.mock_bindings, Mapping):
            raise TypeError("inspection mock_bindings must be a mapping")


__all__ = [
    "CLASSIFICATIONS",
    "CorruptExtremePreparationError",
    "DEPENDENCY_INPUT_SOURCES",
    "DependencyInput",
    "DependencyInputSource",
    "ExtremePreparationError",
    "InspectionClassification",
    "InspectionIssue",
    "InspectionView",
    "ISSUE_KINDS",
    "IssueKind",
    "MockArtifact",
    "MockBindingInfo",
    "PREPARATION_STATUSES",
    "PreparationIssue",
    "PreparationStatus",
    "PreparationView",
    "START_ACTION_ACTIVE_STATUSES",
    "START_ACTION_STATUSES",
    "START_ACTION_TERMINAL_STATUSES",
    "StartActionStatus",
    "StartActionView",
    "TERMINAL_STATUSES",
    "WorkerAssignment",
]
