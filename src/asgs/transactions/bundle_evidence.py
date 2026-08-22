"""Registry-independent evidence inspection for MCP record bundles."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal, TypeAlias
from uuid import UUID

import yaml  # type: ignore[import-untyped]

from asgs.commands.bundle import fingerprint_record_bundle
from asgs.commands.models import (
    AppendOperation,
    CreateRecordCommand,
    DeleteRecordCommand,
    RecordBundleCommand,
    RecordCommandValue,
    RemoveOperation,
    ReplaceOperation,
    SetOperation,
    UnsetOperation,
    UpdateRecordCommand,
)
from asgs.commands.operations import first_strict_json_index, strict_json_equal
from asgs.core_records.models import is_core_record_type
from asgs.project import ProjectContext
from asgs.records.path_policy import canonical_record_repo_path
from asgs.records.meta import MetadataState, parse_record_metadata, thaw_json
from asgs.transactions.evidence import (
    DurableRecord,
    EvidenceAbsent,
    EvidenceRecoveryRequired,
    EvidenceRequestReused,
    _RequestedArtifacts,
    _expected_record_repo_path,
    _selected_record_bytes,
    _validate_command_revision_metadata,
    _validated_historical_repo_path,
    decode_historical_record,
    read_requested_artifacts,
)
from asgs.transactions.journal import (
    JournalState,
    _load_durable_yaml,
    _validated_hash,
    _validated_transaction_id,
)
from asgs.transactions.mcp_models import McpTransactionPlanV3
from asgs.transactions.models import FileMutation
from asgs.transactions.preflight import DurableArtifactGroup


_PROTECTED_FIELDS = frozenset({"id", "type", "_meta"})


def _rebuild_bundle_command(command: RecordBundleCommand) -> RecordBundleCommand:
    """Re-run nested Pydantic validation after unsafe model copy/construct calls."""
    if type(command) is not RecordBundleCommand:
        raise TypeError("command must be an exact RecordBundleCommand")
    return RecordBundleCommand.model_validate(command.model_dump(mode="python", warnings=False))


@dataclass(frozen=True)
class DurableRecordChange:
    """One ordered historical bundle outcome without a fabricated delete record."""

    operation: Literal["create", "update", "delete"]
    record_id: str
    record_type: str
    revision: int
    state: Literal["present", "deleted"]
    after_record: DurableRecord | None

    def __post_init__(self) -> None:
        if type(self.operation) is not str or self.operation not in {
            "create",
            "update",
            "delete",
        }:
            raise ValueError("record change operation must be create, update, or delete")
        if any(type(value) is not str or not value for value in (self.record_id, self.record_type)):
            raise TypeError("record change identity must use non-empty strings")
        if type(self.revision) is not int or self.revision < 0:
            raise TypeError("record change revision must be a non-negative integer")
        if self.operation == "delete":
            if (
                type(self.state) is not str
                or self.state != "deleted"
                or self.after_record is not None
            ):
                raise ValueError("delete changes require deleted state without an after record")
            return
        if self.operation == "create" and self.revision != 1:
            raise ValueError("create changes require revision one")
        if (
            type(self.state) is not str
            or self.state != "present"
            or type(self.after_record) is not DurableRecord
        ):
            raise ValueError("create and update changes require a present after record")
        after = self.after_record
        if (
            after.record_id != self.record_id
            or after.record_type != self.record_type
            or after.revision != self.revision
            or after.state != "present"
        ):
            raise ValueError("record change fields must match its historical after record")


@dataclass(frozen=True)
class McpBundleDurableEvidence:
    """The durable reply content for one exact committed MCP bundle."""

    transaction_id: str
    transaction_hash: str
    changes: tuple[DurableRecordChange, ...]

    def __post_init__(self) -> None:
        _validated_transaction_id(self.transaction_id, require_mcp_id=True)
        _validated_hash(self.transaction_hash, "transaction_hash")
        if type(self.changes) is not tuple or not 1 <= len(self.changes) <= 64:
            raise TypeError("bundle evidence changes must be a tuple of one to sixty-four items")
        if any(type(change) is not DurableRecordChange for change in self.changes):
            raise TypeError("bundle evidence changes must be exact DurableRecordChange values")


@dataclass(frozen=True)
class BundleEvidenceCommittedMatch:
    """The requested bundle has matching committed durable evidence."""

    evidence: McpBundleDurableEvidence
    kind: Literal["committed_match"] = "committed_match"

    def __post_init__(self) -> None:
        if type(self.evidence) is not McpBundleDurableEvidence:
            raise TypeError("committed bundle evidence must be McpBundleDurableEvidence")


BundleEvidenceInspection: TypeAlias = (
    EvidenceAbsent | BundleEvidenceCommittedMatch | EvidenceRequestReused | EvidenceRecoveryRequired
)
SemanticBundleHistoricalMatcher: TypeAlias = Callable[[McpTransactionPlanV3], RecordBundleCommand]


def _recovery_bundle_mutations(
    recovery_payload: bytes, transaction_id: str
) -> tuple[FileMutation, ...]:
    """Decode the raw v3 recovery list without changing its order or cardinality."""
    document = _load_durable_yaml(recovery_payload.decode("utf-8"))
    if type(document) is not dict:
        raise ValueError("bundle recovery payload must be a mapping")
    if document.get("schema") != "asgs-transaction-journal/v1":
        raise ValueError("bundle recovery payload schema is invalid")
    if document.get("transaction_id") != transaction_id:
        raise ValueError("bundle recovery payload transaction_id does not match")
    if document.get("state") != JournalState.PREPARED.value:
        raise ValueError("bundle recovery payload state is invalid")
    plan = document.get("plan")
    if type(plan) is not dict or plan.get("schema") != "asgs-transaction-plan/v3":
        raise ValueError("bundle recovery payload plan must be v3")
    if plan.get("transaction_id") != transaction_id:
        raise ValueError("bundle recovery payload plan transaction_id does not match")
    mutations = plan.get("mutations")
    if (
        type(mutations) is not list
        or not 1 <= len(mutations) <= 64
        or any(type(mutation) is not dict for mutation in mutations)
    ):
        raise ValueError("MCP bundle evidence requires one to sixty-four mutations")
    return tuple(FileMutation.model_validate(mutation) for mutation in mutations)


def _records_root(context: ProjectContext) -> PurePosixPath:
    try:
        relative = (context.state_root / "records").relative_to(context.root).as_posix()
    except ValueError as error:
        raise ValueError("project state root must be within project root") from error
    return PurePosixPath(_validated_historical_repo_path(relative))


def _validate_bundle_record_path(
    context: ProjectContext,
    command: RecordCommandValue,
    mutation: FileMutation,
) -> None:
    """Validate new canonical paths and legacy existing paths without a Registry lookup."""
    if type(command) is CreateRecordCommand:
        return

    path = PurePosixPath(_validated_historical_repo_path(mutation.repo_path))
    root = _records_root(context)
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise ValueError("committed bundle mutation path is outside records") from None
    if not relative.parts or path.suffix != ".yaml" or "archive" in relative.parts[:-1]:
        raise ValueError("committed bundle mutation path is not visible to the record loader")


def _expected_create_repo_paths(
    context: ProjectContext,
    command: CreateRecordCommand,
    record: DurableRecord,
    create_path_policy: Literal["generic", "strict_core"] | None,
) -> tuple[str, ...]:
    """Verify a create path using its authenticated write-time policy marker.

    New v3 plans bind one exact policy in durable history.  Older v3 evidence
    predates that marker: a core-named record with the historical v1 marker
    can therefore have been written by either the then-generic writer or the
    early strict-core writer.  Accept only those two exact known paths; never
    infer an arbitrary path from mutable Registry state.
    """
    if create_path_policy == "strict_core":
        if not is_core_record_type(command.record_type):
            raise ValueError("strict core create policy requires a core record type")
        try:
            state_root = context.state_root.relative_to(context.root).as_posix()
        except ValueError as error:
            raise ValueError("project state root must be within project root") from error
        return (
            canonical_record_repo_path(
                state_root,
                command.record_type,
                command.record_id,
                record.data,
            ),
        )
    if create_path_policy == "generic":
        return (_expected_record_repo_path(context, command),)

    generic_path = _expected_record_repo_path(context, command)
    parsed = parse_record_metadata(record.data)
    metadata = parsed.meta
    if (
        metadata is not None
        and is_core_record_type(command.record_type)
        and metadata.schema_version == f"asgs-record/{command.record_type}/v1"
    ):
        try:
            state_root = context.state_root.relative_to(context.root).as_posix()
        except ValueError as error:
            raise ValueError("project state root must be within project root") from error
        canonical_path = canonical_record_repo_path(
            state_root,
            command.record_type,
            command.record_id,
            record.data,
        )
        return (generic_path, canonical_path)
    return (generic_path,)


def _plan_matches_bundle_request(
    plan: McpTransactionPlanV3,
    command: RecordBundleCommand,
    request_fingerprint: str,
) -> bool:
    return (
        plan.context.request_id == command.request_id
        and plan.context.workspace_id == str(command.workspace_id)
        and plan.context.command_name == command.command_name
        and plan.context.request_fingerprint == request_fingerprint
    )


def _validate_update_before_record(
    command: UpdateRecordCommand,
    mutation: FileMutation,
    transaction_id: str,
) -> DurableRecord:
    encoded = mutation.before_bytes_b64
    if encoded is None or mutation.before_blob_hash is None:
        raise ValueError("update evidence requires a complete before state")
    try:
        raw_bytes = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (UnicodeError, binascii.Error, ValueError) as error:
        raise ValueError("update before evidence base64 is invalid") from error
    before = decode_historical_record(raw_bytes, mutation.repo_path, state="present")
    if before.record_id != command.record_id or before.record_type != command.record_type:
        raise ValueError("historical update before identity does not match command")
    if before.revision != command.expected_revision:
        raise ValueError("historical update before revision does not match command")
    _validate_existing_before_metadata(before, transaction_id)
    return before


def _validate_existing_before_metadata(
    before: DurableRecord,
    transaction_id: str,
) -> None:
    parsed = parse_record_metadata(before.data)
    if parsed.state is MetadataState.LEGACY_INCOMPLETE:
        raise ValueError("historical before state cannot be legacy-incomplete")
    metadata = parsed.meta
    if metadata is not None and metadata.last_transaction == transaction_id:
        raise ValueError("historical before state cannot be owned by its transaction")


def _thawed_mapping(value: Mapping[str, object]) -> dict[str, object]:
    copied = thaw_json(value)
    if type(copied) is not dict:  # pragma: no cover - mapping input remains a mapping.
        raise TypeError("historical record data must remain a mapping")
    return copied


def _record_body(record: DurableRecord) -> dict[str, object]:
    body = _thawed_mapping(record.data)
    body.pop("_meta", None)
    return body


def _validate_create_effect(
    command: CreateRecordCommand,
    after: DurableRecord,
) -> None:
    fields = thaw_json(command.fields)
    if type(fields) is not dict:  # pragma: no cover - command validation guarantees a mapping.
        raise TypeError("create command fields must remain a mapping")
    expected_body: dict[str, object] = {
        "id": command.record_id,
        "type": command.record_type,
        **fields,
    }
    if not strict_json_equal(expected_body, _record_body(after)):
        raise ValueError("historical create after state does not match command fields")

    parsed = parse_record_metadata(after.data)
    if parsed.meta is None:  # pragma: no cover - revision validation requires metadata first.
        raise ValueError("historical create after state requires metadata")
    metadata = _thawed_mapping(parsed.meta.model_dump(mode="python"))
    allowed_fields = {
        frozenset({"revision", "last_transaction"}),
        frozenset({"revision", "last_transaction", "schema_version"}),
    }
    if frozenset(metadata) not in allowed_fields:
        raise ValueError("historical create metadata was not produced by the writer")


def _apply_historical_update_operations(
    before: DurableRecord,
    command: UpdateRecordCommand,
) -> dict[str, object]:
    current = _record_body(before)
    for operation in command.operations:
        field = operation.field
        if field in _PROTECTED_FIELDS:
            raise ValueError("historical update command targets a protected field")
        if type(operation) is SetOperation:
            current[field] = thaw_json(operation.value)
        elif type(operation) is ReplaceOperation:
            if field not in current:
                raise ValueError("historical replace target does not exist")
            current[field] = thaw_json(operation.value)
        elif type(operation) is UnsetOperation:
            if field not in current:
                raise ValueError("historical unset target does not exist")
            del current[field]
        elif type(operation) is AppendOperation:
            existing = current.get(field)
            if type(existing) is not list:
                raise ValueError("historical append target is not a list")
            existing.append(thaw_json(operation.value))
        elif type(operation) is RemoveOperation:
            existing = current.get(field)
            if type(existing) is not list:
                raise ValueError("historical remove target is not a list")
            value = thaw_json(operation.value)
            index = first_strict_json_index(existing, value)
            if index is None:
                raise ValueError("historical remove item does not exist")
            del existing[index]
        else:
            raise TypeError("historical update requires declared operation models")
    return current


def _validate_update_effect(
    command: UpdateRecordCommand,
    before: DurableRecord,
    after: DurableRecord,
    transaction_id: str,
) -> None:
    expected_body = _apply_historical_update_operations(before, command)
    if not strict_json_equal(expected_body, _record_body(after)):
        raise ValueError("historical update after state does not match command operations")

    before_parsed = parse_record_metadata(before.data)
    after_parsed = parse_record_metadata(after.data)
    if after_parsed.meta is None:  # pragma: no cover - revision validation requires metadata.
        raise ValueError("historical update after state requires metadata")
    if before_parsed.meta is None:
        expected_metadata: dict[str, object] = {
            "revision": command.expected_revision + 1,
            "last_transaction": transaction_id,
        }
    else:
        expected_metadata = _thawed_mapping(before_parsed.meta.model_dump(mode="python"))
        expected_metadata["revision"] = command.expected_revision + 1
        expected_metadata["last_transaction"] = transaction_id
    actual_metadata = _thawed_mapping(after_parsed.meta.model_dump(mode="python"))
    if not strict_json_equal(expected_metadata, actual_metadata):
        raise ValueError("historical update metadata was not produced by the writer")


def _require_unique_command_record_ids(command: RecordBundleCommand) -> None:
    record_ids = tuple(inner.record_id for inner in command.commands)
    if len(set(record_ids)) != len(record_ids):
        raise ValueError("committed bundle commands contain duplicate record IDs")


def _change_from_historical_record(
    command: RecordCommandValue,
    mutation: FileMutation,
    record: DurableRecord,
) -> DurableRecordChange:
    if command.operation == "delete":
        return DurableRecordChange(
            "delete",
            record.record_id,
            record.record_type,
            record.revision,
            "deleted",
            None,
        )
    return DurableRecordChange(
        command.operation,
        record.record_id,
        record.record_type,
        record.revision,
        "present",
        record,
    )


def durable_change_from_intent_data(
    operation: Literal["create", "update", "delete"],
    record_id: str,
    record_type: str,
    revision: int,
    state: Literal["present", "deleted"],
    data: Mapping[str, object],
) -> DurableRecordChange:
    """Build the new-commit reply through the same historical record contract."""
    record = DurableRecord(record_id, record_type, revision, state, data)
    if operation == "delete":
        return DurableRecordChange(operation, record_id, record_type, revision, state, None)
    return DurableRecordChange(operation, record_id, record_type, revision, state, record)


def validate_committed_mcp_bundle_evidence(
    observed: _RequestedArtifacts,
    command: RecordBundleCommand,
    transaction_id: str,
    *,
    request_fingerprint: str | None = None,
) -> McpBundleDurableEvidence:
    """Re-read and validate one committed v3 bundle entirely from durable history."""
    if type(observed) is not _RequestedArtifacts:
        raise TypeError("observed evidence must originate from requested artifact reader")
    command = _rebuild_bundle_command(command)
    if request_fingerprint is None:
        request_fingerprint = fingerprint_record_bundle(command)
    _validated_transaction_id(transaction_id, require_mcp_id=True)
    if observed.transaction_id != transaction_id:
        raise ValueError("observed transaction_id does not match")

    fresh = read_requested_artifacts(observed.context, observed.group, transaction_id)
    if fresh.state is not JournalState.COMMITTED:
        raise ValueError("bundle evidence is not committed")
    fresh_plan = fresh.plan
    if type(fresh_plan) is not McpTransactionPlanV3:
        raise ValueError("committed bundle evidence plan must be v3")
    if fresh_plan.transaction_id != transaction_id:
        raise ValueError("committed bundle plan transaction_id does not match")
    if not _plan_matches_bundle_request(
        fresh_plan,
        command,
        request_fingerprint,
    ):
        raise ValueError("fresh committed bundle plan request identity does not match")
    if fresh.recovery_payload is None or fresh.transaction_hash is None:
        raise ValueError("committed bundle evidence is incomplete")

    mutations = _recovery_bundle_mutations(fresh.recovery_payload, transaction_id)
    if fresh_plan.mutations != mutations:
        raise ValueError("bundle recovery mutations do not match the validated plan")

    _require_unique_command_record_ids(command)
    changes: list[DurableRecordChange] = []
    for index, (inner, mutation) in enumerate(zip(command.commands, mutations, strict=True)):
        _validate_bundle_record_path(fresh.context, inner, mutation)
        before_record: DurableRecord | None = None
        if type(inner) is UpdateRecordCommand:
            before_record = _validate_update_before_record(inner, mutation, transaction_id)
        selected_bytes, state = _selected_record_bytes(inner, mutation)
        record = decode_historical_record(selected_bytes, mutation.repo_path, state=state)
        if record.record_id != inner.record_id or record.record_type != inner.record_type:
            raise ValueError("historical bundle record identity does not match command")
        if type(inner) is CreateRecordCommand:
            create_path_policy = (
                None
                if fresh_plan.create_path_policies is None
                else fresh_plan.create_path_policies[index]
            )
            if mutation.repo_path not in _expected_create_repo_paths(
                fresh.context,
                inner,
                record,
                create_path_policy,
            ):
                raise ValueError("committed bundle mutation path does not match create command")
        _validate_command_revision_metadata(inner, record, transaction_id)
        if type(inner) is CreateRecordCommand:
            _validate_create_effect(inner, record)
        elif type(inner) is UpdateRecordCommand:
            if before_record is None:  # pragma: no cover - assigned for exact update commands.
                raise ValueError("historical update requires a decoded before record")
            _validate_update_effect(inner, before_record, record, transaction_id)
        elif type(inner) is DeleteRecordCommand:
            _validate_existing_before_metadata(record, transaction_id)
        else:  # pragma: no cover - bundle command validation closes this union.
            raise TypeError("bundle command must contain concrete record commands")
        changes.append(_change_from_historical_record(inner, mutation, record))
    return McpBundleDurableEvidence(transaction_id, fresh.transaction_hash, tuple(changes))


def inspect_mcp_bundle_transaction_evidence(
    context: ProjectContext,
    group: DurableArtifactGroup | None,
    command: RecordBundleCommand,
    transaction_id: str,
    request_fingerprint: str,
) -> BundleEvidenceInspection:
    """Return one closed v3 decision with version and request checks in fixed order."""
    command = _rebuild_bundle_command(command)
    if group is None:
        return EvidenceAbsent()
    try:
        observed = read_requested_artifacts(context, group, transaction_id)
    except (OSError, RuntimeError, TypeError, UnicodeError, ValueError, yaml.YAMLError):
        return EvidenceRecoveryRequired(transaction_id)

    plan = observed.plan
    if type(plan) is not McpTransactionPlanV3:
        return EvidenceRequestReused(transaction_id)
    if not _plan_matches_bundle_request(plan, command, request_fingerprint):
        return EvidenceRequestReused(transaction_id)
    if observed.state is not JournalState.COMMITTED:
        return EvidenceRecoveryRequired(transaction_id)
    try:
        evidence = validate_committed_mcp_bundle_evidence(
            observed,
            command,
            transaction_id,
            request_fingerprint=request_fingerprint,
        )
    except (OSError, RuntimeError, TypeError, UnicodeError, ValueError, yaml.YAMLError):
        return EvidenceRecoveryRequired(transaction_id)
    return BundleEvidenceCommittedMatch(evidence)


def inspect_mcp_semantic_bundle_action_evidence(
    context: ProjectContext,
    group: DurableArtifactGroup | None,
    *,
    workspace_id: UUID,
    request_id: str,
    command_name: str,
    request_fingerprint: str,
    transaction_id: str,
    historical_matcher: SemanticBundleHistoricalMatcher,
) -> BundleEvidenceInspection:
    """Inspect one closed semantic action before any live Registry is opened.

    The durable v3 plan intentionally retains only its raw file mutations.  A
    trusted high-level action supplies a narrow matcher which reconstructs the
    one raw ``RecordBundleCommand`` its immutable history proves.  We then
    reuse the ordinary historical validator for byte, path, effect, metadata,
    and fresh-read checks.  This is an internal transaction boundary, never an
    MCP mutation surface.
    """
    if type(workspace_id) is not UUID:
        raise TypeError("semantic action workspace_id must be an exact UUID")
    if type(request_id) is not str or not request_id:
        raise TypeError("semantic action request_id must be a non-empty string")
    if type(command_name) is not str or not command_name:
        raise TypeError("semantic action command_name must be a non-empty string")
    if type(request_fingerprint) is not str:
        raise TypeError("semantic action request_fingerprint must be a string")
    if not callable(historical_matcher):
        raise TypeError("semantic action historical_matcher must be callable")
    if group is None:
        return EvidenceAbsent()
    try:
        observed = read_requested_artifacts(context, group, transaction_id)
    except (OSError, RuntimeError, TypeError, UnicodeError, ValueError, yaml.YAMLError):
        return EvidenceRecoveryRequired(transaction_id)
    plan = observed.plan
    if type(plan) is not McpTransactionPlanV3:
        return EvidenceRequestReused(transaction_id)
    if (
        plan.context.request_id != request_id
        or plan.context.workspace_id != str(workspace_id)
        or plan.context.command_name != command_name
        or plan.context.request_fingerprint != request_fingerprint
    ):
        return EvidenceRequestReused(transaction_id)
    if observed.state is not JournalState.COMMITTED:
        return EvidenceRecoveryRequired(transaction_id)
    try:
        command = historical_matcher(plan)
        if (
            type(command) is not RecordBundleCommand
            or command.workspace_id != workspace_id
            or command.request_id != request_id
            or command.command_name != command_name
        ):
            raise ValueError("historical semantic action command identity does not match")
        evidence = validate_committed_mcp_bundle_evidence(
            observed,
            command,
            transaction_id,
            request_fingerprint=request_fingerprint,
        )
    except (OSError, RuntimeError, TypeError, UnicodeError, ValueError, yaml.YAMLError):
        return EvidenceRecoveryRequired(transaction_id)
    return BundleEvidenceCommittedMatch(evidence)


__all__ = [
    "BundleEvidenceCommittedMatch",
    "BundleEvidenceInspection",
    "DurableRecordChange",
    "EvidenceAbsent",
    "EvidenceRecoveryRequired",
    "EvidenceRequestReused",
    "McpBundleDurableEvidence",
    "SemanticBundleHistoricalMatcher",
    "inspect_mcp_bundle_transaction_evidence",
    "inspect_mcp_semantic_bundle_action_evidence",
    "validate_committed_mcp_bundle_evidence",
]
