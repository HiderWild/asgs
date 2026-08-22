"""Registry-independent MCP transaction evidence inspection."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from dataclasses import dataclass
import math
from pathlib import Path, PurePosixPath
import stat
from types import MappingProxyType
from typing import Literal, TypeAlias, cast

import yaml  # type: ignore[import-untyped]

from asgs.core_records.models import is_core_record_type
from asgs.commands.models import (
    CreateRecordCommand,
    DeleteRecordCommand,
    RecordCommandValue,
    UpdateRecordCommand,
)
from asgs.paths import normalize_repo_path
from asgs.project import ProjectContext
from asgs.records.path_policy import canonical_record_repo_path
from asgs.records.meta import parse_record_metadata, thaw_json
from asgs.transactions.hashing import blob_hash
from asgs.transactions.journal import (
    JournalEntry,
    JournalState,
    TransactionJournal,
    _load_durable_yaml,
    _read_journal_payload,
    _validated_hash,
    _validated_transaction_id,
)
from asgs.transactions.mcp_models import (
    DurablePlan,
    McpTransactionPlanV2,
    McpTransactionPlanV3,
)
from asgs.transactions.models import FileMutation, TransactionPlan
from asgs.transactions.preflight import DurableArtifactGroup, validate_artifact_group


_MISSING = object()


def _freeze_historical_json(value: object, active_ids: set[int] | None = None) -> object:
    """Return an immutable copy with the records layer's finite JSON semantics."""
    if type(value) in (type(None), bool, int, str):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("historical record numbers must be finite")
        return value
    if not isinstance(value, Mapping) and type(value) not in (list, tuple):
        raise TypeError("historical record values must be JSON-compatible")

    if active_ids is None:
        active_ids = set()
    value_id = id(value)
    if value_id in active_ids:
        raise ValueError("historical record values must be acyclic")
    active_ids.add(value_id)
    try:
        if isinstance(value, Mapping):
            copied: dict[str, object] = {}
            for key, item in value.items():
                if type(key) is not str:
                    raise TypeError("historical record mapping keys must be strings")
                copied[key] = _freeze_historical_json(item, active_ids)
            return MappingProxyType(copied)
        sequence = cast(list[object] | tuple[object, ...], value)
        return tuple(_freeze_historical_json(item, active_ids) for item in sequence)
    finally:
        active_ids.remove(value_id)


def _frozen_historical_mapping(value: Mapping[str, object]) -> Mapping[str, object]:
    """Copy through the records' JSON validator before freezing nested values."""
    copied = thaw_json(value)
    if type(copied) is not dict:  # pragma: no cover - guarded by the annotation and caller.
        raise TypeError("historical record data must be a mapping")
    frozen = _freeze_historical_json(copied)
    if not isinstance(frozen, Mapping):  # pragma: no cover - mapping input remains a mapping.
        raise TypeError("historical record data must remain a mapping")
    return frozen


@dataclass(frozen=True)
class DurableRecord:
    """An immutable historical card, independent of the current registry."""

    record_id: str
    record_type: str
    revision: int
    state: Literal["present", "deleted"]
    data: Mapping[str, object]

    def __post_init__(self) -> None:
        if any(type(value) is not str or not value for value in (self.record_id, self.record_type)):
            raise TypeError("durable record id and type must be non-empty strings")
        if type(self.revision) is not int or self.revision < 0:
            raise TypeError("durable record revision must be a non-negative integer")
        if self.state not in {"present", "deleted"}:
            raise ValueError("durable record state must be present or deleted")
        if not isinstance(self.data, Mapping) or any(type(key) is not str for key in self.data):
            raise TypeError("durable record data must be a string-keyed mapping")

        frozen_data = _frozen_historical_mapping(self.data)
        if frozen_data.get("id") != self.record_id or type(frozen_data.get("id")) is not str:
            raise ValueError("durable record data id must match record_id")
        if frozen_data.get("type") != self.record_type or type(frozen_data.get("type")) is not str:
            raise ValueError("durable record data type must match record_type")
        metadata = parse_record_metadata(frozen_data).meta
        expected_revision = 0 if metadata is None else metadata.revision
        if self.revision != expected_revision:
            raise ValueError("durable record revision must match its historical metadata")
        object.__setattr__(self, "data", frozen_data)


@dataclass(frozen=True)
class McpDurableEvidence:
    """The durable reply content for an exact committed MCP transaction."""

    transaction_id: str
    transaction_hash: str
    record: DurableRecord

    def __post_init__(self) -> None:
        _validated_transaction_id(self.transaction_id, require_mcp_id=True)
        _validated_hash(self.transaction_hash, "transaction_hash")
        if type(self.record) is not DurableRecord:
            raise TypeError("evidence record must be a DurableRecord")


@dataclass(frozen=True)
class EvidenceAbsent:
    """No authoritative requested transaction artifacts were discovered."""

    kind: Literal["absent"] = "absent"


@dataclass(frozen=True)
class EvidenceCommittedMatch:
    """The requested transaction has matching committed MCP evidence."""

    evidence: McpDurableEvidence
    kind: Literal["committed_match"] = "committed_match"

    def __post_init__(self) -> None:
        if type(self.evidence) is not McpDurableEvidence:
            raise TypeError("committed evidence must be McpDurableEvidence")


@dataclass(frozen=True)
class EvidenceRequestReused:
    """The requested identity is occupied by a different valid request."""

    transaction_id: str
    kind: Literal["request_reused"] = "request_reused"

    def __post_init__(self) -> None:
        _validated_transaction_id(self.transaction_id, require_mcp_id=True)


@dataclass(frozen=True)
class EvidenceRecoveryRequired:
    """Requested durable evidence exists but cannot safely be consumed."""

    transaction_id: str
    kind: Literal["recovery_required"] = "recovery_required"

    def __post_init__(self) -> None:
        _validated_transaction_id(self.transaction_id, require_mcp_id=True)


EvidenceInspection: TypeAlias = (
    EvidenceAbsent | EvidenceCommittedMatch | EvidenceRequestReused | EvidenceRecoveryRequired
)


def _validated_historical_repo_path(repo_path: str) -> str:
    if type(repo_path) is not str or not repo_path:
        raise ValueError("historical record path must be a non-empty string")
    try:
        normalized = normalize_repo_path(repo_path)
    except Exception as error:
        raise ValueError("historical record path must be portable") from error
    if normalized != repo_path:
        raise ValueError("historical record path must be canonical")
    return repo_path


def decode_historical_record(
    raw_bytes: bytes,
    repo_path: str,
    *,
    state: Literal["present", "deleted"] = "present",
) -> DurableRecord:
    """Decode one historical card without consulting the current registry."""
    if type(raw_bytes) is not bytes:
        raise TypeError("historical record bytes must be bytes")
    _validated_historical_repo_path(repo_path)
    if state not in {"present", "deleted"}:
        raise ValueError("historical record state must be present or deleted")
    try:
        document = _load_durable_yaml(raw_bytes.decode("utf-8"))
        if type(document) is not dict or any(type(key) is not str for key in document):
            raise ValueError("historical record document must be a string-keyed mapping")
        record_id = document.get("id")
        record_type = document.get("type")
        if type(record_id) is not str or not record_id:
            raise ValueError("historical record id must be a non-empty string")
        if type(record_type) is not str or not record_type:
            raise ValueError("historical record type must be a non-empty string")
        metadata = parse_record_metadata(document).meta
        revision = 0 if metadata is None else metadata.revision
        return DurableRecord(record_id, record_type, revision, state, document)
    except (binascii.Error, UnicodeError, TypeError, ValueError, yaml.YAMLError):
        raise ValueError("invalid historical record") from None


@dataclass(frozen=True)
class _RequestedArtifacts:
    """A fresh, validated snapshot of only the requested durable artifacts."""

    context: ProjectContext
    group: DurableArtifactGroup
    transaction_id: str
    entry: JournalEntry
    recovery_payload: bytes | None

    @property
    def state(self) -> JournalState:
        return self.entry.state

    @property
    def plan(self) -> DurablePlan:
        return self.entry.plan

    @property
    def transaction_hash(self) -> str | None:
        return self.entry.transaction_hash


def _expected_artifact_paths(context: ProjectContext, transaction_id: str) -> dict[str, Path]:
    state_root = context.state_root
    return {
        "journal": state_root / "tmp" / "transactions" / f"{transaction_id}.yaml",
        "attestation": state_root / "transactions" / "attestations" / f"{transaction_id}.yaml",
        "recovery": state_root / "transactions" / "recovery" / f"{transaction_id}.yaml",
        "commit": state_root / "transactions" / "commits" / f"{transaction_id}.yaml",
    }


def _is_regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def _validate_requested_group(
    context: ProjectContext, group: DurableArtifactGroup, transaction_id: str
) -> None:
    """Require a constructed group to exactly describe its direct durable files."""
    if type(context) is not ProjectContext or type(group) is not DurableArtifactGroup:
        raise TypeError("requested evidence must use project context and artifact group DTOs")
    _validated_transaction_id(transaction_id, require_mcp_id=True)
    if group.transaction_id != transaction_id:
        raise ValueError("requested artifact group transaction_id does not match")

    expected = _expected_artifact_paths(context, transaction_id)
    for name, expected_path in expected.items():
        actual_path = getattr(group, name)
        if actual_path is None:
            if expected_path.exists() or expected_path.is_symlink():
                raise ValueError("requested artifact group omits a durable artifact")
            continue
        if not isinstance(actual_path, Path) or actual_path != expected_path:
            raise ValueError("requested artifact group path is not exact")
        if not _is_regular_file(actual_path):
            raise ValueError("requested durable artifact is not a regular file")

    validate_artifact_group(group)


def read_requested_artifacts(
    context: ProjectContext, group: DurableArtifactGroup, transaction_id: str
) -> _RequestedArtifacts:
    """Read one requested group without journal fallback or filesystem mutation."""
    _validate_requested_group(context, group, transaction_id)
    if group.commit is None:
        if group.journal is None:
            raise ValueError("uncommitted requested artifacts require a journal")
        entry, _ = _read_journal_payload(group.journal, transaction_id)
        return _RequestedArtifacts(context, group, transaction_id, entry, None)

    if group.recovery is None:
        raise ValueError("committed requested artifacts require recovery payload")
    recovery_entry, recovery_payload = _read_journal_payload(group.recovery, transaction_id)
    if recovery_entry.state is not JournalState.PREPARED:
        raise ValueError("committed recovery payload must remain PREPARED")
    marker = TransactionJournal(context.state_root)._load_marker(group.commit)
    return _RequestedArtifacts(
        context,
        group,
        transaction_id,
        JournalEntry(JournalState.COMMITTED, recovery_entry.plan, marker["transaction_hash"]),
        recovery_payload,
    )


def _exact_component(value: str, field: str) -> str:
    if type(value) is not str or not value:
        raise ValueError(f"command {field} must be a non-empty string")
    try:
        normalized = normalize_repo_path(value)
    except Exception as error:
        raise ValueError(f"command {field} must be portable") from error
    if normalized != value or len(PurePosixPath(value).parts) != 1:
        raise ValueError(f"command {field} must be one canonical path component")
    return value


def _expected_record_repo_path(context: ProjectContext, command: RecordCommandValue) -> str:
    """Return the raw-type path written by the generic writer for ``command``."""
    try:
        state_root = context.state_root.relative_to(context.root).as_posix()
    except ValueError as error:
        raise ValueError("project state root must be within project root") from error
    state_root = _validated_historical_repo_path(state_root)
    record_type = _exact_component(command.record_type, "record_type")
    record_id = _exact_component(command.record_id, "record_id")
    return f"{state_root}/records/{record_type}/{record_id}.yaml"


def _expected_replay_paths(
    context: ProjectContext,
    command: RecordCommandValue,
    record: DurableRecord,
) -> tuple[str, ...]:
    """Accept both known spellings of a core-named create's repository path.

    Mirrors the bundle replay's unmarked-history rule: v1 evidence predating
    the durable create-path provenance marker can have been written by either
    the then-generic writer (raw-type directory) or the strict-core writer
    (canonical directory).  Never infer an arbitrary path from mutable
    Registry state.
    """
    generic_path = _expected_record_repo_path(context, command)
    if type(command) is not CreateRecordCommand or not is_core_record_type(command.record_type):
        return (generic_path,)
    metadata = parse_record_metadata(record.data).meta
    if metadata is None or metadata.schema_version != f"asgs-record/{command.record_type}/v1":
        return (generic_path,)
    try:
        state_root = context.state_root.relative_to(context.root).as_posix()
    except ValueError as error:
        raise ValueError("project state root must be within project root") from error
    try:
        canonical_path = canonical_record_repo_path(
            state_root,
            command.record_type,
            command.record_id,
            command.fields,
        )
    except (KeyError, TypeError, ValueError):
        return (generic_path,)
    return (generic_path, canonical_path)


def _recovery_mutation(recovery_payload: bytes, transaction_id: str) -> FileMutation:
    """Preserve raw wire cardinality before Pydantic's durable DTO conversion."""
    document = _load_durable_yaml(recovery_payload.decode("utf-8"))
    if type(document) is not dict:
        raise ValueError("recovery payload must be a mapping")
    if document.get("schema") != "asgs-transaction-journal/v1":
        raise ValueError("recovery payload schema is invalid")
    if document.get("transaction_id") != transaction_id:
        raise ValueError("recovery payload transaction_id does not match")
    if document.get("state") != JournalState.PREPARED.value:
        raise ValueError("recovery payload state is invalid")
    plan = document.get("plan")
    if type(plan) is not dict or plan.get("schema") != "asgs-transaction-plan/v2":
        raise ValueError("recovery payload plan must be v2")
    if plan.get("transaction_id") != transaction_id:
        raise ValueError("recovery payload plan transaction_id does not match")
    mutations = plan.get("mutations")
    if type(mutations) is not list or len(mutations) != 1 or type(mutations[0]) is not dict:
        raise ValueError("MCP durable evidence requires exactly one mutation")
    return FileMutation.model_validate(mutations[0])


def _selected_record_bytes(
    command: RecordCommandValue, mutation: FileMutation
) -> tuple[bytes, Literal["present", "deleted"]]:
    """Select historical bytes only from the side prescribed by the command kind."""
    encoded: str | None
    expected_hash: str | None
    state: Literal["present", "deleted"]
    if type(command) is CreateRecordCommand:
        if mutation.before_bytes_b64 is not None or mutation.before_blob_hash is not None:
            raise ValueError("create evidence must not contain a before state")
        encoded, expected_hash, state = (
            mutation.after_bytes_b64,
            mutation.after_blob_hash,
            "present",
        )
    elif type(command) is UpdateRecordCommand:
        if (
            mutation.before_bytes_b64 is None
            or mutation.before_blob_hash is None
            or mutation.after_bytes_b64 is None
            or mutation.after_blob_hash is None
        ):
            raise ValueError("update evidence requires both before and after states")
        encoded, expected_hash, state = (
            mutation.after_bytes_b64,
            mutation.after_blob_hash,
            "present",
        )
    elif type(command) is DeleteRecordCommand:
        if mutation.after_bytes_b64 is not None or mutation.after_blob_hash is not None:
            raise ValueError("delete evidence must not contain an after state")
        encoded, expected_hash, state = (
            mutation.before_bytes_b64,
            mutation.before_blob_hash,
            "deleted",
        )
    else:
        raise TypeError("command must be a concrete record command")

    if encoded is None or expected_hash is None:
        raise ValueError("selected record evidence side is incomplete")
    try:
        selected = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (UnicodeError, binascii.Error, ValueError) as error:
        raise ValueError("selected record evidence base64 is invalid") from error
    if blob_hash(selected) != expected_hash:
        raise ValueError("selected record evidence blob hash does not match")
    return selected, state


def _validate_command_revision_metadata(
    command: RecordCommandValue, record: DurableRecord, transaction_id: str
) -> None:
    """Bind replay history to the exact record-command revision semantics."""
    metadata = parse_record_metadata(record.data).meta
    if type(command) is CreateRecordCommand:
        if record.revision != 1 or metadata is None or metadata.last_transaction != transaction_id:
            raise ValueError("create evidence requires revision one owned by its transaction")
        return
    if type(command) is UpdateRecordCommand:
        if (
            record.revision != command.expected_revision + 1
            or metadata is None
            or metadata.last_transaction != transaction_id
        ):
            raise ValueError("update evidence requires its incremented transaction revision")
        return
    if type(command) is DeleteRecordCommand:
        if record.revision != command.expected_revision:
            raise ValueError("delete evidence must preserve the expected before revision")
        return
    raise TypeError("command must be a concrete record command")


def validate_committed_mcp_evidence(
    observed: _RequestedArtifacts, command: RecordCommandValue, transaction_id: str
) -> McpDurableEvidence:
    """Re-read and validate committed requested evidence before returning history."""
    if type(observed) is not _RequestedArtifacts:
        raise TypeError("observed evidence must originate from requested artifact reader")
    _validated_transaction_id(transaction_id, require_mcp_id=True)
    if observed.transaction_id != transaction_id:
        raise ValueError("observed transaction_id does not match")

    fresh = read_requested_artifacts(observed.context, observed.group, transaction_id)
    if fresh.state is not JournalState.COMMITTED:
        raise ValueError("evidence is not committed")
    fresh_plan = fresh.plan
    if type(fresh_plan) is not McpTransactionPlanV2:
        raise ValueError("committed evidence plan must be v2")
    if fresh_plan.transaction_id != transaction_id:
        raise ValueError("committed plan transaction_id does not match")
    if fresh.recovery_payload is None or fresh.transaction_hash is None:
        raise ValueError("committed evidence is incomplete")

    mutation = _recovery_mutation(fresh.recovery_payload, transaction_id)
    if fresh_plan.mutations != (mutation,):
        raise ValueError("recovery mutation does not match the validated plan")
    selected_bytes, state = _selected_record_bytes(command, mutation)
    record = decode_historical_record(selected_bytes, mutation.repo_path, state=state)
    if mutation.repo_path not in _expected_replay_paths(fresh.context, command, record):
        raise ValueError("committed mutation path does not match command")
    if record.record_id != command.record_id or record.record_type != command.record_type:
        raise ValueError("historical record identity does not match command")
    _validate_command_revision_metadata(command, record, transaction_id)
    return McpDurableEvidence(transaction_id, fresh.transaction_hash, record)


def inspect_mcp_transaction_evidence(
    context: ProjectContext,
    group: DurableArtifactGroup | None,
    command: RecordCommandValue,
    transaction_id: str,
    request_fingerprint: str,
) -> EvidenceInspection:
    """Return exactly one closed decision for the requested durable identity."""
    if group is None:
        return EvidenceAbsent()
    try:
        observed = read_requested_artifacts(context, group, transaction_id)
    except (OSError, RuntimeError, TypeError, UnicodeError, ValueError, yaml.YAMLError):
        return EvidenceRecoveryRequired(transaction_id)
    plan = observed.plan
    if type(plan) in {TransactionPlan, McpTransactionPlanV3}:
        return EvidenceRequestReused(transaction_id)
    if observed.state is not JournalState.COMMITTED:
        return EvidenceRecoveryRequired(transaction_id)
    if type(plan) is not McpTransactionPlanV2:
        return EvidenceRecoveryRequired(transaction_id)
    if plan.context.request_fingerprint != request_fingerprint:
        return EvidenceRequestReused(transaction_id)
    try:
        evidence = validate_committed_mcp_evidence(observed, command, transaction_id)
    except (OSError, RuntimeError, TypeError, UnicodeError, ValueError, yaml.YAMLError):
        return EvidenceRecoveryRequired(transaction_id)
    return EvidenceCommittedMatch(evidence)


__all__ = [
    "DurableRecord",
    "EvidenceAbsent",
    "EvidenceCommittedMatch",
    "EvidenceInspection",
    "EvidenceRecoveryRequired",
    "EvidenceRequestReused",
    "McpDurableEvidence",
    "decode_historical_record",
    "inspect_mcp_transaction_evidence",
    "read_requested_artifacts",
    "validate_committed_mcp_evidence",
]
