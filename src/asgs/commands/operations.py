"""Record operation application and semantic MCP command fingerprints."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import cast

from asgs.commands.models import (
    AppendOperation,
    CreateRecordCommand,
    JsonValue,
    RecordCommandValue,
    RecordOperation,
    RemoveEmbeddedById,
    RemoveOperation,
    ReplaceOperation,
    SetOperation,
    UnsetOperation,
    UpdateRecordCommand,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.records import (
    parse_record_metadata,
    stored_record_shape,
    thaw_json,
    validate_field_value,
    validate_live_record_metadata,
    validate_record_shape,
)
from asgs.records.canonical import canonical_record_bytes
from asgs.schema.models import FieldSpec, Registry
from asgs.transactions.hashing import semantic_hash


_PROTECTED_FIELDS = frozenset({"id", "type", "_meta"})


def invalid_record(repo_path: str) -> AsgsError:
    """Return the stable invalid-record envelope for a record repository path."""
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Invalid ASGS record.",
        details={"record": repo_path},
    )


def require_field_spec(registry: Registry, field: str, repo_path: str) -> FieldSpec:
    """Return exactly a declared field specification or the record error envelope."""
    specification = registry.fields.get(field)
    if type(specification) is not FieldSpec:
        raise invalid_record(repo_path)
    return specification


def require_item_kind(specification: FieldSpec, repo_path: str) -> str:
    """Require the concrete item kind that makes a list mutation meaningful."""
    if specification.item_kind is None:
        raise invalid_record(repo_path)
    return specification.item_kind


def _validate_list_item(
    value: object,
    specification: FieldSpec,
    registry: Registry,
    repo_path: str,
) -> None:
    if specification.item_kind is None and specification.item_type is None:
        raise invalid_record(repo_path)
    item_only_list = FieldSpec(
        specification.name,
        specification.type,
        "list",
        item_kind=specification.item_kind,
        item_type=specification.item_type,
    )
    validate_field_value([value], item_only_list, registry, repo_path)


def _thaw_json_mapping(data: Mapping[str, object]) -> dict[str, object]:
    copied = thaw_json(data)
    if type(copied) is not dict:
        raise TypeError("record data must be a mapping")
    return copied


def _apply_record_operations(
    data: Mapping[str, object],
    operations: Sequence[RecordOperation],
    registry: Registry,
    record_type_name: str,
    repo_path: str,
) -> dict[str, object]:
    current = _thaw_json_mapping(data)
    declaration = registry.record_type(record_type_name)
    metadata = parse_record_metadata(current)
    validate_live_record_metadata(metadata, registry=registry, record_type=declaration)
    shape = stored_record_shape(declaration, registry, metadata)
    allowed = set(shape.required) | set(shape.optional)

    for operation in operations:
        field = operation.field
        if field in _PROTECTED_FIELDS or field in declaration.computed or field not in allowed:
            raise invalid_record(repo_path)
        specification = require_field_spec(registry, field, repo_path)

        if isinstance(operation, SetOperation):
            value = thaw_json(operation.value)
            validate_field_value(value, specification, registry, repo_path)
            current[field] = value
        elif isinstance(operation, ReplaceOperation):
            if field not in current:
                raise invalid_record(repo_path)
            value = thaw_json(operation.value)
            validate_field_value(value, specification, registry, repo_path)
            current[field] = value
        elif isinstance(operation, UnsetOperation):
            if field not in current or field not in shape.optional:
                raise invalid_record(repo_path)
            del current[field]
        elif isinstance(operation, AppendOperation):
            if field not in current or specification.kind != "list":
                raise invalid_record(repo_path)
            existing = current[field]
            if type(existing) is not list:
                raise invalid_record(repo_path)
            value = thaw_json(operation.value)
            _validate_list_item(value, specification, registry, repo_path)
            existing.append(value)
            validate_field_value(existing, specification, registry, repo_path)
        elif isinstance(operation, RemoveOperation):
            if field not in current or specification.kind != "list":
                raise invalid_record(repo_path)
            existing = current[field]
            if type(existing) is not list:
                raise invalid_record(repo_path)
            value = thaw_json(operation.value)
            _validate_list_item(value, specification, registry, repo_path)
            index = first_strict_json_index(existing, value)
            if index is None:
                raise invalid_record(repo_path)
            del existing[index]
            validate_field_value(existing, specification, registry, repo_path)
        elif isinstance(operation, RemoveEmbeddedById):
            stable_id_field = {
                ("Requirement", "user_stories"): "story_id",
                ("Requirement", "acceptance_criteria"): "criterion_id",
                ("UserJourneyTestCase", "steps"): "step_id",
            }.get((record_type_name, field))
            if stable_id_field is None or field not in current or specification.kind != "list":
                raise invalid_record(repo_path)
            existing = current[field]
            if type(existing) is not list:
                raise invalid_record(repo_path)
            index = next(
                (
                    item_index
                    for item_index, item in enumerate(existing)
                    if type(item) is dict and item.get(stable_id_field) == operation.embedded_id
                ),
                None,
            )
            if index is None:
                raise invalid_record(repo_path)
            del existing[index]
            validate_field_value(existing, specification, registry, repo_path)
        else:
            raise TypeError("record operations must use a declared operation model")

    validate_record_shape(
        current,
        declaration,
        registry,
        repo_path,
        metadata=metadata,
        operation="update",
    )
    canonical_record_bytes(record_type_name, current, registry)
    return current


def apply_record_operations(
    data: Mapping[str, object],
    operations: Sequence[RecordOperation],
    registry: Registry,
    record_type_name: str,
    repo_path: str,
) -> dict[str, object]:
    """Apply ordered operations and normalize every invalid input to one record error."""
    try:
        return _apply_record_operations(data, operations, registry, record_type_name, repo_path)
    except (
        AsgsError,
        AttributeError,
        KeyError,
        RuntimeError,
        TypeError,
        UnicodeError,
        ValueError,
    ):
        raise invalid_record(repo_path) from None


def _tag_json(value: object, active_ids: set[int]) -> dict[str, object]:
    if value is None:
        return {"type": "null"}
    if type(value) is bool:
        return {"type": "boolean", "value": value}
    if type(value) is int:
        return {"type": "integer", "value": value}
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("fingerprints require finite floats")
        return {"type": "float-number", "value": value}
    if type(value) is str:
        return {"type": "string", "value": value}
    if isinstance(value, Mapping):
        value_id = id(value)
        if value_id in active_ids:
            raise ValueError("fingerprints require acyclic JSON values")
        if any(type(key) is not str for key in value):
            raise TypeError("command fingerprints require string mapping keys")
        active_ids.add(value_id)
        try:
            return {
                "type": "object",
                "value": [[key, _tag_json(value[key], active_ids)] for key in sorted(value)],
            }
        finally:
            active_ids.remove(value_id)
    if isinstance(value, (list, tuple)):
        value_id = id(value)
        if value_id in active_ids:
            raise ValueError("fingerprints require acyclic JSON values")
        active_ids.add(value_id)
        try:
            return {"type": "array", "value": [_tag_json(item, active_ids) for item in value]}
        finally:
            active_ids.remove(value_id)
    raise TypeError("command fingerprints require JSON values")


def tag_json(value: JsonValue) -> dict[str, object]:
    """Encode JSON values with explicit type tags for semantic fingerprints."""
    return _tag_json(value, set())


def _strict_json_tag(value: object) -> dict[str, object]:
    return tag_json(cast(JsonValue, thaw_json(value)))


def strict_json_equal(left: object, right: object) -> bool:
    """Compare JSON values recursively without Python numeric type coercion."""
    return _strict_json_tag(left) == _strict_json_tag(right)


def first_strict_json_index(values: Sequence[object], target: object) -> int | None:
    """Find the first recursively exact JSON item while tagging the target once."""
    target_tag = _strict_json_tag(target)
    return next(
        (
            index
            for index, candidate in enumerate(values)
            if _strict_json_tag(candidate) == target_tag
        ),
        None,
    )


def presence(present: bool, value: JsonValue | None = None) -> dict[str, object]:
    """Distinguish an omitted command member from a present JSON null."""
    if not present:
        return {"present": False}
    return {"present": True, "value": tag_json(value)}


def tag_record_command(command: RecordCommandValue) -> dict[str, object]:
    """Return the exact semantic tree for an MCP record command."""
    fields = presence(
        isinstance(command, CreateRecordCommand),
        command.fields if isinstance(command, CreateRecordCommand) else None,
    )
    operation_values = (
        [operation.model_dump(mode="python") for operation in command.operations]
        if isinstance(command, UpdateRecordCommand)
        else None
    )
    operations = presence(
        operation_values is not None,
        cast(JsonValue, operation_values),
    )
    return {
        "schema": "asgs-mcp-record-command/v1",
        "operation": command.operation,
        "record_id": command.record_id,
        "record_type": command.record_type,
        "expected_revision": command.expected_revision,
        "fields": fields,
        "operations": operations,
    }


def fingerprint_record_command(command: RecordCommandValue) -> str:
    """Return the semantic request identity without transport identity fields."""
    return semantic_hash(tag_record_command(command))


__all__ = [
    "apply_record_operations",
    "first_strict_json_index",
    "fingerprint_record_command",
    "invalid_record",
    "presence",
    "require_field_spec",
    "require_item_kind",
    "strict_json_equal",
    "tag_json",
    "tag_record_command",
]
