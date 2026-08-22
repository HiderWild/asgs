"""Deterministic planning for one live record mutation."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import os
from pathlib import PurePosixPath
import re
from typing import Literal, cast

from asgs.application import AsgsApplication
from asgs.approval.store import ApprovalStore
from asgs.commands.models import (
    CreateRecordCommand,
    DeleteRecordCommand,
    RecordCommandValue,
    RemoveEmbeddedById,
    UpdateRecordCommand,
    _copy_frozen,
)
from asgs.commands.operations import apply_record_operations, invalid_record
from asgs.core_records.models import CoreMutationContext, is_core_record_type, is_core_registry
from asgs.core_records.validation import (
    validate_core_final_record_set,
    validate_core_generic_mutation_contexts,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.local_store.store import LocalStore
from asgs.paths import normalize_repo_path, portable_repo_path_collision_key
from asgs.records import (
    LoadedRecord,
    MetadataState,
    RecordSet,
    effective_revision,
    parse_record_metadata,
    thaw_json,
    validate_live_record_metadata,
    validate_record_shape,
    with_record_meta,
)
from asgs.records.canonical import canonical_record_bytes
from asgs.records.path_policy import canonical_record_repo_path
from asgs.records.validation import (
    ReferenceOccurrence,
    collect_stable_anchors,
    iter_reference_occurrences,
    validate_reference_occurrence,
)
from asgs.schema.models import FieldSpec, Registry


_PROTECTED_FIELDS = frozenset({"id", "type", "_meta"})
_MUTATION_OPERATIONS = frozenset({"create", "update", "delete"})
_MUTATION_STATES = frozenset({"present", "deleted"})
_MCP_TRANSACTION_ID = re.compile(r"^mcp-[0-9a-f]{64}$")


def _freeze_durable_data(value: Mapping[str, object]) -> Mapping[str, object]:
    frozen = _copy_frozen(value)
    if not isinstance(frozen, Mapping):  # pragma: no cover - guarded by the annotation and check.
        raise TypeError("durable_data must be a mapping")
    return frozen


@dataclass(frozen=True)
class RecordMutationIntent:
    """One fully planned record-file mutation and the durable reply snapshot."""

    operation: Literal["create", "update", "delete"]
    record_id: str
    record_type: str
    repo_path: str
    before_bytes: bytes | None
    after_bytes: bytes | None
    durable_data: Mapping[str, object]
    durable_revision: int
    durable_state: Literal["present", "deleted"]

    def __post_init__(self) -> None:
        if type(self.operation) is not str or self.operation not in _MUTATION_OPERATIONS:
            raise TypeError("operation must be create, update, or delete")
        if any(
            type(value) is not str or not value
            for value in (self.record_id, self.record_type, self.repo_path)
        ):
            raise TypeError("record identifiers and repository path must be non-empty strings")
        if self.before_bytes is not None and type(self.before_bytes) is not bytes:
            raise TypeError("before_bytes must be bytes or None")
        if self.after_bytes is not None and type(self.after_bytes) is not bytes:
            raise TypeError("after_bytes must be bytes or None")
        if type(self.durable_revision) is not int or self.durable_revision < 0:
            raise TypeError("durable_revision must be a non-negative integer")
        if type(self.durable_state) is not str or self.durable_state not in _MUTATION_STATES:
            raise TypeError("durable_state must be present or deleted")

        if self.operation == "create":
            if self.before_bytes is not None:
                raise ValueError("create intent requires absent before_bytes")
            if self.after_bytes is None:
                raise ValueError("create intent requires bytes after_bytes")
            if self.durable_state != "present":
                raise ValueError("create intent requires present durable state")
            if self.durable_revision != 1:
                raise ValueError("create intent requires durable revision one")
        elif self.operation == "update":
            if self.before_bytes is None:
                raise ValueError("update intent requires bytes before_bytes")
            if self.after_bytes is None:
                raise ValueError("update intent requires bytes after_bytes")
            if self.durable_state != "present":
                raise ValueError("update intent requires present durable state")
            if self.durable_revision < 1:
                raise ValueError("update intent requires positive durable revision")
        else:
            if self.before_bytes is None:
                raise ValueError("delete intent requires bytes before_bytes")
            if self.after_bytes is not None:
                raise ValueError("delete intent requires absent after_bytes")
            if self.durable_state != "deleted":
                raise ValueError("delete intent requires deleted durable state")

        durable_data = _freeze_durable_data(self.durable_data)
        if type(durable_data.get("id")) is not str or durable_data["id"] != self.record_id:
            raise ValueError("durable_data id must be a string matching record_id")
        if type(durable_data.get("type")) is not str or durable_data["type"] != self.record_type:
            raise ValueError("durable_data type must be a string matching record_type")
        if self.operation == "delete" and self.durable_revision == 0 and "_meta" in durable_data:
            raise ValueError("legacy delete intent requires absent durable metadata")
        try:
            parsed_metadata = parse_record_metadata(durable_data)
        except ValueError:
            raise ValueError("durable_data _meta must contain a matching revision") from None
        metadata = parsed_metadata.meta

        if not (self.operation == "delete" and self.durable_revision == 0) and (
            metadata is None or metadata.revision != self.durable_revision
        ):
            raise ValueError("durable_data _meta must contain a matching revision")
        object.__setattr__(self, "durable_data", durable_data)


@dataclass(frozen=True)
class _RecordMutationTarget:
    """One command target validated against the original opened snapshot."""

    repo_path: str
    record: LoadedRecord | None


@dataclass(frozen=True)
class _RecordMutationCandidate:
    """One locally valid mutation before cross-record reference checks."""

    operation: Literal["create", "update", "delete"]
    record_id: str
    record_type: str
    repo_path: str
    before_bytes: bytes | None
    after_bytes: bytes | None
    durable_data: Mapping[str, object]
    durable_revision: int
    durable_state: Literal["present", "deleted"]
    before_record: LoadedRecord | None
    after_record: LoadedRecord | None

    def to_intent(self) -> RecordMutationIntent:
        """Freeze this locally computed candidate into its public mutation intent."""
        return RecordMutationIntent(
            operation=self.operation,
            record_id=self.record_id,
            record_type=self.record_type,
            repo_path=self.repo_path,
            before_bytes=self.before_bytes,
            after_bytes=self.after_bytes,
            durable_data=self.durable_data,
            durable_revision=self.durable_revision,
            durable_state=self.durable_state,
        )


def portable_component(value: str, repo_path: str) -> str:
    """Return one portable path component or the stable record error."""
    try:
        normalized = normalize_repo_path(value)
    except AsgsError:
        raise invalid_record(repo_path) from None
    if normalized != value or len(PurePosixPath(value).parts) != 1:
        raise invalid_record(repo_path)
    return value


def _records_root(opened: AsgsApplication) -> str:
    return (opened.context.state_root / "records").relative_to(opened.context.root).as_posix()


def create_repo_path(opened: AsgsApplication, command: CreateRecordCommand) -> str:
    """Return the canonical target path for a brand-new record."""
    records_root = _records_root(opened)
    if command.record_type.casefold() == "archive":
        raise invalid_record(records_root)
    if is_core_registry(opened.registry) and is_core_record_type(command.record_type):
        state_root = opened.context.state_root.relative_to(opened.context.root).as_posix()
        try:
            return canonical_record_repo_path(
                state_root,
                command.record_type,
                command.record_id,
                command.fields,
            )
        except (AsgsError, TypeError, ValueError):
            raise invalid_record(records_root) from None
    record_type = portable_component(command.record_type, records_root)
    record_id = portable_component(command.record_id, records_root)
    return f"{records_root}/{record_type}/{record_id}.yaml"


def _validate_transaction_id(transaction_id: str) -> None:
    if type(transaction_id) is not str:
        raise TypeError("transaction_id must be a string")
    if _MCP_TRANSACTION_ID.fullmatch(transaction_id) is None:
        raise ValueError("transaction_id must be an MCP transaction ID")


def _record_not_found(record_id: str) -> AsgsError:
    return AsgsError(
        ErrorCode.RECORD_NOT_FOUND,
        "ASGS record not found.",
        details={"record_id": record_id},
    )


def _revision_conflict(record_id: str, expected_revision: int, actual_revision: int) -> AsgsError:
    return AsgsError(
        ErrorCode.REVISION_CONFLICT,
        "ASGS record revision conflict.",
        details={
            "record_id": record_id,
            "expected_revision": expected_revision,
            "actual_revision": actual_revision,
        },
    )


def _reference_violation(record_id: str, references: list[dict[str, str]]) -> AsgsError:
    return AsgsError(
        ErrorCode.REFERENCE_VIOLATION,
        "ASGS record reference violation.",
        details={"record_id": record_id, "references": references},
    )


def _existing_record(opened: AsgsApplication, record_id: str) -> LoadedRecord:
    record = opened.records.by_id.get(record_id)
    if record is None:
        raise _record_not_found(record_id)
    return record


def _require_current_record(
    command: UpdateRecordCommand | DeleteRecordCommand, record: LoadedRecord
) -> None:
    if record.type != command.record_type:
        raise invalid_record(record.repo_path)
    actual_revision = effective_revision(record.data)
    if command.expected_revision != actual_revision:
        raise _revision_conflict(command.record_id, command.expected_revision, actual_revision)


def _reject_incomplete_mutation(
    record: LoadedRecord, operation: Literal["update", "delete"]
) -> None:
    try:
        metadata = parse_record_metadata(record.data)
    except ValueError:
        raise invalid_record(record.repo_path) from None
    if metadata.state is MetadataState.LEGACY_INCOMPLETE:
        raise AsgsError(
            ErrorCode.INVALID_STATE_TRANSITION,
            "Incomplete ASGS records require the migration workflow.",
            details={
                "record_id": record.record_id,
                "operation": operation,
                "state": metadata.state.value,
            },
        )


def _preflight_create(
    opened: AsgsApplication, command: CreateRecordCommand
) -> _RecordMutationTarget:
    repo_path = create_repo_path(opened, command)
    collision_key = portable_repo_path_collision_key(repo_path)
    if command.record_id in opened.records.by_id or any(
        record.repo_path == repo_path
        or portable_repo_path_collision_key(record.repo_path) == collision_key
        for record in opened.records.by_id.values()
    ):
        raise invalid_record(repo_path)
    destination = opened.context.root.joinpath(*PurePosixPath(repo_path).parts)
    if os.path.lexists(destination):
        raise invalid_record(repo_path)
    return _RecordMutationTarget(repo_path, None)


def _preflight_existing(
    opened: AsgsApplication,
    command: UpdateRecordCommand | DeleteRecordCommand,
    operation: Literal["update", "delete"],
) -> _RecordMutationTarget:
    record = _existing_record(opened, command.record_id)
    _require_current_record(command, record)
    _reject_incomplete_mutation(record, operation)
    return _RecordMutationTarget(record.repo_path, record)


def _preflight_record_mutation(
    opened: AsgsApplication, command: RecordCommandValue
) -> _RecordMutationTarget:
    """Validate one exact command only against the original opened snapshot."""
    if type(command) is CreateRecordCommand:
        return _preflight_create(opened, command)
    if type(command) is UpdateRecordCommand:
        return _preflight_existing(opened, command, "update")
    if type(command) is DeleteRecordCommand:
        return _preflight_existing(opened, command, "delete")
    raise TypeError("command must be a concrete record command")


def _canonical_bytes(
    record_type: str, data: Mapping[str, object], registry: Registry, repo_path: str
) -> bytes:
    try:
        return canonical_record_bytes(record_type, data, registry)
    except AsgsError:
        raise invalid_record(repo_path) from None


def _candidate_data(command: CreateRecordCommand, repo_path: str) -> dict[str, object]:
    try:
        fields = thaw_json(command.fields)
    except (AttributeError, KeyError, RuntimeError, TypeError, UnicodeError, ValueError):
        raise invalid_record(repo_path) from None
    if type(fields) is not dict or any(
        type(name) is not str or name in _PROTECTED_FIELDS for name in fields
    ):
        raise invalid_record(repo_path)
    return {"id": command.record_id, "type": command.record_type, **fields}


def _field_specifications(
    record_type: str, registry: Registry
) -> tuple[tuple[str, FieldSpec], ...]:
    declaration = registry.record_types.get(record_type)
    if declaration is None:
        return ()
    specifications: list[tuple[str, FieldSpec]] = []
    for field_name in (*declaration.required, *declaration.optional):
        field = registry.fields.get(field_name)
        if type(field) is FieldSpec:
            specifications.append((field_name, field))
    return tuple(specifications)


def _reference_sequence(value: object, specification: FieldSpec) -> tuple[str, ...]:
    if specification.kind == "reference":
        return (value,) if type(value) is str else ()
    if specification.kind == "list" and specification.item_kind == "reference":
        if type(value) not in (list, tuple):
            return ()
        sequence = cast(list[object] | tuple[object, ...], value)
        return tuple(item for item in sequence if type(item) is str)
    return ()


def _reference_occurrences(
    data: Mapping[str, object], record_type: str, registry: Registry
) -> list[tuple[str, str]]:
    declaration = registry.record_types.get(record_type)
    if declaration is None:
        return []
    metadata = parse_record_metadata(data)
    return [
        (occurrence.field_path, occurrence.raw_reference)
        for occurrence in iter_reference_occurrences(
            data,
            declaration,
            registry,
            metadata=metadata,
        )
    ]


def leftmost_lcs_after_indices(before: Sequence[str], after: Sequence[str]) -> frozenset[int]:
    """Return after-indices in the leftmost LCS, breaking ties by advancing before."""
    lengths = [[0] * (len(after) + 1) for _ in range(len(before) + 1)]
    for before_index in range(len(before) - 1, -1, -1):
        for after_index in range(len(after) - 1, -1, -1):
            if before[before_index] == after[after_index]:
                lengths[before_index][after_index] = 1 + lengths[before_index + 1][after_index + 1]
            else:
                lengths[before_index][after_index] = max(
                    lengths[before_index + 1][after_index], lengths[before_index][after_index + 1]
                )

    before_index = 0
    after_index = 0
    matched: set[int] = set()
    while before_index < len(before) and after_index < len(after):
        if (
            before[before_index] == after[after_index]
            and lengths[before_index][after_index] == 1 + lengths[before_index + 1][after_index + 1]
        ):
            matched.add(after_index)
            before_index += 1
            after_index += 1
        elif lengths[before_index + 1][after_index] >= lengths[before_index][after_index + 1]:
            before_index += 1
        else:
            after_index += 1
    return frozenset(matched)


def introduced_reference_occurrences(
    before: Sequence[str], after: Sequence[str], field: str
) -> list[tuple[str, str]]:
    """Return each unmatched after list occurrence using its final index."""
    matched = leftmost_lcs_after_indices(before, after)
    return [
        (f"{field}[{index}]", value) for index, value in enumerate(after) if index not in matched
    ]


def _introduced_update_references(
    before: Mapping[str, object], after: Mapping[str, object], record_type: str, registry: Registry
) -> list[tuple[str, str]]:
    introduced: list[tuple[str, str]] = []
    for field_name, specification in _field_specifications(record_type, registry):
        before_values = _reference_sequence(before.get(field_name), specification)
        after_values = _reference_sequence(after.get(field_name), specification)
        if specification.kind == "reference":
            if after_values and after_values != before_values:
                introduced.append((field_name, after_values[0]))
        elif specification.kind == "list" and specification.item_kind == "reference":
            introduced.extend(
                introduced_reference_occurrences(before_values, after_values, field_name)
            )
    return introduced


def _validate_introduced_references(
    record_id: str, occurrences: Sequence[tuple[str, str]], valid_ids: set[str]
) -> None:
    invalid_references = [
        {"source_id": record_id, "field_path": field_path, "raw_reference": raw_reference}
        for field_path, raw_reference in occurrences
        if raw_reference.split("#", 1)[0] not in valid_ids
    ]
    if invalid_references:
        invalid_references.sort(
            key=lambda reference: (
                reference["source_id"],
                reference["field_path"],
                reference["raw_reference"],
            )
        )
        raise _reference_violation(record_id, invalid_references)


def _typed_reference_occurrences(
    data: Mapping[str, object], record_type: str, registry: Registry
) -> tuple[ReferenceOccurrence, ...]:
    declaration = registry.record_types.get(record_type)
    if declaration is None:
        return ()
    return iter_reference_occurrences(
        data,
        declaration,
        registry,
        metadata=parse_record_metadata(data),
    )


def _introduced_typed_occurrences(
    before: Sequence[ReferenceOccurrence],
    after: Sequence[ReferenceOccurrence],
) -> tuple[ReferenceOccurrence, ...]:
    before_counts = Counter((item.field_path, item.raw_reference, item.field) for item in before)
    introduced: list[ReferenceOccurrence] = []
    for item in after:
        key = (item.field_path, item.raw_reference, item.field)
        if before_counts[key]:
            before_counts[key] -= 1
        else:
            introduced.append(item)
    return tuple(introduced)


def _record_set_with_candidate(
    records: RecordSet,
    candidate: LoadedRecord,
) -> RecordSet:
    return RecordSet({**records.by_id, candidate.record_id: candidate})


def _validate_candidate_references(
    *,
    before: Mapping[str, object] | None,
    candidate: LoadedRecord,
    records: RecordSet,
    registry: Registry,
) -> None:
    if registry.format_version == 1:
        occurrences = (
            _reference_occurrences(candidate.data, candidate.type, registry)
            if before is None
            else _introduced_update_references(
                before,
                candidate.data,
                candidate.type,
                registry,
            )
        )
        _validate_introduced_references(
            candidate.record_id,
            occurrences,
            set(records.by_id),
        )
        return

    after_occurrences = _typed_reference_occurrences(candidate.data, candidate.type, registry)
    introduced = (
        after_occurrences
        if before is None
        else _introduced_typed_occurrences(
            _typed_reference_occurrences(before, candidate.type, registry),
            after_occurrences,
        )
    )
    anchor_cache: dict[str, frozenset[str]] = {}
    for occurrence in introduced:
        validate_reference_occurrence(
            occurrence,
            records,
            registry,
            candidate.repo_path,
            anchor_cache=anchor_cache,
        )


def _references_to_target(
    records: RecordSet,
    registry: Registry,
    target_id: str,
    *,
    skip_self: bool,
    anchors: frozenset[str] | None = None,
) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    for source_id in sorted(records.by_id):
        if skip_self and source_id == target_id:
            continue
        source = records.by_id[source_id]
        for occurrence in _typed_reference_occurrences(source.data, source.type, registry):
            if occurrence.target_id != target_id:
                continue
            if anchors is not None and occurrence.anchor not in anchors:
                continue
            found.append(
                {
                    "source_id": source_id,
                    "field_path": occurrence.field_path,
                    "raw_reference": occurrence.raw_reference,
                }
            )
    return sorted(
        found,
        key=lambda reference: (
            reference["source_id"],
            reference["field_path"],
            reference["raw_reference"],
        ),
    )


def _stable_anchors(record: LoadedRecord, registry: Registry) -> frozenset[str]:
    declaration = registry.record_types.get(record.type)
    if declaration is None:
        return frozenset()
    return collect_stable_anchors(
        record.data,
        declaration,
        registry,
        record.repo_path,
        metadata=parse_record_metadata(record.data),
    )


def external_inbound_references(
    records: RecordSet, registry: Registry, deleted_id: str
) -> list[dict[str, str]]:
    """Return every non-self declared reference that targets ``deleted_id``."""
    return _references_to_target(
        records,
        registry,
        deleted_id,
        skip_self=True,
    )


def _plan_create_candidate(
    opened: AsgsApplication,
    command: CreateRecordCommand,
    transaction_id: str,
    target: _RecordMutationTarget | None = None,
) -> _RecordMutationCandidate:
    target = _preflight_create(opened, command) if target is None else target
    repo_path = target.repo_path
    data = _candidate_data(command, repo_path)
    declaration = opened.registry.record_types.get(command.record_type)
    if declaration is None:
        raise invalid_record(repo_path)
    new_schema_version = declaration.current_schema if opened.registry.format_version == 2 else None
    if opened.registry.format_version == 2 and new_schema_version is None:
        raise invalid_record(repo_path)
    try:
        durable_data = with_record_meta(
            data,
            1,
            transaction_id,
            operation="create",
            new_schema_version=new_schema_version,
        )
        metadata = parse_record_metadata(durable_data)
        validate_live_record_metadata(
            metadata,
            registry=opened.registry,
            record_type=declaration,
        )
        validate_record_shape(
            durable_data,
            declaration,
            opened.registry,
            repo_path,
            metadata=metadata,
            operation="create",
        )
    except (AttributeError, KeyError, RuntimeError, TypeError, UnicodeError, ValueError):
        raise invalid_record(repo_path) from None
    after_bytes = _canonical_bytes(command.record_type, durable_data, opened.registry, repo_path)
    candidate = LoadedRecord(
        command.record_id,
        command.record_type,
        repo_path,
        durable_data,
        after_bytes,
    )
    return _RecordMutationCandidate(
        operation="create",
        record_id=command.record_id,
        record_type=command.record_type,
        repo_path=repo_path,
        before_bytes=None,
        after_bytes=after_bytes,
        durable_data=durable_data,
        durable_revision=1,
        durable_state="present",
        before_record=None,
        after_record=candidate,
    )


def _plan_update_candidate(
    opened: AsgsApplication,
    command: UpdateRecordCommand,
    transaction_id: str,
    target: _RecordMutationTarget | None = None,
) -> _RecordMutationCandidate:
    target = _preflight_existing(opened, command, "update") if target is None else target
    record = target.record
    if record is None:  # pragma: no cover - guarded by the private preflight contract.
        raise TypeError("update candidate requires an existing record")
    data = apply_record_operations(
        record.data, command.operations, opened.registry, record.type, record.repo_path
    )
    revision = effective_revision(record.data) + 1
    try:
        durable_data = with_record_meta(
            data,
            revision,
            transaction_id,
            operation="update",
        )
    except (AttributeError, KeyError, RuntimeError, TypeError, UnicodeError, ValueError):
        raise invalid_record(record.repo_path) from None
    after_bytes = _canonical_bytes(record.type, durable_data, opened.registry, record.repo_path)
    candidate = LoadedRecord(
        record.record_id,
        record.type,
        record.repo_path,
        durable_data,
        after_bytes,
    )
    return _RecordMutationCandidate(
        operation="update",
        record_id=record.record_id,
        record_type=record.type,
        repo_path=record.repo_path,
        before_bytes=record.raw_bytes,
        after_bytes=after_bytes,
        durable_data=durable_data,
        durable_revision=revision,
        durable_state="present",
        before_record=record,
        after_record=candidate,
    )


def _plan_delete_candidate(
    opened: AsgsApplication,
    command: DeleteRecordCommand,
    transaction_id: str,
    target: _RecordMutationTarget | None = None,
) -> _RecordMutationCandidate:
    del transaction_id
    target = _preflight_existing(opened, command, "delete") if target is None else target
    record = target.record
    if record is None:  # pragma: no cover - guarded by the private preflight contract.
        raise TypeError("delete candidate requires an existing record")
    return _RecordMutationCandidate(
        operation="delete",
        record_id=record.record_id,
        record_type=record.type,
        repo_path=record.repo_path,
        before_bytes=record.raw_bytes,
        after_bytes=None,
        durable_data=record.data,
        durable_revision=effective_revision(record.data),
        durable_state="deleted",
        before_record=record,
        after_record=None,
    )


def _plan_record_candidate(
    opened: AsgsApplication,
    command: RecordCommandValue,
    transaction_id: str,
    target: _RecordMutationTarget | None = None,
) -> _RecordMutationCandidate:
    """Compute one candidate's exact bytes without cross-record validation."""
    if type(command) is CreateRecordCommand:
        return _plan_create_candidate(opened, command, transaction_id, target)
    if type(command) is UpdateRecordCommand:
        return _plan_update_candidate(opened, command, transaction_id, target)
    if type(command) is DeleteRecordCommand:
        return _plan_delete_candidate(opened, command, transaction_id, target)
    raise TypeError("command must be a concrete record command")


def core_mutation_context(
    candidate: _RecordMutationCandidate,
    command: RecordCommandValue,
    *,
    command_name: str | None = None,
) -> CoreMutationContext:
    """Retain only mutation provenance needed by core after-state validation."""
    changed_fields = (
        frozenset(command.fields)
        if type(command) is CreateRecordCommand
        else (
            frozenset(operation.field for operation in command.operations)
            if type(command) is UpdateRecordCommand
            else frozenset()
        )
    )
    removals = (
        frozenset(
            (operation.field, operation.embedded_id)
            for operation in command.operations
            if isinstance(operation, RemoveEmbeddedById)
        )
        if type(command) is UpdateRecordCommand
        else frozenset()
    )
    operation_shapes = (
        tuple((operation.op, operation.field) for operation in command.operations)
        if type(command) is UpdateRecordCommand
        else ()
    )
    return CoreMutationContext(
        record_id=candidate.record_id,
        record_type=candidate.record_type,
        operation=candidate.operation,
        before_data=(candidate.before_record.data if candidate.before_record is not None else None),
        after_data=(candidate.after_record.data if candidate.after_record is not None else None),
        changed_fields=changed_fields,
        explicit_embedded_removals=removals,
        operation_shapes=operation_shapes,
        command_name=command_name,
    )


def plan_create(
    opened: AsgsApplication, command: CreateRecordCommand, transaction_id: str
) -> RecordMutationIntent:
    """Plan a canonical revision-one new record without writing it."""
    planned = _plan_create_candidate(opened, command, transaction_id)
    candidate = planned.after_record
    if candidate is None:  # pragma: no cover - fixed by the create candidate contract.
        raise TypeError("create candidate requires an after record")
    after_records = _record_set_with_candidate(opened.records, candidate)
    context = core_mutation_context(planned, command)
    validate_core_generic_mutation_contexts((context,), opened.registry)
    _validate_candidate_references(
        before=None,
        candidate=candidate,
        records=after_records,
        registry=opened.registry,
    )
    validate_core_final_record_set(
        after_records,
        opened.registry,
        contexts=(context,),
    )
    return planned.to_intent()


def plan_update(
    opened: AsgsApplication, command: UpdateRecordCommand, transaction_id: str
) -> RecordMutationIntent:
    """Plan an ordered revision-guarded update without writing it."""
    planned = _plan_update_candidate(opened, command, transaction_id)
    record = planned.before_record
    candidate = planned.after_record
    if record is None or candidate is None:  # pragma: no cover - fixed by candidate contract.
        raise TypeError("update candidate requires before and after records")
    after_records = _record_set_with_candidate(opened.records, candidate)
    context = core_mutation_context(planned, command)
    validate_core_generic_mutation_contexts((context,), opened.registry)
    removed_anchors = _stable_anchors(record, opened.registry) - _stable_anchors(
        candidate, opened.registry
    )
    if removed_anchors:
        references = _references_to_target(
            after_records,
            opened.registry,
            record.record_id,
            skip_self=False,
            anchors=frozenset(removed_anchors),
        )
        if references:
            raise _reference_violation(record.record_id, references)
    _validate_candidate_references(
        before=record.data,
        candidate=candidate,
        records=after_records,
        registry=opened.registry,
    )
    validate_core_final_record_set(
        after_records,
        opened.registry,
        contexts=(context,),
    )
    return planned.to_intent()


def _requirement_delete_approval_blockers(
    opened: AsgsApplication, requirement_id: str
) -> list[dict[str, str]]:
    """Find the local approved Approval that makes Requirement removal unsafe.

    Local Approvals are not Git records, so final-record-set validation can
    never see them: an active Requirement that an approved Approval pins could
    be hard-deleted with the Approval left orphaned forever.  Mirrors the Plan
    deletion precedent (``plans.service._plan_delete_blockers``) — the
    sanctioned path is retiring the Requirement first.  Only the ``approved``
    state blocks; pending or withdrawn bindings are not a delete obstacle.
    """
    approval = ApprovalStore(LocalStore(opened.context.state_root), opened.context.state_root).get(
        "requirement", requirement_id
    )
    if approval is not None and approval.state == "approved":
        return [{"record_id": approval.id, "reason": "approval_for_requirement"}]
    return []


def plan_delete(
    opened: AsgsApplication, command: DeleteRecordCommand, transaction_id: str
) -> RecordMutationIntent:
    """Plan a non-cascading deletion after direct inbound-reference inspection."""
    target = _preflight_existing(opened, command, "delete")
    record = target.record
    if record is None:  # pragma: no cover - fixed by the existing-record preflight.
        raise TypeError("delete candidate requires an existing record")
    planned = _plan_delete_candidate(opened, command, transaction_id, target)
    context = core_mutation_context(planned, command)
    validate_core_generic_mutation_contexts((context,), opened.registry)
    references = external_inbound_references(opened.records, opened.registry, record.record_id)
    if references:
        raise _reference_violation(record.record_id, references)
    if record.type == "Requirement":
        blockers = _requirement_delete_approval_blockers(opened, record.record_id)
        if blockers:
            raise AsgsError(
                ErrorCode.REFERENCE_VIOLATION,
                "Requirement has an approved local Approval; retire the requirement "
                "before deleting the record.",
                details={"record_id": record.record_id, "references": blockers},
            )
    final_records = RecordSet(
        {
            record_id: item
            for record_id, item in opened.records.by_id.items()
            if record_id != record.record_id
        }
    )
    validate_core_final_record_set(
        final_records,
        opened.registry,
        contexts=(context,),
    )
    return planned.to_intent()


def plan_record_mutation(
    opened: AsgsApplication, command: RecordCommandValue, transaction_id: str
) -> RecordMutationIntent:
    """Dispatch exactly one concrete record-command DTO to its planner."""
    _validate_transaction_id(transaction_id)
    if type(command) is CreateRecordCommand:
        return plan_create(opened, command, transaction_id)
    if type(command) is UpdateRecordCommand:
        return plan_update(opened, command, transaction_id)
    if type(command) is DeleteRecordCommand:
        return plan_delete(opened, command, transaction_id)
    raise TypeError("command must be a concrete record command")


__all__ = [
    "RecordMutationIntent",
    "create_repo_path",
    "core_mutation_context",
    "external_inbound_references",
    "introduced_reference_occurrences",
    "leftmost_lcs_after_indices",
    "plan_create",
    "plan_delete",
    "plan_record_mutation",
    "plan_update",
    "portable_component",
]
