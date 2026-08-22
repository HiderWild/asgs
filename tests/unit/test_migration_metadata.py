"""Migration-metadata write helper contracts (Phase 1D Task 1)."""

from __future__ import annotations

from typing import Any

import pytest


_TRANSACTION_ID = "mcp-" + "a" * 64
_NEXT_TRANSACTION_ID = "mcp-" + "b" * 64


def _legacy_record(revision: int = 1) -> dict[str, object]:
    """An already-existing legacy record whose required business field is present."""
    return {
        "id": "demo.example",
        "type": "demo",
        "summary": "a summary",
        "_meta": {"revision": revision, "last_transaction": _TRANSACTION_ID},
    }


def _legacy_record_without_summary(revision: int = 1) -> dict[str, object]:
    """An already-existing legacy record missing one required business field."""
    return {
        "id": "demo.example",
        "type": "demo",
        "_meta": {"revision": revision, "last_transaction": _TRANSACTION_ID},
    }


def _registry() -> tuple[Any, Any]:
    from asgs.schema import FieldSpec, FieldType, RecordType, Registry

    text = FieldType("text", "string")
    field = lambda name: FieldSpec(name, "text", "string")  # noqa: E731
    record_type = RecordType(
        name="demo",
        required=("id", "type", "summary"),
        optional=(),
        current_schema="asgs-record/demo/v1",
        transitional_schema="asgs-record/demo/legacy-incomplete/v0",
    )
    registry = Registry(
        field_types={"text": text},
        fields={"id": field("id"), "type": field("type"), "summary": field("summary")},
        record_types={"demo": record_type},
        format_version=2,
    )
    return registry, record_type


def test_migration_metadata_is_importable() -> None:
    from asgs.records import (
        migration_missing_fields,
        with_migrated_meta,
    )

    assert callable(migration_missing_fields)
    assert callable(with_migrated_meta)


def test_migrated_meta_complete_form() -> None:
    from asgs.records.meta import with_migrated_meta

    result = with_migrated_meta(
        _legacy_record(),
        2,
        _NEXT_TRANSACTION_ID,
        schema_version="asgs-record/demo/v1",
        migration_state="complete",
    )

    assert result == {
        "id": "demo.example",
        "type": "demo",
        "summary": "a summary",
        "_meta": {
            "revision": 2,
            "last_transaction": _NEXT_TRANSACTION_ID,
            "schema_version": "asgs-record/demo/v1",
            "migration_state": "complete",
            "missing_fields": [],
        },
    }


def test_migrated_meta_incomplete_form() -> None:
    from asgs.records.meta import with_migrated_meta

    result = with_migrated_meta(
        _legacy_record_without_summary(),
        2,
        _NEXT_TRANSACTION_ID,
        schema_version="asgs-record/demo/legacy-incomplete/v0",
        migration_state="legacy_incomplete",
        missing_fields=("summary",),
        migration_notes=("summary was absent from the legacy record",),
    )

    assert result["_meta"] == {
        "revision": 2,
        "last_transaction": _NEXT_TRANSACTION_ID,
        "schema_version": "asgs-record/demo/legacy-incomplete/v0",
        "migration_state": "legacy_incomplete",
        "missing_fields": ["summary"],
        "migration_notes": ["summary was absent from the legacy record"],
    }


def test_migrated_meta_bumps_revision_and_updates_transaction() -> None:
    from asgs.records.meta import with_migrated_meta

    result = with_migrated_meta(
        _legacy_record(revision=7),
        8,
        _NEXT_TRANSACTION_ID,
        schema_version="asgs-record/demo/v1",
        migration_state="complete",
    )

    assert result["_meta"]["revision"] == 8
    assert result["_meta"]["last_transaction"] == _NEXT_TRANSACTION_ID
    assert result["_meta"]["last_transaction"] != _TRANSACTION_ID


def test_migrated_meta_preserves_unknown_business_fields() -> None:
    from asgs.records.meta import with_migrated_meta

    source = _legacy_record()
    source["notes"] = "keep me"

    result = with_migrated_meta(
        source,
        2,
        _NEXT_TRANSACTION_ID,
        schema_version="asgs-record/demo/v1",
        migration_state="complete",
    )

    assert result["notes"] == "keep me"
    assert source["notes"] == "keep me"


@pytest.mark.parametrize(
    ("kwargs", "detail"),
    [
        (
            {
                "schema_version": "asgs-record/demo/v1",
                "migration_state": "complete",
                "missing_fields": ("summary",),
            },
            "complete migration with non-empty missing_fields",
        ),
        (
            {
                "schema_version": "asgs-record/demo/legacy-incomplete/v0",
                "migration_state": "legacy_incomplete",
            },
            "incomplete migration with empty missing_fields",
        ),
        (
            {
                "schema_version": "asgs-record/demo/legacy-incomplete/v0",
                "migration_state": "legacy_incomplete",
                "missing_fields": ("summary",),
            },
            "incomplete migration without migration_notes",
        ),
        (
            {
                "schema_version": "asgs-record/demo/legacy-incomplete/v0",
                "migration_state": "complete",
            },
            "complete migration with a legacy-incomplete schema",
        ),
        (
            {
                "schema_version": "asgs-record/demo/v1",
                "migration_state": "legacy_incomplete",
                "missing_fields": ("summary",),
                "migration_notes": ("note",),
            },
            "incomplete migration with a v1 schema",
        ),
    ],
)
def test_migrated_meta_rejects_illegal_combinations(kwargs: dict[str, object], detail: str) -> None:
    from asgs.records.meta import with_migrated_meta

    with pytest.raises(ValueError):
        with_migrated_meta(
            _legacy_record_without_summary(),
            2,
            _NEXT_TRANSACTION_ID,
            **kwargs,
        )


def test_with_record_meta_update_does_not_produce_migration_fields() -> None:
    from asgs.records.meta import with_record_meta

    result = with_record_meta(
        _legacy_record(),
        2,
        _NEXT_TRANSACTION_ID,
        operation="update",
    )

    meta = result["_meta"]
    assert isinstance(meta, dict)
    assert "schema_version" not in meta
    assert "migration_state" not in meta
    assert "missing_fields" not in meta
    assert "migration_notes" not in meta


def test_migration_missing_fields_complete_and_partial() -> None:
    from asgs.records.meta import migration_missing_fields

    registry, record_type = _registry()

    complete = migration_missing_fields(
        {"id": "x", "type": "demo", "summary": "s"},
        record_type,
        registry,
    )
    assert complete == ()

    partial = migration_missing_fields(
        {"id": "x", "type": "demo"},
        record_type,
        registry,
    )
    assert partial == ("summary",)


def test_migration_missing_fields_excludes_reserved_fields() -> None:
    from asgs.records.meta import migration_missing_fields

    registry, record_type = _registry()

    # id/type are absent but reserved; they must not appear in the missing set.
    missing = migration_missing_fields(
        {"summary": "s"},
        record_type,
        registry,
    )
    assert missing == ()


def test_incomplete_output_passes_validate_record_shape_with_matching_missing() -> None:
    from asgs.records.meta import parse_record_metadata, with_migrated_meta
    from asgs.records.validation import validate_record_shape

    registry, record_type = _registry()

    result = with_migrated_meta(
        _legacy_record_without_summary(),
        2,
        _NEXT_TRANSACTION_ID,
        schema_version="asgs-record/demo/legacy-incomplete/v0",
        migration_state="legacy_incomplete",
        missing_fields=("summary",),
        migration_notes=("summary was absent",),
    )

    validate_record_shape(
        result,
        record_type,
        registry,
        "records/demo.example",
        metadata=parse_record_metadata(result),
    )


def test_complete_output_passes_validate_record_shape() -> None:
    from asgs.records.meta import parse_record_metadata, with_migrated_meta
    from asgs.records.validation import validate_record_shape

    registry, record_type = _registry()

    result = with_migrated_meta(
        _legacy_record(),
        2,
        _NEXT_TRANSACTION_ID,
        schema_version="asgs-record/demo/v1",
        migration_state="complete",
    )

    validate_record_shape(
        result,
        record_type,
        registry,
        "records/demo.example",
        metadata=parse_record_metadata(result),
    )
