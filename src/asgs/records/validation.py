"""Shared recursive validation for registry-shaped record values."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import math
from typing import TYPE_CHECKING, TypeAlias, cast

from asgs.errors import AsgsError, ErrorCode
from asgs.records.meta import (
    MetadataState,
    ParsedRecordMetadata,
    parse_record_metadata,
)
from asgs.schema.models import (
    FieldSpec,
    FieldType,
    RecordType,
    Registry,
    StoredRecordShape,
)


_ANNOTATIONS_MAX_DEPTH = 4
_ANNOTATIONS_MAX_BYTES = 16 * 1024
_FieldDeclaration: TypeAlias = FieldSpec | FieldType

if TYPE_CHECKING:
    from asgs.records.loader import RecordSet


@dataclass(frozen=True)
class ReferenceOccurrence:
    """One reference value found at one stable path in a stored record."""

    source_id: str
    field_path: str
    raw_reference: str
    target_id: str
    anchor: str | None
    field: FieldSpec


def _invalid_record(repo_path: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Invalid ASGS record.",
        details={"record": repo_path},
    )


def _is_sequence(value: object, *, allow_frozen: bool) -> bool:
    return type(value) is list or (allow_frozen and type(value) is tuple)


def _validate_json_value(
    value: object,
    depth: int,
    active: set[int],
    *,
    allow_frozen: bool,
) -> None:
    if type(value) in (type(None), bool, int, str):
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("annotation floats must be finite")
        return
    is_mapping = isinstance(value, Mapping) if allow_frozen else type(value) is dict
    if (not is_mapping and not _is_sequence(value, allow_frozen=allow_frozen)) or depth > (
        _ANNOTATIONS_MAX_DEPTH
    ):
        raise ValueError("annotations require bounded JSON-compatible values")
    value_id = id(value)
    if value_id in active:
        raise ValueError("annotations must be acyclic")
    active.add(value_id)
    try:
        if is_mapping:
            mapping = cast(Mapping[object, object], value)
            if any(type(key) is not str for key in mapping):
                raise ValueError("annotation object keys must be strings")
            for item in mapping.values():
                _validate_json_value(
                    item,
                    depth + 1,
                    active,
                    allow_frozen=allow_frozen,
                )
        else:
            sequence = cast(Sequence[object], value)
            for item in sequence:
                _validate_json_value(
                    item,
                    depth + 1,
                    active,
                    allow_frozen=allow_frozen,
                )
    finally:
        active.remove(value_id)


def _json_copy(value: object) -> object:
    if type(value) in (type(None), bool, int, float, str):
        return value
    if isinstance(value, Mapping):
        return {cast(str, key): _json_copy(item) for key, item in value.items()}
    if type(value) in (list, tuple):
        return [_json_copy(item) for item in cast(Sequence[object], value)]
    raise TypeError("value is not JSON-compatible")


def _validate_annotations(value: object, *, allow_frozen: bool) -> None:
    is_mapping = isinstance(value, Mapping) if allow_frozen else type(value) is dict
    if not is_mapping:
        raise ValueError("annotations must be a mapping")
    mapping = cast(Mapping[object, object], value)
    for namespace in mapping:
        if (
            type(namespace) is not str
            or len(namespace.split(".")) < 2
            or any(not segment for segment in namespace.split("."))
        ):
            raise ValueError("annotation keys must use a dotted namespace")
    _validate_json_value(value, 1, set(), allow_frozen=allow_frozen)
    serialized = json.dumps(
        _json_copy(value),
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    if len(serialized) > _ANNOTATIONS_MAX_BYTES:
        raise ValueError("annotations exceed the serialized size limit")


def _strict_fingerprint(value: object) -> tuple[object, ...]:
    if value is None:
        return ("null",)
    if type(value) is bool:
        return ("boolean", value)
    if type(value) is int:
        return ("integer", value)
    if type(value) is float:
        return ("float", value)
    if type(value) is str:
        return ("string", value)
    if isinstance(value, Mapping):
        return (
            "object",
            tuple(
                (key, _strict_fingerprint(item))
                for key, item in sorted(value.items(), key=lambda pair: cast(str, pair[0]))
            ),
        )
    if type(value) in (list, tuple):
        return (
            "list",
            tuple(_strict_fingerprint(item) for item in cast(Sequence[object], value)),
        )
    raise TypeError("value is not JSON-compatible")


def _named_field_type(registry: Registry, name: str | None) -> FieldType:
    if name is None:
        raise ValueError("named field type is required")
    field_type = registry.field_types.get(name)
    if type(field_type) is not FieldType:
        raise ValueError("named field type is not declared")
    return field_type


def _declared_field(registry: Registry, name: str) -> FieldSpec:
    field = registry.fields.get(name)
    if type(field) is not FieldSpec:
        raise ValueError("record field has no usable declaration")
    return field


def _validate_closed_mapping(
    value: object,
    *,
    required: tuple[str, ...],
    optional: tuple[str, ...],
    registry: Registry,
    active: set[int],
    anchors: set[str],
    stable_id_field: str | None,
    allow_frozen: bool,
) -> None:
    if not isinstance(value, Mapping) or any(type(key) is not str for key in value):
        raise ValueError("record objects require string-keyed mappings")
    value_id = id(value)
    if value_id in active:
        raise ValueError("record values must be acyclic")
    actual = set(value)
    allowed = set(required) | set(optional)
    if actual - allowed or set(required) - actual:
        raise ValueError("record object has missing or unsupported fields")
    active.add(value_id)
    try:
        for name in required + optional:
            if name in value:
                _validate_declaration(
                    value[name],
                    _declared_field(registry, name),
                    registry,
                    active,
                    anchors,
                    allow_frozen=allow_frozen,
                )
        if stable_id_field is not None:
            stable_id = value[stable_id_field]
            if type(stable_id) is not str or not stable_id or "#" in stable_id:
                raise ValueError("stable IDs must be non-empty strings without '#'")
            if stable_id in anchors:
                raise ValueError("stable IDs must be unique within a record")
            anchors.add(stable_id)
    finally:
        active.remove(value_id)


def _validate_declaration(
    value: object,
    declaration: _FieldDeclaration,
    registry: Registry,
    active: set[int],
    anchors: set[str],
    *,
    allow_frozen: bool,
) -> None:
    kind = declaration.kind
    if kind == "string":
        if type(value) is not str:
            raise ValueError("record string fields require strings")
        return
    if kind == "enum":
        if type(value) is not str or value not in declaration.enum_values:
            raise ValueError("record enum fields require a declared value")
        return
    if kind == "reference":
        if type(value) is not str or not value:
            raise ValueError("record reference fields require non-empty strings")
        return
    if kind == "boolean":
        if type(value) is not bool:
            raise ValueError("record boolean fields require booleans")
        return
    if kind == "integer":
        if type(value) is not int:
            raise ValueError("record integer fields require integers")
        return
    if kind == "float":
        if type(value) is not float or not math.isfinite(value):
            raise ValueError("record float fields require finite floats")
        return
    if kind == "number":
        if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
            raise ValueError("record number fields require finite numbers")
        return
    if kind == "annotations":
        _validate_annotations(value, allow_frozen=allow_frozen)
        return
    if kind == "object":
        if declaration.object_type is None:
            raise ValueError("object field is missing its object type")
        object_type = registry.object_types.get(declaration.object_type)
        if object_type is None:
            raise ValueError("object field refers to an unknown object type")
        _validate_closed_mapping(
            value,
            required=object_type.required,
            optional=object_type.optional,
            registry=registry,
            active=active,
            anchors=anchors,
            stable_id_field=object_type.stable_id_field,
            allow_frozen=allow_frozen,
        )
        return
    if kind == "tagged_union":
        if declaration.union_type is None:
            raise ValueError("tagged union field is missing its union type")
        union = registry.tagged_unions.get(declaration.union_type)
        if union is None or not isinstance(value, Mapping):
            raise ValueError("tagged union fields require declared mappings")
        discriminator = value.get(union.discriminator)
        if type(discriminator) is not str:
            raise ValueError("tagged union discriminator must be a string")
        variant = union.variants.get(discriminator)
        if variant is None:
            raise ValueError("tagged union discriminator is unknown")
        _validate_closed_mapping(
            value,
            required=variant.required,
            optional=variant.optional,
            registry=registry,
            active=active,
            anchors=anchors,
            stable_id_field=None,
            allow_frozen=allow_frozen,
        )
        return
    if kind == "list":
        if not _is_sequence(value, allow_frozen=allow_frozen):
            raise ValueError("record list fields require declared YAML lists")
        sequence = cast(Sequence[object], value)
        if declaration.min_items is not None and len(sequence) < declaration.min_items:
            raise ValueError("record list contains too few items")
        if declaration.max_items is not None and len(sequence) > declaration.max_items:
            raise ValueError("record list contains too many items")
        value_id = id(value)
        if value_id in active:
            raise ValueError("record values must be acyclic")
        active.add(value_id)
        try:
            if declaration.item_type is not None:
                item_declaration: _FieldDeclaration = _named_field_type(
                    registry, declaration.item_type
                )
            elif declaration.item_kind is not None:
                item_declaration = FieldType("legacy-list-item", declaration.item_kind)
            else:
                raise ValueError("record list fields require a declared item type")
            for item in sequence:
                _validate_declaration(
                    item,
                    item_declaration,
                    registry,
                    active,
                    anchors,
                    allow_frozen=allow_frozen,
                )
            if declaration.unique_items:
                fingerprints = tuple(_strict_fingerprint(item) for item in sequence)
                if len(fingerprints) != len(set(fingerprints)):
                    raise ValueError("record list items must be unique")
        finally:
            active.remove(value_id)
        return
    raise ValueError("unsupported record field kind")


def validate_field_value(
    value: object,
    field: FieldSpec,
    registry: Registry,
    repo_path: str,
) -> None:
    """Validate one current or frozen value through its full named Registry type."""
    try:
        if type(field) is not FieldSpec or type(registry) is not Registry:
            raise TypeError("field and Registry declarations are required")
        _validate_declaration(
            value,
            field,
            registry,
            set(),
            set(),
            allow_frozen=True,
        )
    except AsgsError:
        raise
    except (
        AttributeError,
        KeyError,
        RuntimeError,
        TypeError,
        UnicodeError,
        ValueError,
    ):
        raise _invalid_record(repo_path) from None


def validate_value_kind(
    value: object,
    kind: str,
    item_kind: str | None,
    repo_path: str,
) -> None:
    """Keep the Registry v1 scalar/list wire validator as a compatibility wrapper."""
    try:
        if type(kind) is not str or (item_kind is not None and type(item_kind) is not str):
            raise TypeError("legacy field kinds must be strings")
        declaration = FieldType("legacy-field", kind, item_kind)
        _validate_declaration(
            value,
            declaration,
            Registry({}, {}, {}),
            set(),
            set(),
            allow_frozen=False,
        )
    except AsgsError:
        raise
    except (
        AttributeError,
        KeyError,
        RuntimeError,
        TypeError,
        UnicodeError,
        ValueError,
    ):
        raise _invalid_record(repo_path) from None


def stored_record_shape(
    record_type: RecordType,
    registry: Registry,
    metadata: ParsedRecordMetadata,
) -> StoredRecordShape:
    """Resolve the one stored business shape selected by a record's metadata."""
    if type(record_type) is not RecordType or type(registry) is not Registry:
        raise TypeError("record type and Registry declarations are required")
    if type(metadata) is not ParsedRecordMetadata:
        raise TypeError("parsed record metadata is required")
    if registry.format_version == 2 and metadata.state in {
        MetadataState.LEGACY_UNVERSIONED,
        MetadataState.LEGACY_REGISTRY,
    }:
        try:
            return record_type.legacy_read[metadata.effective_schema]
        except KeyError:
            raise ValueError("legacy record shape is not declared") from None
    return StoredRecordShape(record_type.required, record_type.optional)


def _field_type_specification(field_type: FieldType) -> FieldSpec:
    """Resolve a named item type without inheriting its enclosing list declaration."""
    return FieldSpec(
        name=field_type.name,
        type=field_type.name,
        kind=field_type.kind,
        item_kind=field_type.item_kind,
        enum_values=field_type.enum_values,
        item_type=field_type.item_type,
        object_type=field_type.object_type,
        union_type=field_type.union_type,
        target_types=field_type.target_types,
        anchor_mode=field_type.anchor_mode,
        min_items=field_type.min_items,
        max_items=field_type.max_items,
        unique_items=field_type.unique_items,
    )


def _reference_parts(raw_reference: str) -> tuple[str, str | None]:
    target_id, separator, anchor = raw_reference.partition("#")
    return target_id, anchor if separator and anchor else None


def _walk_reference_declaration(
    value: object,
    declaration: _FieldDeclaration,
    registry: Registry,
    path: str,
    source_id: str,
    active: set[int],
    found: list[ReferenceOccurrence],
) -> None:
    specification = (
        declaration
        if isinstance(declaration, FieldSpec)
        else _field_type_specification(declaration)
    )
    if specification.kind == "reference":
        if type(value) is str:
            target_id, anchor = _reference_parts(value)
            found.append(
                ReferenceOccurrence(
                    source_id=source_id,
                    field_path=path,
                    raw_reference=value,
                    target_id=target_id,
                    anchor=anchor,
                    field=specification,
                )
            )
        return

    if specification.kind == "object":
        if specification.object_type is None or not isinstance(value, Mapping):
            return
        object_type = registry.object_types.get(specification.object_type)
        if object_type is None:
            return
        value_id = id(value)
        if value_id in active:
            return
        active.add(value_id)
        try:
            for field_name in object_type.required + object_type.optional:
                if field_name not in value:
                    continue
                field = registry.fields.get(field_name)
                if type(field) is FieldSpec:
                    _walk_reference_declaration(
                        value[field_name],
                        field,
                        registry,
                        f"{path}.{field_name}",
                        source_id,
                        active,
                        found,
                    )
        finally:
            active.remove(value_id)
        return

    if specification.kind == "tagged_union":
        if specification.union_type is None or not isinstance(value, Mapping):
            return
        union = registry.tagged_unions.get(specification.union_type)
        if union is None:
            return
        discriminator = value.get(union.discriminator)
        if type(discriminator) is not str:
            return
        variant = union.variants.get(discriminator)
        if variant is None:
            return
        value_id = id(value)
        if value_id in active:
            return
        active.add(value_id)
        try:
            for field_name in variant.required + variant.optional:
                if field_name not in value:
                    continue
                field = registry.fields.get(field_name)
                if type(field) is FieldSpec:
                    _walk_reference_declaration(
                        value[field_name],
                        field,
                        registry,
                        f"{path}.{field_name}",
                        source_id,
                        active,
                        found,
                    )
        finally:
            active.remove(value_id)
        return

    if specification.kind != "list" or type(value) not in (list, tuple):
        return
    if specification.item_type is not None:
        item_declaration: _FieldDeclaration = _named_field_type(registry, specification.item_type)
    elif specification.item_kind is not None:
        item_declaration = FieldType(
            name=f"{specification.name}-item",
            kind=specification.item_kind,
        )
    else:
        return
    value_id = id(value)
    if value_id in active:
        return
    active.add(value_id)
    try:
        for index, item in enumerate(cast(Sequence[object], value)):
            _walk_reference_declaration(
                item,
                item_declaration,
                registry,
                f"{path}[{index}]",
                source_id,
                active,
                found,
            )
    finally:
        active.remove(value_id)


def iter_reference_occurrences(
    data: Mapping[str, object],
    record_type: RecordType,
    registry: Registry,
    *,
    metadata: ParsedRecordMetadata,
) -> tuple[ReferenceOccurrence, ...]:
    """Return every declared reference occurrence in active stored-shape order."""
    if not isinstance(data, Mapping):
        raise TypeError("record data must be a mapping")
    source_id = data.get("id")
    if type(source_id) is not str or not source_id:
        raise ValueError("record id must be a non-empty string")
    shape = stored_record_shape(record_type, registry, metadata)
    found: list[ReferenceOccurrence] = []
    for field_name in shape.required + shape.optional:
        if field_name not in data:
            continue
        field = registry.fields.get(field_name)
        if type(field) is FieldSpec:
            _walk_reference_declaration(
                data[field_name],
                field,
                registry,
                field_name,
                source_id,
                set(),
                found,
            )
    return tuple(found)


def _invalid_typed_reference(
    occurrence: ReferenceOccurrence,
    repo_path: str,
    reason: str,
    *,
    target_id: str | None = None,
) -> AsgsError:
    details: dict[str, object] = {
        "record": repo_path,
        "source_id": occurrence.source_id,
        "field_path": occurrence.field_path,
        "reference": occurrence.raw_reference,
        "reason": reason,
    }
    if target_id is not None:
        details["target_id"] = target_id
    return AsgsError(
        ErrorCode.INVALID_REFERENCE,
        "Invalid ASGS typed reference.",
        details=details,
    )


def validate_reference_occurrence(
    occurrence: ReferenceOccurrence,
    records: RecordSet,
    registry: Registry,
    source_repo_path: str,
    *,
    anchor_cache: dict[str, frozenset[str]] | None = None,
) -> None:
    """Validate one occurrence against one in-memory record-set view."""
    raw_reference = occurrence.raw_reference
    target_id, separator, anchor_value = raw_reference.partition("#")

    if registry.format_version == 1:
        if target_id not in records.by_id:
            raise AsgsError(
                ErrorCode.REFERENCE_VIOLATION,
                "ASGS record reference violation.",
                details={
                    "record_id": occurrence.source_id,
                    "references": [
                        {
                            "source_id": occurrence.source_id,
                            "field_path": occurrence.field_path,
                            "raw_reference": raw_reference,
                        }
                    ],
                },
            )
        return

    malformed = (
        not target_id or raw_reference.count("#") > 1 or (bool(separator) and not anchor_value)
    )
    if malformed:
        reliable_target = target_id if target_id and raw_reference.count("#") <= 1 else None
        raise _invalid_typed_reference(
            occurrence,
            source_repo_path,
            "malformed",
            target_id=reliable_target,
        )
    anchor = anchor_value if separator else None
    target = records.by_id.get(target_id)
    if target is None:
        raise _invalid_typed_reference(
            occurrence,
            source_repo_path,
            "target_missing",
            target_id=target_id,
        )
    if target.type not in occurrence.field.target_types:
        raise AsgsError(
            ErrorCode.REFERENCE_TYPE_MISMATCH,
            "ASGS reference target type does not match its declaration.",
            details={
                "record": source_repo_path,
                "source_id": occurrence.source_id,
                "field_path": occurrence.field_path,
                "reference": raw_reference,
                "target_id": target_id,
                "expected_types": tuple(sorted(occurrence.field.target_types)),
                "actual_type": target.type,
            },
        )
    if occurrence.field.anchor_mode == "forbidden" and anchor is not None:
        raise _invalid_typed_reference(
            occurrence,
            source_repo_path,
            "anchor_forbidden",
            target_id=target_id,
        )
    if occurrence.field.anchor_mode == "required" and anchor is None:
        raise AsgsError(
            ErrorCode.REFERENCE_ANCHOR_MISSING,
            "ASGS reference requires a stable anchor.",
            details={
                "record": source_repo_path,
                "source_id": occurrence.source_id,
                "field_path": occurrence.field_path,
                "reference": raw_reference,
                "target_id": target_id,
                "anchor": None,
                "reason": "required",
            },
        )
    if anchor is None:
        return
    anchors = anchor_cache.get(target_id) if anchor_cache is not None else None
    if anchors is None:
        target_record_type = registry.record_types.get(target.type)
        if target_record_type is None:
            raise ValueError("reference target record type is not declared")
        target_metadata = parse_record_metadata(target.data)
        anchors = collect_stable_anchors(
            target.data,
            target_record_type,
            registry,
            target.repo_path,
            metadata=target_metadata,
        )
        if anchor_cache is not None:
            anchor_cache[target_id] = anchors
    if anchor not in anchors:
        raise AsgsError(
            ErrorCode.REFERENCE_ANCHOR_MISSING,
            "ASGS reference stable anchor does not exist.",
            details={
                "record": source_repo_path,
                "source_id": occurrence.source_id,
                "field_path": occurrence.field_path,
                "reference": raw_reference,
                "target_id": target_id,
                "anchor": anchor,
                "reason": "not_found",
            },
        )


def _validated_record_anchors(
    data: Mapping[str, object],
    record_type: RecordType,
    registry: Registry,
    repo_path: str,
    *,
    metadata: ParsedRecordMetadata,
    operation: str | None,
) -> frozenset[str]:
    if any(type(key) is not str for key in data):
        raise ValueError("record keys must be strings")
    shape = stored_record_shape(record_type, registry, metadata)
    actual = set(data)
    allowed = set(shape.required) | set(shape.optional) | {"_meta"}
    if actual - allowed:
        raise ValueError("record has unsupported fields")
    if data.get("type") != record_type.name:
        raise ValueError("record type does not match its declaration")

    missing = set(shape.required) - actual
    if metadata.state is MetadataState.LEGACY_INCOMPLETE:
        if metadata.meta is None or metadata.meta.missing_fields is None:
            raise ValueError("incomplete record metadata is missing its field list")
        if missing != set(metadata.meta.missing_fields):
            raise ValueError("incomplete record missing fields do not match its shape")
    elif missing:
        raise ValueError("record is missing required fields")

    if (
        registry.format_version == 2
        and (
            operation == "create"
            or metadata.state in {MetadataState.STRICT, MetadataState.LEGACY_INCOMPLETE}
        )
        and type(data.get("id")) is str
        and "#" in cast(str, data["id"])
    ):
        raise ValueError("versioned record IDs must not contain '#'")

    if metadata.state is MetadataState.STRICT and operation is not None:
        required_for_operation = record_type.required_by_operation.get(operation, ())
        if any(name not in actual for name in required_for_operation):
            raise ValueError("record is missing operation-required fields")

    anchors: set[str] = set()
    active: set[int] = set()
    for name in shape.required + shape.optional:
        if name in data:
            _validate_declaration(
                data[name],
                _declared_field(registry, name),
                registry,
                active,
                anchors,
                allow_frozen=True,
            )
    return frozenset(anchors)


def collect_stable_anchors(
    data: Mapping[str, object],
    record_type: RecordType,
    registry: Registry,
    repo_path: str,
    *,
    metadata: ParsedRecordMetadata,
) -> frozenset[str]:
    """Validate one stored record and return all nested stable object IDs."""
    try:
        if not isinstance(data, Mapping):
            raise TypeError("record data must be a mapping")
        return _validated_record_anchors(
            data,
            record_type,
            registry,
            repo_path,
            metadata=metadata,
            operation=None,
        )
    except AsgsError:
        raise
    except (
        AttributeError,
        KeyError,
        RuntimeError,
        TypeError,
        UnicodeError,
        ValueError,
    ):
        raise _invalid_record(repo_path) from None


def validate_record_shape(
    data: Mapping[str, object],
    record_type: RecordType,
    registry: Registry,
    repo_path: str,
    *,
    metadata: ParsedRecordMetadata,
    operation: str | None = None,
) -> None:
    """Validate one record's active stored shape and all recursively typed values."""
    try:
        if not isinstance(data, Mapping):
            raise TypeError("record data must be a mapping")
        _validated_record_anchors(
            data,
            record_type,
            registry,
            repo_path,
            metadata=metadata,
            operation=operation,
        )
    except AsgsError:
        raise
    except (
        AttributeError,
        KeyError,
        RuntimeError,
        TypeError,
        UnicodeError,
        ValueError,
    ):
        raise _invalid_record(repo_path) from None


__all__ = [
    "ReferenceOccurrence",
    "collect_stable_anchors",
    "iter_reference_occurrences",
    "stored_record_shape",
    "validate_field_value",
    "validate_reference_occurrence",
    "validate_record_shape",
    "validate_value_kind",
]
