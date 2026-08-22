"""Explicit final RecordSet validation contracts."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from asgs.errors import AsgsError, ErrorCode
from asgs.records import (
    LoadedRecord,
    RecordSet,
    diagnose_final_record_set,
    validate_final_record_set,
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


_TRANSACTION_ID = "mcp-" + "a" * 64


def _resolved_field(name: str, type_name: str, field_type: FieldType) -> FieldSpec:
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
        "optional_ref": FieldType(
            "optional_ref",
            "reference",
            target_types=("target",),
            anchor_mode="optional",
        ),
        "required_ref": FieldType(
            "required_ref",
            "reference",
            target_types=("target",),
            anchor_mode="required",
        ),
        "forbidden_ref": FieldType(
            "forbidden_ref",
            "reference",
            target_types=("target",),
            anchor_mode="forbidden",
        ),
        "optional_refs": FieldType("optional_refs", "list", item_type="optional_ref"),
        "nested": FieldType("nested", "object", object_type="nested"),
        "nested_list": FieldType("nested_list", "list", item_type="nested"),
        "change": FieldType("change", "tagged_union", union_type="change"),
    }
    fields = {
        "id": _resolved_field("id", "text", field_types["text"]),
        "type": _resolved_field("type", "text", field_types["text"]),
        "item_id": _resolved_field("item_id", "text", field_types["text"]),
        "change_kind": _resolved_field("change_kind", "text", field_types["text"]),
        "link": _resolved_field("link", "optional_ref", field_types["optional_ref"]),
        "required_link": _resolved_field(
            "required_link", "required_ref", field_types["required_ref"]
        ),
        "plain_link": _resolved_field("plain_link", "forbidden_ref", field_types["forbidden_ref"]),
        "links": _resolved_field("links", "optional_refs", field_types["optional_refs"]),
        "nested": _resolved_field("nested", "nested", field_types["nested"]),
        "nested_items": _resolved_field("nested_items", "nested_list", field_types["nested_list"]),
        "change": _resolved_field("change", "change", field_types["change"]),
    }
    legacy_shape = StoredRecordShape(("id", "type"), ("link",))
    return Registry(
        field_types,
        fields,
        {
            "source": RecordType(
                "source",
                ("id", "type"),
                (
                    "link",
                    "required_link",
                    "plain_link",
                    "links",
                    "nested",
                    "nested_items",
                    "change",
                ),
                current_schema="asgs-record/source/v1",
                legacy_read={
                    "legacy/unversioned": legacy_shape,
                    "asgs-record/legacy-registry/v0": legacy_shape,
                },
            ),
            "target": RecordType(
                "target",
                ("id", "type"),
                ("nested_items",),
                current_schema="asgs-record/target/v1",
                legacy_read={
                    "legacy/unversioned": StoredRecordShape(("id", "type"), ()),
                    "asgs-record/legacy-registry/v0": StoredRecordShape(("id", "type"), ()),
                },
            ),
        },
        format_version=2,
        object_types={"nested": ObjectType("nested", ("item_id",), ("link",), "item_id")},
        tagged_unions={
            "change": TaggedUnionType(
                "change",
                "change_kind",
                {"route": TaggedUnionVariant("route", ("change_kind",), ("link",))},
            )
        },
    )


def _metadata(record_type: str) -> dict[str, object]:
    return {
        "revision": 1,
        "last_transaction": _TRANSACTION_ID,
        "schema_version": f"asgs-record/{record_type}/v1",
    }


def _record(
    record_id: str,
    record_type: str,
    repo_path: str,
    **fields: object,
) -> LoadedRecord:
    data: dict[str, object] = {
        "id": record_id,
        "type": record_type,
        "_meta": _metadata(record_type),
    }
    data.update(fields)
    return LoadedRecord(record_id, record_type, repo_path, data, b"record")


def _target(
    record_id: str = "target.one",
    *,
    anchors: tuple[str, ...] = ("part.one",),
    repo_path: str = ".agent-state/records/targets/target.one.yaml",
) -> LoadedRecord:
    return _record(
        record_id,
        "target",
        repo_path,
        nested_items=[{"item_id": anchor} for anchor in anchors],
    )


def _source(
    record_id: str = "source.one",
    *,
    repo_path: str = ".agent-state/records/sources/source.one.yaml",
    **fields: object,
) -> LoadedRecord:
    return _record(record_id, "source", repo_path, **fields)


def _diagnostic_reasons(diagnostics: object) -> list[str]:
    return [str(item.details["reason"]) for item in diagnostics]  # type: ignore[attr-defined]


def test_final_validator_rejects_mapping_key_mismatch_with_exact_details() -> None:
    record = _source()
    records = RecordSet({"wrong.key": record})

    with pytest.raises(AsgsError) as caught:
        validate_final_record_set(records, _registry())

    assert caught.value.code is ErrorCode.RECORD_PATH_MISMATCH
    assert caught.value.details == {
        "record_id": "source.one",
        "repo_path": ".agent-state/records/sources/source.one.yaml",
        "reason": "mapping_key_mismatch",
    }


def test_diagnostics_report_duplicate_record_id_even_when_mapping_keys_must_differ() -> None:
    first = _source(repo_path=".agent-state/records/sources/first.yaml")
    second = _source(repo_path=".agent-state/records/sources/second.yaml")
    records = RecordSet({"source.one": first, "alias": second})

    diagnostics = diagnose_final_record_set(records, _registry())

    assert "duplicate_record_id" in _diagnostic_reasons(diagnostics)
    duplicate = next(
        item for item in diagnostics if item.details["reason"] == "duplicate_record_id"
    )
    assert duplicate.code is ErrorCode.RECORD_PATH_MISMATCH
    assert duplicate.details == {
        "record_id": "source.one",
        "repo_path": ".agent-state/records/sources/second.yaml",
        "reason": "duplicate_record_id",
    }


@pytest.mark.parametrize(
    "repo_path",
    [
        ".agent-state\\records\\sources\\source.one.yaml",
        ".agent-state/records/sources/source.one.yaml.",
        ".agent-state/records/CON/source.one.yaml",
    ],
)
def test_final_validator_rejects_noncanonical_or_nonportable_record_path(repo_path: str) -> None:
    records = RecordSet({"source.one": _source(repo_path=repo_path)})

    with pytest.raises(AsgsError) as caught:
        validate_final_record_set(records, _registry())

    assert caught.value.code is ErrorCode.RECORD_PATH_MISMATCH
    assert caught.value.details == {
        "record_id": "source.one",
        "repo_path": repo_path,
        "reason": "noncanonical_path",
    }


@pytest.mark.parametrize(
    ("first_path", "second_path"),
    [
        (
            ".agent-state/records/Sources/first.yaml",
            ".agent-state/records/sources/FIRST.yaml",
        ),
        (
            ".agent-state/records/café/first.yaml",
            ".agent-state/records/cafe\u0301/first.yaml",
        ),
    ],
)
def test_final_validator_rejects_cross_platform_path_collisions(
    first_path: str, second_path: str
) -> None:
    records = RecordSet(
        {
            "source.one": _source("source.one", repo_path=first_path),
            "source.two": _source("source.two", repo_path=second_path),
        }
    )

    with pytest.raises(AsgsError) as caught:
        validate_final_record_set(records, _registry())

    assert caught.value.code is ErrorCode.RECORD_PATH_MISMATCH
    assert caught.value.details == {
        "record_id": "source.two",
        "repo_path": second_path,
        "reason": "path_collision",
        "conflicting_record_id": "source.one",
        "collision_key": ".agent-state/records/sources/first.yaml"
        if "Sources" in first_path
        else ".agent-state/records/café/first.yaml",
    }


@pytest.mark.parametrize(
    ("field", "reference", "expected_code", "expected_reason"),
    [
        ("link", "#part.one", ErrorCode.INVALID_REFERENCE, "malformed"),
        ("link", "missing.target", ErrorCode.INVALID_REFERENCE, "target_missing"),
        ("link", "source.two", ErrorCode.REFERENCE_TYPE_MISMATCH, None),
        ("plain_link", "target.one#part.one", ErrorCode.INVALID_REFERENCE, "anchor_forbidden"),
        ("required_link", "target.one", ErrorCode.REFERENCE_ANCHOR_MISSING, "required"),
        (
            "required_link",
            "target.one#missing",
            ErrorCode.REFERENCE_ANCHOR_MISSING,
            "not_found",
        ),
    ],
)
def test_final_validator_checks_every_typed_reference_rule(
    field: str,
    reference: str,
    expected_code: ErrorCode,
    expected_reason: str | None,
) -> None:
    records_by_id = {
        "source.one": _source(**{field: reference}),
        "target.one": _target(),
    }
    if reference == "source.two":
        records_by_id["source.two"] = _source(
            "source.two", repo_path=".agent-state/records/sources/source.two.yaml"
        )
    records = RecordSet(records_by_id)

    with pytest.raises(AsgsError) as caught:
        validate_final_record_set(records, _registry())

    assert caught.value.code is expected_code
    if expected_reason is not None:
        assert caught.value.details["reason"] == expected_reason


@pytest.mark.parametrize(
    ("field", "value", "expected_path"),
    [
        ("nested", {"item_id": "local", "link": "missing.object"}, "nested.link"),
        (
            "nested_items",
            [{"item_id": "local", "link": "missing.list"}],
            "nested_items[0].link",
        ),
        (
            "change",
            {"change_kind": "route", "link": "missing.union"},
            "change.link",
        ),
        ("links", ["missing.zero"], "links[0]"),
    ],
)
def test_final_diagnostics_walk_nested_object_union_and_list_references(
    field: str, value: object, expected_path: str
) -> None:
    diagnostics = diagnose_final_record_set(
        RecordSet({"source.one": _source(**{field: value})}),
        _registry(),
    )

    assert len(diagnostics) == 1
    assert diagnostics[0].field_path == expected_path
    assert diagnostics[0].target.startswith("missing.")
    assert diagnostics[0].details["reason"] == "target_missing"


def test_anchor_removal_is_detected_for_external_and_self_references() -> None:
    external = _source(required_link="target.one#removed")
    self_target = _record(
        "target.one",
        "target",
        ".agent-state/records/targets/target.one.yaml",
        nested_items=[{"item_id": "kept", "link": "target.one#removed"}],
    )
    records = RecordSet({"source.one": external, "target.one": self_target})

    diagnostics = diagnose_final_record_set(records, _registry())

    missing_anchor_sources = {
        item.details["source_id"]
        for item in diagnostics
        if item.code is ErrorCode.REFERENCE_ANCHOR_MISSING
    }
    assert missing_anchor_sources == {"source.one", "target.one"}
    assert all(item.details["reason"] == "not_found" for item in diagnostics)


def test_diagnostics_use_stable_repo_field_target_sorting() -> None:
    records = RecordSet(
        {
            "source.z": _source(
                "source.z",
                repo_path=".agent-state/records/sources/z.yaml",
                links=["missing.z", "missing.a"],
            ),
            "source.a": _source(
                "source.a",
                repo_path=".agent-state/records/sources/a.yaml",
                change={"change_kind": "route", "link": "missing.m"},
            ),
        }
    )

    diagnostics = diagnose_final_record_set(records, _registry())
    keys = [(item.repo_path, item.field_path, item.target) for item in diagnostics]

    assert keys == sorted(keys)


def test_validation_error_priority_is_global_not_record_iteration_order() -> None:
    records = RecordSet(
        {
            "source.missing": _source(
                "source.missing",
                repo_path=".agent-state/records/sources/a.yaml",
                link="missing.target",
            ),
            "source.malformed": _source(
                "source.malformed",
                repo_path=".agent-state/records/sources/z.yaml",
                link="#part",
            ),
        }
    )

    with pytest.raises(AsgsError) as caught:
        validate_final_record_set(records, _registry())

    assert caught.value.code is ErrorCode.INVALID_REFERENCE
    assert caught.value.details["reason"] == "malformed"


def test_v1_dangling_reference_remains_readable_until_explicit_final_validation() -> None:
    fields: Mapping[str, FieldSpec] = {
        "id": FieldSpec("id", "string", "string"),
        "type": FieldSpec("type", "string", "string"),
        "link": FieldSpec("link", "reference", "reference"),
    }
    registry = Registry(
        {},
        fields,
        {"source": RecordType("source", ("id", "type"), ("link",))},
    )
    record = LoadedRecord(
        "source.one",
        "source",
        ".agent-state/records/sources/source.one.yaml",
        {"id": "source.one", "type": "source", "link": "missing.target"},
        b"record",
    )
    records = RecordSet({"source.one": record})

    # Construction models the existing loader/query compatibility boundary: no implicit final check.
    assert records.by_id["source.one"].data["link"] == "missing.target"

    with pytest.raises(AsgsError) as caught:
        validate_final_record_set(records, registry)

    assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
