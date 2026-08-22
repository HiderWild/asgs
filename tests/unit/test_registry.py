"""Project-owned field registry contracts."""

from __future__ import annotations

import shutil
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import MappingProxyType
from typing import Mapping, cast

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.project import load_project_context
from asgs.schema.models import FieldSpec


_REGISTRY_FIXTURE = Path(__file__).parents[1] / "fixtures" / "project" / ".agent-state" / "registry"

V2_TYPES = b"""version: 2
types:
  text: {kind: string}
  count: {kind: integer}
  ratio: {kind: number}
  precise: {kind: float}
  enabled: {kind: boolean}
  notes: {kind: annotations}
  lifecycle_state:
    kind: enum
    values: [draft, active]
  change_kind_type:
    kind: enum
    values: [add, remove]
  embedded_item:
    kind: object
    object_type: embedded_item
  embedded_items:
    kind: list
    item_type: embedded_item
    min_items: 0
    max_items: 15
    unique_items: false
  planned_change:
    kind: tagged_union
    union_type: planned_change
  target_reference:
    kind: reference
    target_types: [target]
    anchor_mode: optional
"""

V2_FIELDS = b"""version: 2
fields:
  id: {type: text}
  type: {type: text}
  state: {type: lifecycle_state}
  item_id: {type: text}
  label: {type: text}
  change_kind: {type: change_kind_type}
  path: {type: text}
  items: {type: embedded_items}
  change: {type: planned_change}
  target: {type: target_reference}
  display_state: {type: text}
object_types:
  embedded_item:
    required: [item_id, label]
    optional: [target]
    stable_id_field: item_id
tagged_unions:
  planned_change:
    discriminator: change_kind
    variants:
      add:
        required: [change_kind, path]
        optional: []
      remove:
        required: [change_kind, path]
        optional: []
record_types:
  target:
    schema:
      current: asgs-record/target/v1
      legacy_read:
        legacy/unversioned:
          required: [id, type, state]
          optional: [items, change, target]
        asgs-record/legacy-registry/v0:
          required: [id, type, state]
          optional: [items, change, target]
      transitional: asgs-record/target/legacy-incomplete/v0
    required: [id, type, state]
    optional: [items, change, target]
    computed: [display_state]
    required_by_operation:
      create: [items]
      update: []
"""


def _mapping(value: object) -> dict[str, object]:
    assert type(value) is dict
    return cast(dict[str, object], value)


def _v2_documents() -> tuple[dict[str, object], dict[str, object]]:
    return _mapping(yaml.safe_load(V2_TYPES)), _mapping(yaml.safe_load(V2_FIELDS))


def _v1_documents() -> tuple[dict[str, object], dict[str, object]]:
    types_document: dict[str, object] = {"version": 1, "types": {"string": {"kind": "string"}}}
    fields_document: dict[str, object] = {
        "version": 1,
        "fields": {"id": {"type": "string"}, "type": {"type": "string"}},
        "record_types": {"task": {"required": ["id", "type"], "optional": []}},
    }
    return types_document, fields_document


def _assert_invalid_v1(field_types_document: object, fields_document: object) -> None:
    from asgs.schema.registry import load_registry_bytes

    with pytest.raises(AsgsError) as caught:
        load_registry_bytes(
            yaml.safe_dump(field_types_document, sort_keys=False).encode(),
            yaml.safe_dump(fields_document, sort_keys=False).encode(),
            repo_registry_root=".agent-state/registry",
        )

    assert caught.value.code is ErrorCode.INVALID_REGISTRY
    assert caught.value.details == {"registry": ".agent-state/registry"}


def _assert_invalid_v2(field_types_document: object, fields_document: object) -> None:
    from asgs.schema.registry import load_registry_bytes

    with pytest.raises(AsgsError) as caught:
        load_registry_bytes(
            yaml.safe_dump(field_types_document, sort_keys=False).encode(),
            yaml.safe_dump(fields_document, sort_keys=False).encode(),
            repo_registry_root=".agent-state/registry",
        )

    assert caught.value.code is ErrorCode.INVALID_REGISTRY
    assert caught.value.details == {"registry": ".agent-state/registry"}


def _install_registry(project: Path) -> Path:
    registry_path = project / ".agent-state" / "registry"
    shutil.copytree(_REGISTRY_FIXTURE, registry_path)
    return registry_path


def _write_yaml(path: Path, document: object) -> None:
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def test_schema_registry_is_importable() -> None:
    """The public registry loader is available to callers."""
    from asgs.schema.registry import load_registry, load_registry_bytes

    assert callable(load_registry)
    assert callable(load_registry_bytes)


def test_registry_v2_models_and_loader_are_public() -> None:
    """Registry v2 normalized models are available from the schema package."""
    from asgs.schema import (
        FieldSpec,
        FieldType,
        ObjectType,
        RecordType,
        Registry,
        StoredRecordShape,
        TaggedUnionType,
        TaggedUnionVariant,
        load_registry,
        load_registry_bytes,
    )

    assert all(
        value is not None
        for value in (
            FieldSpec,
            FieldType,
            ObjectType,
            RecordType,
            Registry,
            StoredRecordShape,
            TaggedUnionType,
            TaggedUnionVariant,
            load_registry,
            load_registry_bytes,
        )
    )


def test_load_registry_v2_resolves_enum_object_union_reference_and_record_schema() -> None:
    from asgs.schema.registry import load_registry_bytes

    registry = load_registry_bytes(
        V2_TYPES,
        V2_FIELDS,
        repo_registry_root=".agent-state/registry",
    )

    assert registry.format_version == 2
    assert registry.field_types["lifecycle_state"].enum_values == ("draft", "active")
    assert registry.object_types["embedded_item"].stable_id_field == "item_id"
    assert registry.tagged_unions["planned_change"].discriminator == "change_kind"
    assert registry.fields["target"].target_types == ("target",)
    assert registry.fields["items"].item_type == "embedded_item"
    assert registry.fields["items"].min_items == 0
    assert registry.fields["items"].max_items == 15
    assert registry.record_types["target"].current_schema == "asgs-record/target/v1"
    assert registry.record_types["target"].transitional_schema == (
        "asgs-record/target/legacy-incomplete/v0"
    )
    assert registry.record_types["target"].required_by_operation == {
        "create": ("items",),
        "update": (),
    }
    assert registry.record_types["target"].legacy_read["legacy/unversioned"].required == (
        "id",
        "type",
        "state",
    )


def test_load_registry_v1_uses_legacy_untyped_defaults(fixture_project: Path) -> None:
    """The v1 format and untyped reference sentinel stay backward compatible."""
    from asgs.schema.registry import load_registry

    _install_registry(fixture_project)
    registry = load_registry(load_project_context(fixture_project))

    derived_from = registry.fields["derived_from"]
    links = registry.fields["links"]
    assert registry.format_version == 1
    assert derived_from.target_types == ()
    assert derived_from.anchor_mode == "forbidden"
    assert links.item_kind == "reference"
    assert links.item_type is None


def test_load_registry_rejects_mismatched_document_versions() -> None:
    types_document, fields_document = _v2_documents()
    fields_document["version"] = 1

    _assert_invalid_v2(types_document, fields_document)


@pytest.mark.parametrize(
    ("type_name", "definition"),
    [
        ("text", {}),
        ("text", {"kind": "string", "extra": True}),
        ("count", {}),
        ("count", {"kind": "integer", "extra": True}),
        ("ratio", {}),
        ("ratio", {"kind": "number", "extra": True}),
        ("precise", {}),
        ("precise", {"kind": "float", "extra": True}),
        ("enabled", {}),
        ("enabled", {"kind": "boolean", "extra": True}),
        ("notes", {}),
        ("notes", {"kind": "annotations", "extra": True}),
        ("lifecycle_state", {"kind": "enum"}),
        ("lifecycle_state", {"kind": "enum", "values": ["draft"], "extra": True}),
        ("embedded_item", {"kind": "object"}),
        (
            "embedded_item",
            {"kind": "object", "object_type": "embedded_item", "extra": True},
        ),
        ("planned_change", {"kind": "tagged_union"}),
        (
            "planned_change",
            {"kind": "tagged_union", "union_type": "planned_change", "extra": True},
        ),
        (
            "target_reference",
            {"kind": "reference", "anchor_mode": "optional"},
        ),
        (
            "target_reference",
            {"kind": "reference", "target_types": ["target"]},
        ),
        (
            "target_reference",
            {
                "kind": "reference",
                "target_types": ["target"],
                "anchor_mode": "optional",
                "extra": True,
            },
        ),
        ("embedded_items", {"kind": "list"}),
        (
            "embedded_items",
            {"kind": "list", "item_type": "embedded_item", "item_kind": "object"},
        ),
    ],
)
def test_load_registry_v2_rejects_unknown_or_missing_keys_for_each_kind(
    type_name: str, definition: dict[str, object]
) -> None:
    types_document, fields_document = _v2_documents()
    _mapping(types_document["types"])[type_name] = definition

    _assert_invalid_v2(types_document, fields_document)


@pytest.mark.parametrize(
    ("type_name", "updates"),
    [
        ("lifecycle_state", {"values": []}),
        ("lifecycle_state", {"values": ["draft", "draft"]}),
        ("lifecycle_state", {"values": ["draft", 1]}),
        ("embedded_items", {"min_items": -1}),
        ("embedded_items", {"max_items": -1}),
        ("embedded_items", {"min_items": 2, "max_items": 1}),
        ("embedded_items", {"min_items": True}),
        ("embedded_items", {"unique_items": 1}),
        ("target_reference", {"target_types": []}),
        ("target_reference", {"target_types": ["target", "target"]}),
        ("target_reference", {"anchor_mode": "sometimes"}),
    ],
)
def test_load_registry_v2_rejects_invalid_enum_list_and_reference_constraints(
    type_name: str, updates: dict[str, object]
) -> None:
    types_document, fields_document = _v2_documents()
    definition = _mapping(_mapping(types_document["types"])[type_name])
    definition.update(updates)

    _assert_invalid_v2(types_document, fields_document)


@pytest.mark.parametrize(
    ("type_name", "key", "value"),
    [
        ("embedded_item", "object_type", "missing_object"),
        ("planned_change", "union_type", "missing_union"),
        ("target_reference", "target_types", ["missing_record"]),
        ("embedded_items", "item_type", "missing_type"),
    ],
)
def test_load_registry_v2_rejects_dangling_named_type_references(
    type_name: str, key: str, value: object
) -> None:
    types_document, fields_document = _v2_documents()
    _mapping(_mapping(types_document["types"])[type_name])[key] = value

    _assert_invalid_v2(types_document, fields_document)


@pytest.mark.parametrize("shape", ["record", "object", "variant"])
def test_load_registry_v2_rejects_overlapping_shape_fields(shape: str) -> None:
    types_document, fields_document = _v2_documents()
    if shape == "record":
        record = _mapping(_mapping(fields_document["record_types"])["target"])
        record["optional"] = ["state", "items", "change", "target"]
    elif shape == "object":
        object_type = _mapping(_mapping(fields_document["object_types"])["embedded_item"])
        object_type["optional"] = ["item_id", "target"]
    else:
        union_type = _mapping(_mapping(fields_document["tagged_unions"])["planned_change"])
        variants = _mapping(union_type["variants"])
        _mapping(variants["add"])["optional"] = ["change_kind"]

    _assert_invalid_v2(types_document, fields_document)


@pytest.mark.parametrize("failure", ["not_required", "not_string_or_enum"])
def test_load_registry_v2_rejects_invalid_stable_id_fields(failure: str) -> None:
    types_document, fields_document = _v2_documents()
    object_type = _mapping(_mapping(fields_document["object_types"])["embedded_item"])
    if failure == "not_required":
        object_type["stable_id_field"] = "target"
    else:
        _mapping(fields_document["fields"])["enabled"] = {"type": "enabled"}
        object_type["required"] = ["item_id", "label", "enabled"]
        object_type["stable_id_field"] = "enabled"

    _assert_invalid_v2(types_document, fields_document)


@pytest.mark.parametrize("failure", ["prefix", "id_kind", "type_kind"])
def test_load_registry_v2_requires_string_id_and_type_prefix(failure: str) -> None:
    types_document, fields_document = _v2_documents()
    record = _mapping(_mapping(fields_document["record_types"])["target"])
    if failure == "prefix":
        record["required"] = ["type", "id", "state"]
    elif failure == "id_kind":
        _mapping(fields_document["fields"])["id"] = {"type": "lifecycle_state"}
    else:
        _mapping(fields_document["fields"])["type"] = {"type": "enabled"}

    _assert_invalid_v2(types_document, fields_document)


@pytest.mark.parametrize(
    "record_name", ["", "tärget", "target/name", "target name", "1target", "target@"]
)
def test_load_registry_v2_rejects_record_names_outside_ascii_schema_tokens(
    record_name: str,
) -> None:
    types_document, fields_document = _v2_documents()
    records = _mapping(fields_document["record_types"])
    record = _mapping(records.pop("target"))
    schema = _mapping(record["schema"])
    schema["current"] = f"asgs-record/{record_name}/v1"
    schema["transitional"] = f"asgs-record/{record_name}/legacy-incomplete/v0"
    records[record_name] = record
    _mapping(_mapping(types_document["types"])["target_reference"])["target_types"] = [record_name]

    _assert_invalid_v2(types_document, fields_document)


@pytest.mark.parametrize("location", ["global", "record", "object", "variant"])
def test_load_registry_v2_reserves_meta_in_every_business_shape(location: str) -> None:
    types_document, fields_document = _v2_documents()
    if location == "global":
        _mapping(fields_document["fields"])["_meta"] = {"type": "text"}
    elif location == "record":
        record = _mapping(_mapping(fields_document["record_types"])["target"])
        record["optional"] = ["items", "change", "target", "_meta"]
    elif location == "object":
        object_type = _mapping(_mapping(fields_document["object_types"])["embedded_item"])
        object_type["optional"] = ["target", "_meta"]
    else:
        union_type = _mapping(_mapping(fields_document["tagged_unions"])["planned_change"])
        variant = _mapping(_mapping(union_type["variants"])["add"])
        variant["optional"] = ["_meta"]

    _assert_invalid_v2(types_document, fields_document)


@pytest.mark.parametrize(
    "failure",
    [
        "unknown_profile",
        "unknown_shape_key",
        "missing_shape_key",
        "overlapping_shape",
        "bad_identity_prefix",
        "missing_legacy_registry_peer",
        "mismatched_peer_shape",
        "undeclared_field",
    ],
)
def test_load_registry_v2_rejects_invalid_legacy_read_profiles(failure: str) -> None:
    types_document, fields_document = _v2_documents()
    record = _mapping(_mapping(fields_document["record_types"])["target"])
    schema = _mapping(record["schema"])
    legacy_read = _mapping(schema["legacy_read"])
    unversioned = _mapping(legacy_read["legacy/unversioned"])
    if failure == "unknown_profile":
        legacy_read["legacy/other"] = {"required": ["id", "type"], "optional": []}
    elif failure == "unknown_shape_key":
        unversioned["extra"] = []
    elif failure == "missing_shape_key":
        unversioned.pop("optional")
    elif failure == "overlapping_shape":
        unversioned["optional"] = ["state"]
    elif failure == "bad_identity_prefix":
        unversioned["required"] = ["type", "id", "state"]
    elif failure == "missing_legacy_registry_peer":
        legacy_read.pop("asgs-record/legacy-registry/v0")
    elif failure == "mismatched_peer_shape":
        peer = _mapping(legacy_read["asgs-record/legacy-registry/v0"])
        peer["optional"] = ["items", "target", "change"]
    else:
        unversioned["optional"] = ["missing"]

    _assert_invalid_v2(types_document, fields_document)


def test_load_registry_v2_allows_a_legacy_registry_profile_without_unversioned() -> None:
    from asgs.schema.registry import load_registry_bytes

    types_document, fields_document = _v2_documents()
    record = _mapping(_mapping(fields_document["record_types"])["target"])
    schema = _mapping(record["schema"])
    _mapping(schema["legacy_read"]).pop("legacy/unversioned")

    registry = load_registry_bytes(
        yaml.safe_dump(types_document, sort_keys=False).encode(),
        yaml.safe_dump(fields_document, sort_keys=False).encode(),
        repo_registry_root=".agent-state/registry",
    )

    assert tuple(registry.record_types["target"].legacy_read) == ("asgs-record/legacy-registry/v0",)


@pytest.mark.parametrize("failure", ["empty", "enum_mismatch"])
def test_load_registry_v2_rejects_invalid_tagged_union_variants(failure: str) -> None:
    types_document, fields_document = _v2_documents()
    union_type = _mapping(_mapping(fields_document["tagged_unions"])["planned_change"])
    variants = _mapping(union_type["variants"])
    if failure == "empty":
        union_type["variants"] = {}
    else:
        variants.pop("remove")

    _assert_invalid_v2(types_document, fields_document)


@pytest.mark.parametrize("schema_key", ["current", "transitional"])
def test_load_registry_v2_rejects_schema_strings_for_another_record_type(
    schema_key: str,
) -> None:
    types_document, fields_document = _v2_documents()
    record = _mapping(_mapping(fields_document["record_types"])["target"])
    schema = _mapping(record["schema"])
    suffix = "v1" if schema_key == "current" else "legacy-incomplete/v0"
    schema[schema_key] = f"asgs-record/other/{suffix}"

    _assert_invalid_v2(types_document, fields_document)


@pytest.mark.parametrize("cycle", ["object", "list", "union"])
def test_load_registry_v2_rejects_structural_containment_cycles(cycle: str) -> None:
    types_document, fields_document = _v2_documents()
    fields = _mapping(fields_document["fields"])
    object_type = _mapping(_mapping(fields_document["object_types"])["embedded_item"])
    if cycle == "object":
        fields["child"] = {"type": "embedded_item"}
        object_type["optional"] = ["target", "child"]
    elif cycle == "list":
        object_type["optional"] = ["target", "items"]
    else:
        union_type = _mapping(_mapping(fields_document["tagged_unions"])["planned_change"])
        variant = _mapping(_mapping(union_type["variants"])["add"])
        variant["optional"] = ["change"]

    _assert_invalid_v2(types_document, fields_document)


def test_registry_v2_models_copy_and_deep_free_new_collections() -> None:
    from asgs.schema.models import (
        FieldType,
        ObjectType,
        RecordType,
        Registry,
        StoredRecordShape,
        TaggedUnionType,
        TaggedUnionVariant,
    )

    enum_values = ["draft", "active"]
    target_types = ["target"]
    object_required = ["item_id"]
    variant_required = ["change_kind"]
    variants = {
        "add": TaggedUnionVariant("add", variant_required, []),  # type: ignore[arg-type]
    }
    operation_fields = {"create": ["items"]}
    legacy_shapes = {
        "legacy/unversioned": StoredRecordShape(["id", "type"], []),  # type: ignore[arg-type]
    }
    object_types = {
        "embedded_item": ObjectType(
            "embedded_item",
            object_required,
            [],
            "item_id",  # type: ignore[arg-type]
        )
    }
    tagged_unions = {"planned_change": TaggedUnionType("planned_change", "change_kind", variants)}
    record = RecordType(
        "target",
        ["id", "type"],
        ["items"],
        ["display_state"],
        operation_fields,
        "asgs-record/target/v1",
        legacy_shapes,
        "asgs-record/target/legacy-incomplete/v0",
    )  # type: ignore[arg-type]
    registry = Registry(
        {
            "state": FieldType(
                "state",
                "enum",
                None,
                enum_values,
                target_types=target_types,
            )  # type: ignore[arg-type]
        },
        {},
        {"target": record},
        2,
        object_types,
        tagged_unions,
    )

    enum_values.append("complete")
    target_types.append("other")
    object_required.append("label")
    variant_required.append("path")
    variants.clear()
    operation_fields["create"].append("target")
    legacy_shapes.clear()
    object_types.clear()
    tagged_unions.clear()

    assert registry.field_types["state"].enum_values == ("draft", "active")
    assert registry.field_types["state"].target_types == ("target",)
    assert registry.object_types["embedded_item"].required == ("item_id",)
    assert registry.tagged_unions["planned_change"].variants["add"].required == ("change_kind",)
    assert registry.record_types["target"].required_by_operation == {"create": ("items",)}
    assert tuple(registry.record_types["target"].legacy_read) == ("legacy/unversioned",)
    assert all(
        isinstance(mapping, MappingProxyType)
        for mapping in (
            registry.object_types,
            registry.tagged_unions,
            registry.tagged_unions["planned_change"].variants,
            registry.record_types["target"].required_by_operation,
            registry.record_types["target"].legacy_read,
        )
    )


def test_load_registry_bytes_builds_the_same_registry_as_files(fixture_project: Path) -> None:
    """Committed registry blobs produce the same immutable registry as file loading."""
    from asgs.schema.registry import load_registry, load_registry_bytes

    registry_path = _install_registry(fixture_project)
    context = load_project_context(fixture_project)

    from_bytes = load_registry_bytes(
        (registry_path / "field-types.yaml").read_bytes(),
        (registry_path / "fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )

    assert from_bytes == load_registry(context)


def test_load_registry_bytes_maps_invalid_blobs_to_the_registry_root() -> None:
    """Malformed snapshot blobs preserve the registry domain error boundary."""
    from asgs.schema.registry import load_registry_bytes

    with pytest.raises(AsgsError) as raised:
        load_registry_bytes(
            b"version: [",
            b"version: 1\nfields: {}\nrecord_types: {}\n",
            repo_registry_root=".agent-state/registry",
        )

    assert raised.value.code is ErrorCode.INVALID_REGISTRY
    assert raised.value.details == {"registry": ".agent-state/registry"}


def test_load_registry_merges_field_type_defaults_and_preserves_record_field_order(
    fixture_project: Path,
) -> None:
    """The committed registry defines immutable field and record metadata."""
    from asgs.schema.registry import load_registry

    _install_registry(fixture_project)

    registry = load_registry(load_project_context(fixture_project))

    task = registry.record_type("task")
    links = registry.field("links")
    assert task.required == ("id", "type", "summary", "status")
    assert task.optional == ("derived_from", "links", "priority", "annotations")
    assert isinstance(links, FieldSpec)
    assert links.kind == "list"
    assert links.item_kind == "reference"


def test_registry_models_and_collections_are_immutable(fixture_project: Path) -> None:
    """Frozen models do not expose mutable dictionaries through registry properties."""
    from asgs.schema.registry import load_registry

    _install_registry(fixture_project)
    registry = load_registry(load_project_context(fixture_project))

    assert isinstance(registry.fields, MappingProxyType)
    with pytest.raises(FrozenInstanceError):
        registry.fields = {}  # type: ignore[misc]
    with pytest.raises(TypeError):
        registry.fields["extra"] = registry.field("id")  # type: ignore[index]


def test_registry_isolated_from_mutable_nested_record_inputs() -> None:
    """A registry cannot expose lists retained by a frozen record model."""
    from asgs.schema.models import RecordType, Registry

    required = ["id"]
    optional: list[str] = []
    record = RecordType("task", required, optional)  # type: ignore[arg-type]
    registry = Registry({}, {}, {"task": record})

    required.append("status")
    optional.append("priority")

    assert registry.record_type("task").required == ("id",)
    assert registry.record_type("task").optional == ()


def test_record_type_rejects_nested_mutable_field_names() -> None:
    """Tuple conversion cannot admit nested mutable values into a record declaration."""
    from asgs.schema.models import RecordType

    nested = [["id"]]

    with pytest.raises(TypeError):
        RecordType("task", nested, [])  # type: ignore[arg-type]


def test_registry_deep_freezes_raw_extension_values() -> None:
    """Registry extension mappings cannot retain caller-owned nested containers."""
    from asgs.schema.models import Registry

    raw_kind: list[str] = []
    raw_tags = {"stable"}
    raw: dict[str, object] = {"kind": raw_kind, "nested": {"tags": raw_tags}}
    registry = Registry({}, {"raw": raw}, {})

    raw_kind.append("mutated")
    raw_tags.add("mutated")
    frozen_raw = cast(Mapping[str, object], registry.field("raw"))
    frozen_nested = cast(Mapping[str, object], frozen_raw["nested"])

    assert isinstance(frozen_raw, MappingProxyType)
    assert frozen_raw["kind"] == ()
    assert frozen_nested["tags"] == frozenset({"stable"})
    with pytest.raises(TypeError):
        frozen_raw["extra"] = ()  # type: ignore[index]


def test_registry_rejects_unsupported_mutable_raw_extension_values() -> None:
    """Raw extensions reject mutable values without a safe immutable representation."""
    from asgs.schema.models import Registry

    raw = {"payload": bytearray(b"a")}

    with pytest.raises(TypeError):
        Registry({}, {"raw": raw}, {})


def test_registry_rejects_cyclic_raw_extension_values() -> None:
    """Raw extension graphs must be acyclic before they can be deeply frozen."""
    from asgs.schema.models import Registry

    cyclic: list[object] = []
    cyclic.append(cyclic)

    with pytest.raises(TypeError):
        Registry({}, {"raw": cyclic}, {})


def test_registry_rejects_mutable_scalar_subclasses() -> None:
    """Raw scalar subclasses cannot preserve caller-owned mutable attributes."""
    from asgs.schema.models import Registry

    class MutableInt(int):
        payload: list[object]

    class MutableFloat(float):
        payload: list[object]

    class MutableStr(str):
        payload: list[object]

    for scalar in (MutableInt(1), MutableFloat(1.0), MutableStr("x")):
        scalar.payload = []
        with pytest.raises(TypeError):
            Registry({}, {"raw": {"payload": scalar}}, {})


def test_schema_models_reject_mutable_string_subclasses() -> None:
    """Model string fields reject subclasses that can retain mutable attributes."""
    from asgs.schema.models import FieldSpec, FieldType, RecordType

    class MutableStr(str):
        payload: list[object]

    value = MutableStr("x")
    value.payload = []

    with pytest.raises(TypeError):
        FieldType(value, "string")
    with pytest.raises(TypeError):
        FieldType("string", value)
    with pytest.raises(TypeError):
        FieldType("list", "list", value)
    with pytest.raises(TypeError):
        FieldSpec(value, "string", "string")
    with pytest.raises(TypeError):
        FieldSpec("id", value, "string")
    with pytest.raises(TypeError):
        FieldSpec("id", "string", value)
    with pytest.raises(TypeError):
        FieldSpec("id", "string", "string", value)
    with pytest.raises(TypeError):
        RecordType(value, [], [])  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        RecordType("task", [value], [])  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        RecordType("task", [], [value])  # type: ignore[arg-type]


def test_registry_rejects_field_type_subclasses_with_mutable_state() -> None:
    """Field type subclasses cannot smuggle mutable attributes through a registry."""
    from asgs.schema.models import FieldType, Registry

    class MutableFieldType(FieldType):
        payload: list[str]

    field_type = MutableFieldType("string", "string")
    field_type.payload = []

    with pytest.raises(TypeError):
        Registry({"string": field_type}, {}, {})


def test_registry_rejects_field_spec_subclasses_with_mutable_state() -> None:
    """Field spec subclasses cannot smuggle mutable attributes through a registry."""
    from asgs.schema.models import FieldSpec, Registry

    class MutableFieldSpec(FieldSpec):
        payload: list[str]

    field_spec = MutableFieldSpec("id", "string", "string")
    field_spec.payload = []

    with pytest.raises(TypeError):
        Registry({}, {"id": field_spec}, {})


def test_registry_rejects_record_type_subclasses_with_mutable_state() -> None:
    """Record type subclasses cannot smuggle mutable attributes through a registry."""
    from asgs.schema.models import RecordType, Registry

    class MutableRecordType(RecordType):
        payload: list[str]

    record_type = MutableRecordType("task", (), ())
    record_type.payload = []

    with pytest.raises(TypeError):
        Registry({}, {}, {"task": record_type})


def test_schema_models_reject_non_scalar_fields() -> None:
    """Schema model constructors enforce their runtime scalar contracts."""
    from asgs.schema.models import FieldSpec, FieldType, RecordType

    with pytest.raises(TypeError):
        FieldType(1, "string")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        FieldSpec("id", "string", "string", [])  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        RecordType(1, [], [])  # type: ignore[arg-type]


def test_registry_rejects_non_string_mapping_keys() -> None:
    """Registry mappings use string names before they are wrapped as read-only views."""
    from asgs.schema.models import FieldType, Registry

    with pytest.raises(TypeError):
        Registry({1: FieldType("string", "string")}, {}, {})  # type: ignore[dict-item]


def test_registry_unknown_field_and_record_type_are_domain_errors(fixture_project: Path) -> None:
    """Lookup helpers never leak implementation KeyErrors to callers."""
    from asgs.schema.registry import load_registry

    _install_registry(fixture_project)
    registry = load_registry(load_project_context(fixture_project))

    with pytest.raises(AsgsError) as field_error:
        registry.field("missing")
    with pytest.raises(AsgsError) as record_error:
        registry.record_type("missing")

    assert field_error.value.code is ErrorCode.INVALID_REGISTRY
    assert record_error.value.code is ErrorCode.INVALID_REGISTRY


@pytest.mark.parametrize(
    ("filename", "document"),
    [
        ("field-types.yaml", []),
        ("fields.yaml", []),
        ("field-types.yaml", {"version": True, "types": {}}),
        ("field-types.yaml", {"version": "1", "types": {}}),
        ("field-types.yaml", {"version": 1, "types": []}),
        ("fields.yaml", {"version": 1, "fields": [], "record_types": {}}),
        ("fields.yaml", {"version": 1, "fields": {}, "record_types": []}),
        ("field-types.yaml", {"version": 1, "types": {"string": []}}),
        ("fields.yaml", {"version": 1, "fields": {"id": []}, "record_types": {}}),
        (
            "field-types.yaml",
            {"version": 1, "types": {"unknown": {"kind": "unsupported"}}},
        ),
        ("field-types.yaml", {"version": 1, "types": {"string": {"kind": []}}}),
        (
            "field-types.yaml",
            {"version": 1, "types": {"bad_list": {"kind": "list", "item_kind": []}}},
        ),
        (
            "fields.yaml",
            {
                "version": 1,
                "fields": {"id": {"type": "unknown"}},
                "record_types": {},
            },
        ),
        (
            "fields.yaml",
            {
                "version": 1,
                "fields": {"id": {"type": "string"}},
                "record_types": {"task": {"required": "id", "optional": []}},
            },
        ),
        (
            "fields.yaml",
            {
                "version": 1,
                "fields": {"id": {"type": "string"}},
                "record_types": {"task": {"required": ["id"], "optional": "id"}},
            },
        ),
        (
            "fields.yaml",
            {
                "version": 1,
                "fields": {"id": {"type": "string"}},
                "record_types": {"task": {"required": [1], "optional": []}},
            },
        ),
        (
            "fields.yaml",
            {
                "version": 1,
                "fields": {"id": {"type": "string"}},
                "record_types": {"task": {"required": ["id", "id"], "optional": []}},
            },
        ),
        (
            "fields.yaml",
            {
                "version": 1,
                "fields": {"id": {"type": "string"}},
                "record_types": {"task": {"required": ["id"], "optional": ["id"]}},
            },
        ),
        (
            "fields.yaml",
            {
                "version": 1,
                "fields": {"id": {"type": "string"}},
                "record_types": {"task": {"required": ["missing"], "optional": []}},
            },
        ),
    ],
)
def test_load_registry_rejects_invalid_registry_shapes(
    fixture_project: Path, filename: str, document: object
) -> None:
    """Registry files use strict, declarative YAML shapes."""
    from asgs.schema.registry import load_registry

    registry_path = _install_registry(fixture_project)
    _write_yaml(registry_path / filename, document)

    with pytest.raises(AsgsError) as caught:
        load_registry(load_project_context(fixture_project))

    assert caught.value.code is ErrorCode.INVALID_REGISTRY
    assert str(caught.value) == "Invalid ASGS field registry."


@pytest.mark.parametrize(
    ("fields", "required", "optional"),
    [
        ({"_meta": {"type": "string"}}, [], []),
        ({}, ["_meta"], []),
        ({}, [], ["_meta"]),
    ],
    ids=["field-name", "required", "optional"],
)
def test_load_registry_reserves_system_metadata_name(
    fixture_project: Path, fields: dict[str, object], required: list[str], optional: list[str]
) -> None:
    from asgs.schema.registry import load_registry

    registry_path = _install_registry(fixture_project)
    document = yaml.safe_load((registry_path / "fields.yaml").read_text(encoding="utf-8"))
    document["fields"].update(fields)
    document["record_types"]["task"]["required"] = required
    document["record_types"]["task"]["optional"] = optional
    _write_yaml(registry_path / "fields.yaml", document)

    with pytest.raises(AsgsError) as caught:
        load_registry(load_project_context(fixture_project))

    assert caught.value.code is ErrorCode.INVALID_REGISTRY
    assert caught.value.details == {"registry": str(registry_path)}


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        (
            "field-types.yaml",
            "version: 1\ntypes:\n  string: {kind: string}\n  string: {kind: reference}\n",
        ),
        (
            "fields.yaml",
            "version: 1\nfields:\n  id: {type: string}\n  id: {type: string}\nrecord_types: {}\n",
        ),
        (
            "fields.yaml",
            "version: 1\nfields: {}\nrecord_types:\n  task: {required: [], optional: []}\n  task: {required: [], optional: []}\n",
        ),
    ],
)
def test_load_registry_rejects_duplicate_yaml_mapping_keys(
    fixture_project: Path, filename: str, content: str
) -> None:
    """Duplicate field, type, and record names are never silently overwritten."""
    from asgs.schema.registry import load_registry

    registry_path = _install_registry(fixture_project)
    (registry_path / filename).write_text(content, encoding="utf-8")

    with pytest.raises(AsgsError) as caught:
        load_registry(load_project_context(fixture_project))

    assert caught.value.code is ErrorCode.INVALID_REGISTRY


@pytest.mark.parametrize(
    ("filename", "document"),
    [
        ("field-types.yaml", {"version": 1, "types": {}, "extra": "nope"}),
        ("fields.yaml", {"version": 1, "fields": {}, "record_types": {}, "extra": "nope"}),
        ("field-types.yaml", {"version": 1, "types": {"string": {"kind": "string", "x": 1}}}),
        (
            "fields.yaml",
            {"version": 1, "fields": {"id": {"type": "string", "x": 1}}, "record_types": {}},
        ),
    ],
)
def test_load_registry_rejects_unknown_structure_keys(
    fixture_project: Path, filename: str, document: object
) -> None:
    """The registry is strict: extensions require an explicit schema revision."""
    from asgs.schema.registry import load_registry

    registry_path = _install_registry(fixture_project)
    _write_yaml(registry_path / filename, document)

    with pytest.raises(AsgsError) as caught:
        load_registry(load_project_context(fixture_project))

    assert caught.value.code is ErrorCode.INVALID_REGISTRY


@pytest.mark.parametrize("content", ["version: [", "\N{LATIN SMALL LETTER Y WITH DIAERESIS}"])
def test_load_registry_normalizes_yaml_and_unicode_failures(
    fixture_project: Path, content: str
) -> None:
    """Parser and decoding failures remain within the stable registry error boundary."""
    from asgs.schema.registry import load_registry

    registry_path = _install_registry(fixture_project)
    field_types_path = registry_path / "field-types.yaml"
    if content == "\N{LATIN SMALL LETTER Y WITH DIAERESIS}":
        field_types_path.write_bytes(b"\xff")
    else:
        field_types_path.write_text(content, encoding="utf-8")

    with pytest.raises(AsgsError) as caught:
        load_registry(load_project_context(fixture_project))

    assert caught.value.code is ErrorCode.INVALID_REGISTRY


def test_load_registry_normalizes_registry_read_errors(
    fixture_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Filesystem read failures cannot escape as raw OSErrors."""
    from asgs.schema.registry import load_registry

    registry_path = _install_registry(fixture_project)
    context = load_project_context(fixture_project)
    original_read_bytes = Path.read_bytes

    def fail_registry_read(self: Path) -> bytes:
        if self == registry_path / "field-types.yaml":
            raise OSError("unavailable")
        return original_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fail_registry_read)

    with pytest.raises(AsgsError) as caught:
        load_registry(context)

    assert caught.value.code is ErrorCode.INVALID_REGISTRY


def test_load_registry_semantic_fields_round_trip_on_v1_and_v2() -> None:
    """Optional purpose/when_to_create/lifecycle fields load on both formats."""
    from asgs.schema.registry import load_registry_bytes

    _, fields_document = _v2_documents()
    record = _mapping(_mapping(fields_document["record_types"])["target"])
    record["purpose"] = "A target record."
    record["when_to_create"] = "When a target is needed."
    record["lifecycle"] = "draft -> active -> done"
    types_document, _ = _v2_documents()
    v2_registry = load_registry_bytes(
        yaml.safe_dump(types_document, sort_keys=False).encode(),
        yaml.safe_dump(fields_document, sort_keys=False).encode(),
        repo_registry_root=".agent-state/registry",
    )
    target = v2_registry.record_types["target"]
    assert target.purpose == "A target record."
    assert target.when_to_create == "When a target is needed."
    assert target.lifecycle == "draft -> active -> done"

    v1_types_document, v1_fields_document = _v1_documents()
    task = _mapping(_mapping(v1_fields_document["record_types"])["task"])
    task["purpose"] = "A task."
    task["when_to_create"] = "When work needs tracking."
    task["lifecycle"] = "open -> done"
    v1_registry = load_registry_bytes(
        yaml.safe_dump(v1_types_document, sort_keys=False).encode(),
        yaml.safe_dump(v1_fields_document, sort_keys=False).encode(),
        repo_registry_root=".agent-state/registry",
    )
    loaded_task = v1_registry.record_types["task"]
    assert loaded_task.purpose == "A task."
    assert loaded_task.when_to_create == "When work needs tracking."
    assert loaded_task.lifecycle == "open -> done"


def test_load_registry_absent_semantic_fields_are_none(fixture_project: Path) -> None:
    """Registries that declare no semantic fields keep them as None (backward compat)."""
    from asgs.schema.registry import load_registry

    _install_registry(fixture_project)
    registry = load_registry(load_project_context(fixture_project))

    task = registry.record_type("task")
    assert task.purpose is None
    assert task.when_to_create is None
    assert task.lifecycle is None


def test_load_registry_null_semantic_field_is_treated_as_absent() -> None:
    """An explicit YAML null is leniently treated as no declaration."""
    from asgs.schema.registry import load_registry_bytes

    v1_types_document, v1_fields_document = _v1_documents()
    task = _mapping(_mapping(v1_fields_document["record_types"])["task"])
    task["purpose"] = None
    registry = load_registry_bytes(
        yaml.safe_dump(v1_types_document, sort_keys=False).encode(),
        yaml.safe_dump(v1_fields_document, sort_keys=False).encode(),
        repo_registry_root=".agent-state/registry",
    )

    assert registry.record_types["task"].purpose is None


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("purpose", ""),
        ("purpose", "   "),
        ("purpose", 42),
        ("purpose", "x" * 201),
        ("when_to_create", ""),
        ("when_to_create", "   "),
        ("when_to_create", 42),
        ("when_to_create", "x" * 201),
        ("lifecycle", ""),
        ("lifecycle", "   "),
        ("lifecycle", 42),
        ("lifecycle", "x" * 201),
    ],
)
def test_load_registry_v2_rejects_invalid_semantic_fields(key: str, value: object) -> None:
    types_document, fields_document = _v2_documents()
    record = _mapping(_mapping(fields_document["record_types"])["target"])
    record[key] = value

    _assert_invalid_v2(types_document, fields_document)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("purpose", ""),
        ("purpose", "   "),
        ("purpose", 42),
        ("purpose", "x" * 201),
        ("when_to_create", ""),
        ("when_to_create", "   "),
        ("when_to_create", 42),
        ("when_to_create", "x" * 201),
        ("lifecycle", ""),
        ("lifecycle", "   "),
        ("lifecycle", 42),
        ("lifecycle", "x" * 201),
    ],
)
def test_load_registry_v1_rejects_invalid_semantic_fields(key: str, value: object) -> None:
    types_document, fields_document = _v1_documents()
    task = _mapping(_mapping(fields_document["record_types"])["task"])
    task[key] = value

    _assert_invalid_v1(types_document, fields_document)


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("purpose", ""),
        ("purpose", "x" * 201),
        ("when_to_create", ""),
        ("when_to_create", 1),
        ("lifecycle", ""),
        ("lifecycle", []),
    ],
)
def test_record_type_rejects_invalid_semantic_metadata(field_name: str, value: object) -> None:
    """Direct model construction enforces the same semantic constraints."""
    from asgs.schema.models import RecordType

    with pytest.raises(TypeError):
        RecordType("task", [], [], **{field_name: value})  # type: ignore[arg-type]
