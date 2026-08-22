"""Shared Registry v2 record-value validation contracts."""

from __future__ import annotations

from types import MappingProxyType

import pytest

import asgs.records as records
from asgs.errors import AsgsError, ErrorCode
from asgs.records.validation import (
    ReferenceOccurrence,
    iter_reference_occurrences,
    validate_reference_occurrence,
)
from asgs.schema.models import (
    FieldSpec,
    FieldType,
    ObjectType,
    RecordType,
    Registry,
    StoredRecordShape,
    TaggedUnionType,
    TaggedUnionVariant,
)


_REPO_PATH = ".agent-state/records/demos/demo.one.yaml"
_TRANSACTION = "mcp-" + "a" * 64


def _field(name: str, type_name: str, field_type: FieldType) -> FieldSpec:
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


def _registry() -> Registry:
    field_types = {
        "text": FieldType("text", "string"),
        "state": FieldType("state", "enum", enum_values=("active", "complete")),
        "count": FieldType("count", "integer"),
        "payload": FieldType("payload", "annotations"),
        "target_ref": FieldType(
            "target_ref",
            "reference",
            target_types=("demo",),
            anchor_mode="optional",
        ),
        "target_refs": FieldType("target_refs", "list", item_type="target_ref"),
        "embedded": FieldType("embedded", "object", object_type="embedded"),
        "embedded_list": FieldType(
            "embedded_list",
            "list",
            item_type="embedded",
            min_items=1,
            max_items=3,
            unique_items=True,
        ),
        "payload_object": FieldType("payload_object", "object", object_type="payload_object"),
        "payload_objects": FieldType(
            "payload_objects", "list", item_type="payload_object", unique_items=True
        ),
        "change": FieldType("change", "tagged_union", union_type="change"),
        "text_list": FieldType("text_list", "list", item_type="text"),
    }
    fields = {
        "id": _field("id", "text", field_types["text"]),
        "type": _field("type", "text", field_types["text"]),
        "state": _field("state", "state", field_types["state"]),
        "item_id": _field("item_id", "text", field_types["text"]),
        "label": _field("label", "text", field_types["text"]),
        "count": _field("count", "count", field_types["count"]),
        "payload": _field("payload", "payload", field_types["payload"]),
        "target": _field("target", "target_ref", field_types["target_ref"]),
        "targets": _field("targets", "target_refs", field_types["target_refs"]),
        "legacy_target": _field("legacy_target", "target_ref", field_types["target_ref"]),
        "item": _field("item", "embedded", field_types["embedded"]),
        "items": _field("items", "embedded_list", field_types["embedded_list"]),
        "payload_item": _field("payload_item", "payload_object", field_types["payload_object"]),
        "payload_items": _field("payload_items", "payload_objects", field_types["payload_objects"]),
        "change_kind": _field("change_kind", "text", field_types["text"]),
        "path": _field("path", "text", field_types["text"]),
        "reason": _field("reason", "text", field_types["text"]),
        "change": _field("change", "change", field_types["change"]),
        "labels": _field("labels", "text_list", field_types["text_list"]),
        "legacy_note": _field("legacy_note", "text", field_types["text"]),
        "display": _field("display", "text", field_types["text"]),
    }
    legacy = StoredRecordShape(("id", "type", "legacy_note"), ("labels", "legacy_target"))
    return Registry(
        field_types,
        fields,
        {
            "demo": RecordType(
                "demo",
                ("id", "type", "state"),
                (
                    "item",
                    "items",
                    "payload_item",
                    "payload_items",
                    "change",
                    "labels",
                    "targets",
                ),
                computed=("display",),
                current_schema="asgs-record/demo/v1",
                legacy_read={
                    "legacy/unversioned": legacy,
                    "asgs-record/legacy-registry/v0": legacy,
                },
                transitional_schema="asgs-record/demo/legacy-incomplete/v0",
            ),
            "other": RecordType(
                "other",
                ("id", "type"),
                (),
                current_schema="asgs-record/other/v1",
                legacy_read={
                    "legacy/unversioned": StoredRecordShape(("id", "type"), ()),
                    "asgs-record/legacy-registry/v0": StoredRecordShape(("id", "type"), ()),
                },
            ),
        },
        format_version=2,
        object_types={
            "embedded": ObjectType(
                "embedded", ("item_id", "label"), ("count", "target"), "item_id"
            ),
            "payload_object": ObjectType("payload_object", ("payload",), ()),
        },
        tagged_unions={
            "change": TaggedUnionType(
                "change",
                "change_kind",
                {
                    "add": TaggedUnionVariant("add", ("change_kind", "path"), ("reason", "target")),
                    "remove": TaggedUnionVariant("remove", ("change_kind", "path"), ()),
                },
            )
        },
    )


def _strict_record(**overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "id": "demo.one",
        "type": "demo",
        "state": "active",
        "_meta": {
            "revision": 1,
            "last_transaction": _TRANSACTION,
            "schema_version": "asgs-record/demo/v1",
        },
    }
    record.update(overrides)
    return record


def _parsed(data: dict[str, object]) -> records.ParsedRecordMetadata:
    return records.parse_record_metadata(data)


def _assert_invalid(callable_: object) -> None:
    with pytest.raises(AsgsError) as caught:
        callable_()  # type: ignore[operator]
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {"record": _REPO_PATH}


def test_validate_field_value_accepts_known_enum_and_rejects_unknown_value() -> None:
    registry = _registry()
    field = registry.fields["state"]
    assert isinstance(field, FieldSpec)

    records.validate_field_value("active", field, registry, _REPO_PATH)
    _assert_invalid(lambda: records.validate_field_value("paused", field, registry, _REPO_PATH))


@pytest.mark.parametrize(
    "value",
    [
        {"item_id": "a"},
        {"item_id": "a", "label": "ok", "extra": "no"},
        {"item_id": "a", "label": "ok", "count": True},
    ],
    ids=["missing_required", "extra_key", "nested_type"],
)
def test_validate_field_value_rejects_invalid_closed_objects(value: object) -> None:
    registry = _registry()
    field = registry.fields["item"]
    assert isinstance(field, FieldSpec)

    _assert_invalid(lambda: records.validate_field_value(value, field, registry, _REPO_PATH))


@pytest.mark.parametrize(
    "items",
    [
        [],
        [
            {"item_id": "a", "label": "A"},
            {"item_id": "b", "label": "B"},
            {"item_id": "c", "label": "C"},
            {"item_id": "d", "label": "D"},
        ],
        [{"item_id": "a", "label": "A"}, {"item_id": "a", "label": "A"}],
        [{"item_id": "a", "label": 7}],
    ],
    ids=["below_min", "above_max", "duplicate", "invalid_item"],
)
def test_validate_field_value_enforces_object_list_constraints(items: object) -> None:
    registry = _registry()
    field = registry.fields["items"]
    assert isinstance(field, FieldSpec)

    _assert_invalid(lambda: records.validate_field_value(items, field, registry, _REPO_PATH))


def test_unique_object_items_keep_boolean_integer_and_float_distinct() -> None:
    registry = _registry()
    field = registry.fields["payload_items"]
    assert isinstance(field, FieldSpec)
    value = [
        {"payload": {"example.value": True}},
        {"payload": {"example.value": 1}},
        {"payload": {"example.value": 1.0}},
    ]

    records.validate_field_value(value, field, registry, _REPO_PATH)


@pytest.mark.parametrize(
    "value",
    [
        {"path": "x"},
        {"change_kind": "rename", "path": "x"},
        {"change_kind": "remove", "path": "x", "reason": "from-add-only"},
    ],
    ids=["missing_discriminator", "unknown_tag", "mixed_variant"],
)
def test_validate_field_value_rejects_invalid_tagged_unions(value: object) -> None:
    registry = _registry()
    field = registry.fields["change"]
    assert isinstance(field, FieldSpec)

    _assert_invalid(lambda: records.validate_field_value(value, field, registry, _REPO_PATH))


@pytest.mark.parametrize("stable_id", ["", "bad#anchor", 3])
def test_record_shape_rejects_invalid_stable_ids(stable_id: object) -> None:
    registry = _registry()
    data = _strict_record(item={"item_id": stable_id, "label": "A"})

    _assert_invalid(
        lambda: records.validate_record_shape(
            data,
            registry.record_types["demo"],
            registry,
            _REPO_PATH,
            metadata=_parsed(data),
        )
    )


def test_record_shape_rejects_duplicate_stable_ids_across_the_whole_record() -> None:
    registry = _registry()
    data = _strict_record(
        item={"item_id": "same", "label": "A"},
        items=[{"item_id": "same", "label": "B"}],
    )

    _assert_invalid(
        lambda: records.collect_stable_anchors(
            data,
            registry.record_types["demo"],
            registry,
            _REPO_PATH,
            metadata=_parsed(data),
        )
    )


def test_collect_stable_anchors_accepts_frozen_values_and_returns_all_ids() -> None:
    registry = _registry()
    mutable = _strict_record(
        item={"item_id": "one", "label": "A"},
        items=[{"item_id": "two", "label": "B"}],
    )
    frozen = MappingProxyType(
        {
            **mutable,
            "item": MappingProxyType({"item_id": "one", "label": "A"}),
            "items": (MappingProxyType({"item_id": "two", "label": "B"}),),
            "_meta": MappingProxyType(mutable["_meta"]),  # type: ignore[arg-type]
        }
    )

    anchors = records.collect_stable_anchors(
        frozen,
        registry.record_types["demo"],
        registry,
        _REPO_PATH,
        metadata=records.parse_record_metadata(frozen),
    )

    assert anchors == frozenset({"one", "two"})


def test_stored_record_shape_uses_the_metadata_selected_legacy_profile() -> None:
    registry = _registry()
    data = {"id": "legacy#id", "type": "demo", "legacy_note": "kept"}

    shape = records.stored_record_shape(
        registry.record_types["demo"], registry, records.parse_record_metadata(data)
    )

    assert shape == StoredRecordShape(("id", "type", "legacy_note"), ("labels", "legacy_target"))


@pytest.mark.parametrize(
    ("registry", "data", "operation"),
    [
        (_registry(), _strict_record(id="bad#id"), None),
        (
            _registry(),
            {
                "id": "bad#id",
                "type": "demo",
                "_meta": {
                    "revision": 1,
                    "last_transaction": _TRANSACTION,
                    "schema_version": "asgs-record/demo/legacy-incomplete/v0",
                    "migration_state": "legacy_incomplete",
                    "missing_fields": ["state"],
                    "migration_notes": [],
                },
            },
            None,
        ),
        (
            _registry(),
            {"id": "bad#id", "type": "demo", "legacy_note": "kept"},
            "create",
        ),
    ],
    ids=["strict", "incomplete", "v2_create"],
)
def test_v2_strict_incomplete_and_create_reject_ambiguous_top_level_ids(
    registry: Registry, data: dict[str, object], operation: str | None
) -> None:
    _assert_invalid(
        lambda: records.validate_record_shape(
            data,
            registry.record_types["demo"],
            registry,
            _REPO_PATH,
            metadata=records.parse_record_metadata(data),
            operation=operation,
        )
    )


def test_v1_wrapper_retains_exact_yaml_container_rules_while_v2_accepts_frozen_values() -> None:
    registry = _registry()
    field = registry.fields["labels"]
    assert isinstance(field, FieldSpec)

    records.validate_field_value(("one", "two"), field, registry, _REPO_PATH)
    records.validate_value_kind(["one", "two"], "list", "string", _REPO_PATH)
    _assert_invalid(
        lambda: records.validate_value_kind(("one", "two"), "list", "string", _REPO_PATH)
    )


def test_reference_walker_recurses_through_objects_lists_unions_and_legacy_shape() -> None:
    registry = _registry()
    data = _strict_record(
        item={"item_id": "one", "label": "A", "target": "demo.target#two"},
        items=[{"item_id": "two", "label": "B", "target": "missing.item"}],
        change={"change_kind": "add", "path": "x", "target": "demo.target"},
        targets=["demo.target", "missing.list"],
    )

    occurrences = iter_reference_occurrences(
        data,
        registry.record_types["demo"],
        registry,
        metadata=_parsed(data),
    )

    assert [
        (item.field_path, item.raw_reference, item.field.kind, item.field.target_types)
        for item in occurrences
    ] == [
        ("item.target", "demo.target#two", "reference", ("demo",)),
        ("items[0].target", "missing.item", "reference", ("demo",)),
        ("change.target", "demo.target", "reference", ("demo",)),
        ("targets[0]", "demo.target", "reference", ("demo",)),
        ("targets[1]", "missing.list", "reference", ("demo",)),
    ]

    legacy = {
        "id": "demo.legacy",
        "type": "demo",
        "legacy_note": "kept",
        "legacy_target": "missing.legacy",
    }
    legacy_occurrences = iter_reference_occurrences(
        legacy,
        registry.record_types["demo"],
        registry,
        metadata=_parsed(legacy),
    )
    assert [(item.field_path, item.raw_reference) for item in legacy_occurrences] == [
        ("legacy_target", "missing.legacy")
    ]


@pytest.mark.parametrize(
    ("raw_reference", "target_id", "anchor", "anchor_mode", "expected_code", "details"),
    [
        (
            "missing.record",
            "missing.record",
            None,
            "optional",
            ErrorCode.INVALID_REFERENCE,
            {
                "record": _REPO_PATH,
                "source_id": "demo.source",
                "field_path": "target",
                "reference": "missing.record",
                "reason": "target_missing",
                "target_id": "missing.record",
            },
        ),
        (
            "other.target",
            "other.target",
            None,
            "optional",
            ErrorCode.REFERENCE_TYPE_MISMATCH,
            {
                "record": _REPO_PATH,
                "source_id": "demo.source",
                "field_path": "target",
                "reference": "other.target",
                "target_id": "other.target",
                "expected_types": ("demo",),
                "actual_type": "other",
            },
        ),
        (
            "demo.target",
            "demo.target",
            None,
            "required",
            ErrorCode.REFERENCE_ANCHOR_MISSING,
            {
                "record": _REPO_PATH,
                "source_id": "demo.source",
                "field_path": "target",
                "reference": "demo.target",
                "target_id": "demo.target",
                "anchor": None,
                "reason": "required",
            },
        ),
        (
            "demo.target#unknown",
            "demo.target",
            "unknown",
            "optional",
            ErrorCode.REFERENCE_ANCHOR_MISSING,
            {
                "record": _REPO_PATH,
                "source_id": "demo.source",
                "field_path": "target",
                "reference": "demo.target#unknown",
                "target_id": "demo.target",
                "anchor": "unknown",
                "reason": "not_found",
            },
        ),
        (
            "demo.target#two",
            "demo.target",
            "two",
            "forbidden",
            ErrorCode.INVALID_REFERENCE,
            {
                "record": _REPO_PATH,
                "source_id": "demo.source",
                "field_path": "target",
                "reference": "demo.target#two",
                "reason": "anchor_forbidden",
                "target_id": "demo.target",
            },
        ),
        (
            "demo.target##two",
            "demo.target",
            "#two",
            "optional",
            ErrorCode.INVALID_REFERENCE,
            {
                "record": _REPO_PATH,
                "source_id": "demo.source",
                "field_path": "target",
                "reference": "demo.target##two",
                "reason": "malformed",
            },
        ),
        (
            "#two",
            "",
            "two",
            "optional",
            ErrorCode.INVALID_REFERENCE,
            {
                "record": _REPO_PATH,
                "source_id": "demo.source",
                "field_path": "target",
                "reference": "#two",
                "reason": "malformed",
            },
        ),
        (
            "demo.target#",
            "demo.target",
            None,
            "optional",
            ErrorCode.INVALID_REFERENCE,
            {
                "record": _REPO_PATH,
                "source_id": "demo.source",
                "field_path": "target",
                "reference": "demo.target#",
                "reason": "malformed",
                "target_id": "demo.target",
            },
        ),
    ],
)
def test_reference_validator_distinguishes_missing_type_and_anchor_failures(
    raw_reference: str,
    target_id: str,
    anchor: str | None,
    anchor_mode: str,
    expected_code: ErrorCode,
    details: dict[str, object],
) -> None:
    registry = _registry()
    target_data = _strict_record(id="demo.target", item={"item_id": "two", "label": "B"})
    other_data = {
        "id": "other.target",
        "type": "other",
        "_meta": {
            "revision": 1,
            "last_transaction": _TRANSACTION,
            "schema_version": "asgs-record/other/v1",
        },
    }
    record_set = records.RecordSet(
        {
            "demo.target": records.LoadedRecord(
                "demo.target", "demo", "records/demo.target.yaml", target_data, b"demo"
            ),
            "other.target": records.LoadedRecord(
                "other.target", "other", "records/other.target.yaml", other_data, b"other"
            ),
        }
    )
    occurrence = ReferenceOccurrence(
        source_id="demo.source",
        field_path="target",
        raw_reference=raw_reference,
        target_id=target_id,
        anchor=anchor,
        field=FieldSpec(
            "target",
            "target_ref",
            "reference",
            target_types=("demo",),
            anchor_mode=anchor_mode,
        ),
    )

    with pytest.raises(AsgsError) as caught:
        validate_reference_occurrence(occurrence, record_set, registry, _REPO_PATH)

    assert caught.value.code is expected_code
    assert caught.value.details == details


def test_reference_validator_accepts_plain_and_existing_stable_anchor_targets() -> None:
    registry = _registry()
    target_data = _strict_record(id="demo.target", item={"item_id": "two", "label": "B"})
    record_set = records.RecordSet(
        {
            "demo.target": records.LoadedRecord(
                "demo.target", "demo", "records/demo.target.yaml", target_data, b"demo"
            )
        }
    )
    for raw_reference, anchor, anchor_mode in (
        ("demo.target", None, "optional"),
        ("demo.target#two", "two", "optional"),
        ("demo.target#two", "two", "required"),
        ("demo.target", None, "forbidden"),
    ):
        field = FieldSpec(
            "target",
            "target_ref",
            "reference",
            target_types=("demo",),
            anchor_mode=anchor_mode,
        )
        validate_reference_occurrence(
            ReferenceOccurrence(
                "demo.source",
                "target",
                raw_reference,
                "demo.target",
                anchor,
                field,
            ),
            record_set,
            registry,
            _REPO_PATH,
        )
