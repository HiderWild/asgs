"""Immutable models for the project-owned field registry."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field as dataclass_field
from types import MappingProxyType

from asgs.errors import AsgsError, ErrorCode


def _require_string(value: object, field: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{field} must be a string")
    return value


def _require_optional_string(value: object, field: str) -> str | None:
    if value is not None and type(value) is not str:
        raise TypeError(f"{field} must be a string or None")
    return value


_RECORD_SEMANTIC_MAX_LENGTH = 200
"""Length cap for the optional per-type semantic metadata fields (PRD 5.1)."""


def _freeze_field_names(value: object, field: str) -> tuple[str, ...]:
    if isinstance(value, str):
        raise TypeError(f"{field} must be an iterable of strings")
    try:
        names: tuple[object, ...] = tuple(value)  # type: ignore[arg-type]
    except TypeError:
        raise TypeError(f"{field} must be an iterable of strings") from None
    if any(type(name) is not str for name in names):
        raise TypeError(f"{field} must contain only strings")
    return tuple(str(name) for name in names)


def _freeze_named_shapes(value: object, field: str) -> Mapping[str, StoredRecordShape]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{field} must be a mapping")
    frozen: dict[str, StoredRecordShape] = {}
    for name, shape in value.items():
        if type(name) is not str or type(shape) is not StoredRecordShape:
            raise TypeError(f"{field} must map strings to StoredRecordShape values")
        frozen[name] = shape
    return MappingProxyType(frozen)


def _deep_freeze(value: object, active_ids: set[int] | None = None) -> object:
    if type(value) in (type(None), bool, int, float, str):
        return value
    if not isinstance(value, (Mapping, list, tuple, set, frozenset)):
        raise TypeError("unsupported raw extension value")
    if active_ids is None:
        active_ids = set()
    value_id = id(value)
    if value_id in active_ids:
        raise TypeError("raw extension values must not be cyclic")
    active_ids.add(value_id)
    try:
        if isinstance(value, Mapping):
            frozen_mapping: dict[object, object] = {}
            for key, item in value.items():
                frozen_mapping[_deep_freeze(key, active_ids)] = _deep_freeze(item, active_ids)
            return MappingProxyType(frozen_mapping)
        if isinstance(value, (list, tuple)):
            return tuple(_deep_freeze(item, active_ids) for item in value)
        return frozenset(_deep_freeze(item, active_ids) for item in value)
    finally:
        active_ids.remove(value_id)


@dataclass(frozen=True)
class FieldType:
    """The reusable defaults associated with a named field type."""

    name: str
    kind: str
    item_kind: str | None = None
    enum_values: tuple[str, ...] = ()
    item_type: str | None = None
    object_type: str | None = None
    union_type: str | None = None
    target_types: tuple[str, ...] = ()
    anchor_mode: str = "forbidden"
    min_items: int | None = None
    max_items: int | None = None
    unique_items: bool = False

    def __post_init__(self) -> None:
        _require_string(self.name, "name")
        _require_string(self.kind, "kind")
        _require_optional_string(self.item_kind, "item_kind")
        object.__setattr__(
            self, "enum_values", _freeze_field_names(self.enum_values, "enum_values")
        )
        _require_optional_string(self.item_type, "item_type")
        _require_optional_string(self.object_type, "object_type")
        _require_optional_string(self.union_type, "union_type")
        object.__setattr__(
            self, "target_types", _freeze_field_names(self.target_types, "target_types")
        )
        _require_string(self.anchor_mode, "anchor_mode")
        for field_name, value in (
            ("min_items", self.min_items),
            ("max_items", self.max_items),
        ):
            if value is not None and type(value) is not int:
                raise TypeError(f"{field_name} must be an integer or None")
        if type(self.unique_items) is not bool:
            raise TypeError("unique_items must be a boolean")


@dataclass(frozen=True)
class FieldSpec:
    """A field declaration with defaults resolved from its field type."""

    name: str
    type: str
    kind: str
    item_kind: str | None = None
    enum_values: tuple[str, ...] = ()
    item_type: str | None = None
    object_type: str | None = None
    union_type: str | None = None
    target_types: tuple[str, ...] = ()
    anchor_mode: str = "forbidden"
    min_items: int | None = None
    max_items: int | None = None
    unique_items: bool = False

    def __post_init__(self) -> None:
        _require_string(self.name, "name")
        _require_string(self.type, "type")
        _require_string(self.kind, "kind")
        _require_optional_string(self.item_kind, "item_kind")
        object.__setattr__(
            self, "enum_values", _freeze_field_names(self.enum_values, "enum_values")
        )
        _require_optional_string(self.item_type, "item_type")
        _require_optional_string(self.object_type, "object_type")
        _require_optional_string(self.union_type, "union_type")
        object.__setattr__(
            self, "target_types", _freeze_field_names(self.target_types, "target_types")
        )
        _require_string(self.anchor_mode, "anchor_mode")
        for field_name, value in (
            ("min_items", self.min_items),
            ("max_items", self.max_items),
        ):
            if value is not None and type(value) is not int:
                raise TypeError(f"{field_name} must be an integer or None")
        if type(self.unique_items) is not bool:
            raise TypeError("unique_items must be a boolean")


@dataclass(frozen=True)
class ObjectType:
    """A reusable closed object shape."""

    name: str
    required: tuple[str, ...]
    optional: tuple[str, ...]
    stable_id_field: str | None = None

    def __post_init__(self) -> None:
        _require_string(self.name, "name")
        object.__setattr__(self, "required", _freeze_field_names(self.required, "required"))
        object.__setattr__(self, "optional", _freeze_field_names(self.optional, "optional"))
        _require_optional_string(self.stable_id_field, "stable_id_field")


@dataclass(frozen=True)
class TaggedUnionVariant:
    """One discriminator value and its closed business shape."""

    tag: str
    required: tuple[str, ...]
    optional: tuple[str, ...]

    def __post_init__(self) -> None:
        _require_string(self.tag, "tag")
        object.__setattr__(self, "required", _freeze_field_names(self.required, "required"))
        object.__setattr__(self, "optional", _freeze_field_names(self.optional, "optional"))


@dataclass(frozen=True)
class TaggedUnionType:
    """A named tagged union with deeply frozen variants."""

    name: str
    discriminator: str
    variants: Mapping[str, TaggedUnionVariant]

    def __post_init__(self) -> None:
        _require_string(self.name, "name")
        _require_string(self.discriminator, "discriminator")
        if not isinstance(self.variants, Mapping):
            raise TypeError("variants must be a mapping")
        variants: dict[str, TaggedUnionVariant] = {}
        for tag, variant in self.variants.items():
            if type(tag) is not str or type(variant) is not TaggedUnionVariant:
                raise TypeError("variants must map strings to TaggedUnionVariant values")
            variants[tag] = variant
        object.__setattr__(self, "variants", MappingProxyType(variants))


@dataclass(frozen=True)
class StoredRecordShape:
    """The stored business fields accepted for one record schema profile."""

    required: tuple[str, ...]
    optional: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "required", _freeze_field_names(self.required, "required"))
        object.__setattr__(self, "optional", _freeze_field_names(self.optional, "optional"))


@dataclass(frozen=True)
class RecordType:
    """The required and optional declarations belonging to a record type."""

    name: str
    required: tuple[str, ...]
    optional: tuple[str, ...]
    computed: tuple[str, ...] = ()
    required_by_operation: Mapping[str, tuple[str, ...]] = dataclass_field(default_factory=dict)
    current_schema: str | None = None
    legacy_read: Mapping[str, StoredRecordShape] = dataclass_field(default_factory=dict)
    transitional_schema: str | None = None
    purpose: str | None = None
    when_to_create: str | None = None
    lifecycle: str | None = None

    def __post_init__(self) -> None:
        _require_string(self.name, "name")
        object.__setattr__(self, "required", _freeze_field_names(self.required, "required"))
        object.__setattr__(self, "optional", _freeze_field_names(self.optional, "optional"))
        object.__setattr__(self, "computed", _freeze_field_names(self.computed, "computed"))
        if not isinstance(self.required_by_operation, Mapping):
            raise TypeError("required_by_operation must be a mapping")
        required_by_operation: dict[str, tuple[str, ...]] = {}
        for operation, names in self.required_by_operation.items():
            if type(operation) is not str:
                raise TypeError("required_by_operation must use string keys")
            required_by_operation[operation] = _freeze_field_names(names, "required_by_operation")
        object.__setattr__(self, "required_by_operation", MappingProxyType(required_by_operation))
        _require_optional_string(self.current_schema, "current_schema")
        object.__setattr__(
            self, "legacy_read", _freeze_named_shapes(self.legacy_read, "legacy_read")
        )
        _require_optional_string(self.transitional_schema, "transitional_schema")
        for field_name in ("purpose", "when_to_create", "lifecycle"):
            value = getattr(self, field_name)
            if value is not None:
                if type(value) is not str or not value:
                    raise TypeError(f"{field_name} must be a non-empty string or None")
                if len(value) > _RECORD_SEMANTIC_MAX_LENGTH:
                    raise TypeError(
                        f"{field_name} must be at most {_RECORD_SEMANTIC_MAX_LENGTH} characters"
                    )


@dataclass(frozen=True)
class Registry:
    """A fully resolved, immutable project-owned field registry."""

    field_types: Mapping[str, FieldType]
    fields: Mapping[str, object]
    record_types: Mapping[str, RecordType]
    format_version: int = 1
    object_types: Mapping[str, ObjectType] = dataclass_field(default_factory=dict)
    tagged_unions: Mapping[str, TaggedUnionType] = dataclass_field(default_factory=dict)

    def __post_init__(self) -> None:
        if not all(
            isinstance(mapping, Mapping)
            for mapping in (
                self.field_types,
                self.fields,
                self.record_types,
                self.object_types,
                self.tagged_unions,
            )
        ):
            raise TypeError("registry collections must be mappings")
        if type(self.format_version) is not int:
            raise TypeError("format_version must be an integer")
        field_types: dict[str, FieldType] = {}
        for name, field_type in self.field_types.items():
            if type(name) is not str or type(field_type) is not FieldType:
                raise TypeError("field_types must map strings to FieldType values")
            field_types[name] = field_type
        fields: dict[str, object] = {}
        for name, field in self.fields.items():
            if type(name) is not str:
                raise TypeError("fields must use string names")
            fields[name] = field if type(field) is FieldSpec else _deep_freeze(field)
        record_types: dict[str, RecordType] = {}
        for name, record_type in self.record_types.items():
            if type(name) is not str or type(record_type) is not RecordType:
                raise TypeError("record_types must map strings to RecordType values")
            record_types[name] = record_type
        object_types: dict[str, ObjectType] = {}
        for name, object_type in self.object_types.items():
            if type(name) is not str or type(object_type) is not ObjectType:
                raise TypeError("object_types must map strings to ObjectType values")
            object_types[name] = object_type
        tagged_unions: dict[str, TaggedUnionType] = {}
        for name, tagged_union in self.tagged_unions.items():
            if type(name) is not str or type(tagged_union) is not TaggedUnionType:
                raise TypeError("tagged_unions must map strings to TaggedUnionType values")
            tagged_unions[name] = tagged_union
        object.__setattr__(self, "field_types", MappingProxyType(field_types))
        object.__setattr__(self, "fields", MappingProxyType(fields))
        object.__setattr__(self, "record_types", MappingProxyType(record_types))
        object.__setattr__(self, "object_types", MappingProxyType(object_types))
        object.__setattr__(self, "tagged_unions", MappingProxyType(tagged_unions))

    def field(self, name: str) -> object:
        """Return a named field or a stable domain error."""
        try:
            return self.fields[name]
        except KeyError:
            raise AsgsError(
                ErrorCode.INVALID_REGISTRY,
                "Unknown ASGS registry field.",
                details={"field": name},
            ) from None

    def record_type(self, name: str) -> RecordType:
        """Return a named record type or a stable domain error."""
        try:
            return self.record_types[name]
        except KeyError:
            raise AsgsError(
                ErrorCode.INVALID_REGISTRY,
                "Unknown ASGS registry record type.",
                details={"record_type": name},
            ) from None
