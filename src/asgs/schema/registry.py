"""Load the project-owned field registry."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext
from asgs.schema.models import (
    FieldSpec,
    FieldType,
    ObjectType,
    RecordType,
    Registry,
    StoredRecordShape,
    TaggedUnionType,
    TaggedUnionVariant,
    _RECORD_SEMANTIC_MAX_LENGTH,
)


class _DuplicateKeySafeLoader(yaml.SafeLoader):  # type: ignore[misc]
    """Safe YAML loader that treats duplicate mapping keys as invalid input."""


def _construct_unique_mapping(
    loader: _DuplicateKeySafeLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[object, object]:
    loader.flatten_mapping(node)
    mapping: dict[object, object] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "found duplicate key",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_DuplicateKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)

_FIELD_TYPES_FILE = "field-types.yaml"
_FIELDS_FILE = "fields.yaml"
_SYSTEM_METADATA_FIELD = "_meta"
_V1_REGISTRY_VERSION = 1
_V2_REGISTRY_VERSION = 2
_V1_ALLOWED_KINDS = frozenset(
    {"annotations", "boolean", "float", "integer", "list", "number", "reference", "string"}
)
_V2_SCALAR_KINDS = frozenset({"annotations", "boolean", "float", "integer", "number", "string"})
_ANCHOR_MODES = frozenset({"forbidden", "optional", "required"})
_LEGACY_UNVERSIONED = "legacy/unversioned"
_LEGACY_REGISTRY = "asgs-record/legacy-registry/v0"
_RECORD_TYPE_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9._-]*\Z", re.ASCII)


def _invalid_registry(path: Path | str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_REGISTRY,
        "Invalid ASGS field registry.",
        details={"registry": str(path)},
    )


def _require_mapping(value: object) -> Mapping[object, object]:
    if not isinstance(value, Mapping):
        raise ValueError("registry section must be a mapping")
    return value


def _require_string(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("registry value must be a string")
    return value


_RECORD_SEMANTIC_KEYS = ("purpose", "when_to_create", "lifecycle")


def _load_optional_semantic_text(specification: Mapping[object, object], key: str) -> str | None:
    """Load one optional record-type semantic field (PRD 5.1) or ``None``.

    The field is optional; when present it must be a non-empty string within the
    shared length cap. Existing registries without the fields stay loadable.
    """
    value = specification.get(key)
    if value is None:
        return None
    if type(value) is not str or not value.strip():
        raise ValueError(f"{key} must be a non-empty string")
    if len(value) > _RECORD_SEMANTIC_MAX_LENGTH:
        raise ValueError(f"{key} must be at most {_RECORD_SEMANTIC_MAX_LENGTH} characters")
    return value


def _validate_keys(value: Mapping[object, object], allowed: set[str], required: set[str]) -> None:
    if any(not isinstance(key, str) for key in value):
        raise ValueError("registry mapping keys must be strings")
    actual = set(value)
    if actual - allowed or required - actual:
        raise ValueError("registry mapping has unsupported or missing keys")


def _load_yaml_bytes(raw_bytes: bytes) -> object:
    return yaml.load(raw_bytes.decode("utf-8"), Loader=_DuplicateKeySafeLoader)


def _load_unique_strings(
    value: object,
    *,
    non_empty: bool = False,
    reject_empty_items: bool = False,
) -> tuple[str, ...]:
    if type(value) is not list:
        raise ValueError("registry values must be a list")
    items = tuple(_require_string(item) for item in value)
    if (
        (non_empty and not items)
        or len(items) != len(set(items))
        or (reject_empty_items and any(not item for item in items))
    ):
        raise ValueError("registry string list is empty or contains invalid duplicates")
    return items


def _load_field_names(value: object, field_names: set[str]) -> tuple[str, ...]:
    names = _load_unique_strings(value)
    if any(not name or name == _SYSTEM_METADATA_FIELD or name not in field_names for name in names):
        raise ValueError("record fields must be unique declared fields")
    return names


def _matching_registry_version(field_types_document: object, fields_document: object) -> int:
    types_mapping = _require_mapping(field_types_document)
    fields_mapping = _require_mapping(fields_document)
    types_version = types_mapping.get("version")
    fields_version = fields_mapping.get("version")
    if (
        type(types_version) is not int
        or type(fields_version) is not int
        or types_version != fields_version
        or types_version not in {_V1_REGISTRY_VERSION, _V2_REGISTRY_VERSION}
    ):
        raise ValueError("unsupported or mismatched registry version")
    return types_version


def _load_field_types_v1(value: object) -> dict[str, FieldType]:
    document = _require_mapping(value)
    _validate_keys(document, {"version", "types"}, {"version", "types"})
    if type(document["version"]) is not int or document["version"] != _V1_REGISTRY_VERSION:
        raise ValueError("unsupported registry version")
    type_definitions = _require_mapping(document["types"])
    field_types: dict[str, FieldType] = {}
    for name, definition in type_definitions.items():
        type_name = _require_string(name)
        if not type_name or type_name in field_types:
            raise ValueError("duplicate or empty field type name")
        specification = _require_mapping(definition)
        _validate_keys(specification, {"kind", "item_kind"}, {"kind"})
        kind = _require_string(specification["kind"])
        if kind not in _V1_ALLOWED_KINDS:
            raise ValueError("unsupported field kind")
        item_kind_value = specification.get("item_kind")
        if kind == "list":
            item_kind = _require_string(item_kind_value)
            if item_kind not in _V1_ALLOWED_KINDS:
                raise ValueError("unsupported list item kind")
        elif item_kind_value is not None or "item_kind" in specification:
            raise ValueError("only list field types may define item_kind")
        else:
            item_kind = None
        field_types[type_name] = FieldType(type_name, kind, item_kind)
    return field_types


def _load_fields_and_records_v1(
    value: object, field_types: Mapping[str, FieldType]
) -> tuple[dict[str, FieldSpec], dict[str, RecordType]]:
    document = _require_mapping(value)
    _validate_keys(
        document, {"version", "fields", "record_types"}, {"version", "fields", "record_types"}
    )
    if type(document["version"]) is not int or document["version"] != _V1_REGISTRY_VERSION:
        raise ValueError("unsupported registry version")
    field_definitions = _require_mapping(document["fields"])
    fields: dict[str, FieldSpec] = {}
    for name, definition in field_definitions.items():
        field_name = _require_string(name)
        if not field_name or field_name == _SYSTEM_METADATA_FIELD or field_name in fields:
            raise ValueError("duplicate or empty field name")
        specification = _require_mapping(definition)
        _validate_keys(specification, {"type"}, {"type"})
        type_name = _require_string(specification["type"])
        try:
            field_type = field_types[type_name]
        except KeyError:
            raise ValueError("unknown field type") from None
        fields[field_name] = FieldSpec(field_name, type_name, field_type.kind, field_type.item_kind)

    record_definitions = _require_mapping(document["record_types"])
    record_types: dict[str, RecordType] = {}
    for name, definition in record_definitions.items():
        record_name = _require_string(name)
        if not record_name or record_name in record_types:
            raise ValueError("duplicate or empty record type name")
        specification = _require_mapping(definition)
        _validate_keys(
            specification,
            {"required", "optional", *_RECORD_SEMANTIC_KEYS},
            {"required", "optional"},
        )
        required = _load_field_names(specification["required"], set(fields))
        optional = _load_field_names(specification["optional"], set(fields))
        if set(required) & set(optional):
            raise ValueError("record fields cannot be required and optional")
        record_types[record_name] = RecordType(
            record_name,
            required,
            optional,
            purpose=_load_optional_semantic_text(specification, "purpose"),
            when_to_create=_load_optional_semantic_text(specification, "when_to_create"),
            lifecycle=_load_optional_semantic_text(specification, "lifecycle"),
        )
    return fields, record_types


# Kept as private compatibility aliases for existing in-process callers. New code must
# use ``load_registry_bytes`` so version matching remains centralized.
def _load_field_types(value: object) -> dict[str, FieldType]:
    return _load_field_types_v1(value)


def _load_fields_and_records(
    value: object, field_types: Mapping[str, FieldType]
) -> tuple[dict[str, FieldSpec], dict[str, RecordType]]:
    return _load_fields_and_records_v1(value, field_types)


def _load_registry_v1(field_types_document: object, fields_document: object) -> Registry:
    field_types = _load_field_types_v1(field_types_document)
    fields, record_types = _load_fields_and_records_v1(fields_document, field_types)
    return Registry(field_types, fields, record_types)


def _load_non_negative_integer(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("list bounds must be non-negative integers")
    return value


def _load_field_types_v2(value: object) -> dict[str, FieldType]:
    document = _require_mapping(value)
    _validate_keys(document, {"version", "types"}, {"version", "types"})
    if type(document["version"]) is not int or document["version"] != _V2_REGISTRY_VERSION:
        raise ValueError("unsupported registry version")
    definitions = _require_mapping(document["types"])
    field_types: dict[str, FieldType] = {}
    for raw_name, raw_definition in definitions.items():
        name = _require_string(raw_name)
        if not name or name in field_types:
            raise ValueError("duplicate or empty field type name")
        specification = _require_mapping(raw_definition)
        if "kind" not in specification:
            raise ValueError("field type kind is required")
        kind = _require_string(specification["kind"])
        enum_values: tuple[str, ...] = ()
        item_type: str | None = None
        object_type: str | None = None
        union_type: str | None = None
        target_types: tuple[str, ...] = ()
        anchor_mode = "forbidden"
        min_items: int | None = None
        max_items: int | None = None
        unique_items = False
        if kind in _V2_SCALAR_KINDS:
            _validate_keys(specification, {"kind"}, {"kind"})
        elif kind == "enum":
            _validate_keys(specification, {"kind", "values"}, {"kind", "values"})
            enum_values = _load_unique_strings(specification["values"], non_empty=True)
        elif kind == "object":
            _validate_keys(specification, {"kind", "object_type"}, {"kind", "object_type"})
            object_type = _require_string(specification["object_type"])
        elif kind == "tagged_union":
            _validate_keys(specification, {"kind", "union_type"}, {"kind", "union_type"})
            union_type = _require_string(specification["union_type"])
        elif kind == "reference":
            _validate_keys(
                specification,
                {"kind", "target_types", "anchor_mode"},
                {"kind", "target_types", "anchor_mode"},
            )
            target_types = _load_unique_strings(
                specification["target_types"], non_empty=True, reject_empty_items=True
            )
            anchor_mode = _require_string(specification["anchor_mode"])
            if anchor_mode not in _ANCHOR_MODES:
                raise ValueError("unsupported reference anchor mode")
        elif kind == "list":
            _validate_keys(
                specification,
                {"kind", "item_type", "min_items", "max_items", "unique_items"},
                {"kind", "item_type"},
            )
            item_type = _require_string(specification["item_type"])
            min_items = _load_non_negative_integer(specification.get("min_items", 0))
            if "max_items" in specification:
                max_items = _load_non_negative_integer(specification["max_items"])
            unique_items_value = specification.get("unique_items", False)
            if type(unique_items_value) is not bool:
                raise ValueError("unique_items must be a boolean")
            unique_items = unique_items_value
            if max_items is not None and max_items < min_items:
                raise ValueError("max_items must not be less than min_items")
        else:
            raise ValueError("unsupported field kind")
        field_types[name] = FieldType(
            name=name,
            kind=kind,
            enum_values=enum_values,
            item_type=item_type,
            object_type=object_type,
            union_type=union_type,
            target_types=target_types,
            anchor_mode=anchor_mode,
            min_items=min_items,
            max_items=max_items,
            unique_items=unique_items,
        )
    return field_types


def _field_spec(name: str, type_name: str, field_type: FieldType) -> FieldSpec:
    return FieldSpec(
        name=name,
        type=type_name,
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


def _load_fields_v2(value: object, field_types: Mapping[str, FieldType]) -> dict[str, FieldSpec]:
    definitions = _require_mapping(value)
    fields: dict[str, FieldSpec] = {}
    for raw_name, raw_definition in definitions.items():
        name = _require_string(raw_name)
        if not name or name == _SYSTEM_METADATA_FIELD or name in fields:
            raise ValueError("duplicate, empty, or reserved field name")
        specification = _require_mapping(raw_definition)
        _validate_keys(specification, {"type"}, {"type"})
        type_name = _require_string(specification["type"])
        try:
            field_type = field_types[type_name]
        except KeyError:
            raise ValueError("unknown field type") from None
        fields[name] = _field_spec(name, type_name, field_type)
    return fields


def _load_object_types_v2(value: object, fields: Mapping[str, FieldSpec]) -> dict[str, ObjectType]:
    definitions = _require_mapping(value)
    object_types: dict[str, ObjectType] = {}
    for raw_name, raw_definition in definitions.items():
        name = _require_string(raw_name)
        if not name or name in object_types:
            raise ValueError("duplicate or empty object type name")
        specification = _require_mapping(raw_definition)
        _validate_keys(
            specification,
            {"required", "optional", "stable_id_field"},
            {"required", "optional"},
        )
        required = _load_field_names(specification["required"], set(fields))
        optional = _load_field_names(specification["optional"], set(fields))
        if set(required) & set(optional):
            raise ValueError("object fields cannot be required and optional")
        stable_id_field: str | None = None
        if "stable_id_field" in specification:
            stable_id_field = _require_string(specification["stable_id_field"])
            if stable_id_field not in required or fields[stable_id_field].kind not in {
                "string",
                "enum",
            }:
                raise ValueError("stable ID must be a required string or enum field")
        object_types[name] = ObjectType(name, required, optional, stable_id_field)
    return object_types


def _load_tagged_unions_v2(
    value: object, fields: Mapping[str, FieldSpec]
) -> dict[str, TaggedUnionType]:
    definitions = _require_mapping(value)
    tagged_unions: dict[str, TaggedUnionType] = {}
    for raw_name, raw_definition in definitions.items():
        name = _require_string(raw_name)
        if not name or name in tagged_unions:
            raise ValueError("duplicate or empty tagged union name")
        specification = _require_mapping(raw_definition)
        _validate_keys(
            specification,
            {"discriminator", "variants"},
            {"discriminator", "variants"},
        )
        discriminator = _require_string(specification["discriminator"])
        if discriminator not in fields or fields[discriminator].kind not in {"string", "enum"}:
            raise ValueError("tagged union discriminator must be a string or enum field")
        variant_definitions = _require_mapping(specification["variants"])
        if not variant_definitions:
            raise ValueError("tagged union variants must not be empty")
        variants: dict[str, TaggedUnionVariant] = {}
        for raw_tag, raw_variant in variant_definitions.items():
            tag = _require_string(raw_tag)
            if not tag or tag in variants:
                raise ValueError("duplicate or empty tagged union variant")
            variant_specification = _require_mapping(raw_variant)
            _validate_keys(
                variant_specification,
                {"required", "optional"},
                {"required", "optional"},
            )
            required = _load_field_names(variant_specification["required"], set(fields))
            optional = _load_field_names(variant_specification["optional"], set(fields))
            if set(required) & set(optional) or discriminator not in required:
                raise ValueError("tagged union variants require a disjoint discriminator")
            variants[tag] = TaggedUnionVariant(tag, required, optional)
        discriminator_field = fields[discriminator]
        if discriminator_field.kind == "enum" and set(discriminator_field.enum_values) != set(
            variants
        ):
            raise ValueError("enum discriminator values must match tagged union variants")
        tagged_unions[name] = TaggedUnionType(name, discriminator, variants)
    return tagged_unions


def _load_stored_record_shape(value: object, fields: Mapping[str, FieldSpec]) -> StoredRecordShape:
    specification = _require_mapping(value)
    _validate_keys(specification, {"required", "optional"}, {"required", "optional"})
    required = _load_field_names(specification["required"], set(fields))
    optional = _load_field_names(specification["optional"], set(fields))
    if set(required) & set(optional) or required[:2] != ("id", "type"):
        raise ValueError("legacy record shapes require disjoint id/type fields")
    return StoredRecordShape(required, optional)


def _load_record_types_v2(value: object, fields: Mapping[str, FieldSpec]) -> dict[str, RecordType]:
    definitions = _require_mapping(value)
    record_types: dict[str, RecordType] = {}
    for raw_name, raw_definition in definitions.items():
        name = _require_string(raw_name)
        if not _RECORD_TYPE_TOKEN.fullmatch(name) or name in record_types:
            raise ValueError("invalid record type name")
        specification = _require_mapping(raw_definition)
        _validate_keys(
            specification,
            {
                "schema",
                "required",
                "optional",
                "computed",
                "required_by_operation",
                *_RECORD_SEMANTIC_KEYS,
            },
            {"schema", "required", "optional"},
        )
        required = _load_field_names(specification["required"], set(fields))
        optional = _load_field_names(specification["optional"], set(fields))
        computed = _load_field_names(specification.get("computed", []), set(fields))
        if (
            set(required) & set(optional)
            or set(required) & set(computed)
            or set(optional) & set(computed)
            or required[:2] != ("id", "type")
            or fields["id"].kind != "string"
            or fields["type"].kind != "string"
        ):
            raise ValueError("record shape must use disjoint string id/type fields")

        operation_value = specification.get("required_by_operation", {})
        operation_mapping = _require_mapping(operation_value)
        _validate_keys(operation_mapping, {"create", "update"}, set())
        required_by_operation: dict[str, tuple[str, ...]] = {}
        for raw_operation, raw_fields in operation_mapping.items():
            operation = _require_string(raw_operation)
            names = _load_field_names(raw_fields, set(fields))
            if any(field_name not in optional for field_name in names):
                raise ValueError("operation-required fields must be optional stored fields")
            required_by_operation[operation] = names

        schema = _require_mapping(specification["schema"])
        _validate_keys(
            schema,
            {"current", "legacy_read", "transitional"},
            {"current", "legacy_read"},
        )
        current_schema = _require_string(schema["current"])
        if current_schema != f"asgs-record/{name}/v1":
            raise ValueError("current schema does not match record type")
        transitional_schema: str | None = None
        if "transitional" in schema:
            transitional_schema = _require_string(schema["transitional"])
            if transitional_schema != f"asgs-record/{name}/legacy-incomplete/v0":
                raise ValueError("transitional schema does not match record type")
        legacy_definitions = _require_mapping(schema["legacy_read"])
        _validate_keys(legacy_definitions, {_LEGACY_UNVERSIONED, _LEGACY_REGISTRY}, set())
        legacy_read: dict[str, StoredRecordShape] = {}
        for raw_profile, raw_shape in legacy_definitions.items():
            profile = _require_string(raw_profile)
            legacy_read[profile] = _load_stored_record_shape(raw_shape, fields)
        if _LEGACY_UNVERSIONED in legacy_read:
            if _LEGACY_REGISTRY not in legacy_read or (
                legacy_read[_LEGACY_UNVERSIONED] != legacy_read[_LEGACY_REGISTRY]
            ):
                raise ValueError("unversioned and legacy-registry shapes must match")

        record_types[name] = RecordType(
            name=name,
            required=required,
            optional=optional,
            computed=computed,
            required_by_operation=required_by_operation,
            current_schema=current_schema,
            legacy_read=legacy_read,
            transitional_schema=transitional_schema,
            purpose=_load_optional_semantic_text(specification, "purpose"),
            when_to_create=_load_optional_semantic_text(specification, "when_to_create"),
            lifecycle=_load_optional_semantic_text(specification, "lifecycle"),
        )
    return record_types


def _validate_v2_named_type_references(
    field_types: Mapping[str, FieldType],
    object_types: Mapping[str, ObjectType],
    tagged_unions: Mapping[str, TaggedUnionType],
    record_types: Mapping[str, RecordType],
) -> None:
    for field_type in field_types.values():
        if field_type.kind == "list" and field_type.item_type not in field_types:
            raise ValueError("unknown list item type")
        if field_type.kind == "object" and field_type.object_type not in object_types:
            raise ValueError("unknown object type")
        if field_type.kind == "tagged_union" and field_type.union_type not in tagged_unions:
            raise ValueError("unknown tagged union type")
        if field_type.kind == "reference" and any(
            target_type not in record_types for target_type in field_type.target_types
        ):
            raise ValueError("unknown reference target type")


def _structural_children(
    field_type: FieldType,
    field_types: Mapping[str, FieldType],
    fields: Mapping[str, FieldSpec],
    object_types: Mapping[str, ObjectType],
    tagged_unions: Mapping[str, TaggedUnionType],
) -> tuple[str, ...]:
    if field_type.kind == "list":
        if field_type.item_type is None:
            raise ValueError("list item type is required")
        return (field_type.item_type,)
    if field_type.kind == "object":
        if field_type.object_type is None:
            raise ValueError("object type is required")
        object_type = object_types[field_type.object_type]
        return tuple(fields[name].type for name in object_type.required + object_type.optional)
    if field_type.kind == "tagged_union":
        if field_type.union_type is None:
            raise ValueError("tagged union type is required")
        tagged_union = tagged_unions[field_type.union_type]
        names = tuple(
            field_name
            for variant in tagged_union.variants.values()
            for field_name in variant.required + variant.optional
        )
        return tuple(fields[name].type for name in names)
    return ()


def _validate_v2_structural_cycles(
    field_types: Mapping[str, FieldType],
    fields: Mapping[str, FieldSpec],
    object_types: Mapping[str, ObjectType],
    tagged_unions: Mapping[str, TaggedUnionType],
) -> None:
    states: dict[str, int] = {}

    def visit(name: str) -> None:
        state = states.get(name, 0)
        if state == 1:
            raise ValueError("recursive registry value schema")
        if state == 2:
            return
        states[name] = 1
        for child in _structural_children(
            field_types[name], field_types, fields, object_types, tagged_unions
        ):
            visit(child)
        states[name] = 2

    for name in field_types:
        visit(name)


def _load_registry_v2(field_types_document: object, fields_document: object) -> Registry:
    field_types = _load_field_types_v2(field_types_document)
    document = _require_mapping(fields_document)
    _validate_keys(
        document,
        {"version", "fields", "object_types", "tagged_unions", "record_types"},
        {"version", "fields", "object_types", "tagged_unions", "record_types"},
    )
    if type(document["version"]) is not int or document["version"] != _V2_REGISTRY_VERSION:
        raise ValueError("unsupported registry version")
    fields = _load_fields_v2(document["fields"], field_types)
    object_types = _load_object_types_v2(document["object_types"], fields)
    tagged_unions = _load_tagged_unions_v2(document["tagged_unions"], fields)
    record_types = _load_record_types_v2(document["record_types"], fields)
    _validate_v2_named_type_references(field_types, object_types, tagged_unions, record_types)
    _validate_v2_structural_cycles(field_types, fields, object_types, tagged_unions)
    return Registry(
        field_types,
        fields,
        record_types,
        _V2_REGISTRY_VERSION,
        object_types,
        tagged_unions,
    )


def load_registry_bytes(
    field_types_bytes: bytes,
    fields_bytes: bytes,
    *,
    repo_registry_root: str,
) -> Registry:
    """Load and validate one registry from its committed YAML blobs."""
    try:
        field_types_document = _load_yaml_bytes(field_types_bytes)
        fields_document = _load_yaml_bytes(fields_bytes)
        version = _matching_registry_version(field_types_document, fields_document)
        if version == _V1_REGISTRY_VERSION:
            return _load_registry_v1(field_types_document, fields_document)
        if version == _V2_REGISTRY_VERSION:
            return _load_registry_v2(field_types_document, fields_document)
        raise ValueError("unsupported registry version")
    except (
        AttributeError,
        KeyError,
        OSError,
        RuntimeError,
        TypeError,
        UnicodeError,
        ValueError,
        yaml.YAMLError,
    ):
        raise _invalid_registry(repo_registry_root) from None


def load_registry(context: ProjectContext) -> Registry:
    """Load and validate the field registry owned by ``context``'s project."""
    try:
        registry_path = context.state_root / "registry"
        field_types_bytes = (registry_path / _FIELD_TYPES_FILE).read_bytes()
        fields_bytes = (registry_path / _FIELDS_FILE).read_bytes()
    except (
        AttributeError,
        KeyError,
        OSError,
        RuntimeError,
        TypeError,
        UnicodeError,
        ValueError,
    ):
        try:
            registry_path
        except UnboundLocalError:
            registry_path = Path(".agent-state") / "registry"
        raise _invalid_registry(registry_path) from None
    return load_registry_bytes(
        field_types_bytes,
        fields_bytes,
        repo_registry_root=str(registry_path),
    )
