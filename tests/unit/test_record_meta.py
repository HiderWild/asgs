"""System-managed record metadata contracts."""

from __future__ import annotations

import math
from types import MappingProxyType
from typing import Any

import pytest
from pydantic import ValidationError


_TRANSACTION_ID = "mcp-" + "a" * 64


def _legacy_two_key_record() -> dict[str, object]:
    return {
        "id": "demo.example",
        "type": "demo",
        "_meta": {"revision": 1, "last_transaction": _TRANSACTION_ID},
    }


def _strict_record(**metadata_updates: object) -> dict[str, object]:
    metadata: dict[str, object] = {
        "revision": 2,
        "last_transaction": _TRANSACTION_ID,
        "schema_version": "asgs-record/demo/v1",
    }
    metadata.update(metadata_updates)
    return {"id": "demo.example", "type": "demo", "_meta": metadata}


def _incomplete_record(**metadata_updates: object) -> dict[str, object]:
    metadata: dict[str, object] = {
        "revision": 2,
        "last_transaction": _TRANSACTION_ID,
        "schema_version": "asgs-record/demo/legacy-incomplete/v0",
        "migration_state": "legacy_incomplete",
        "missing_fields": ["summary"],
        "migration_notes": ["summary was not present in the legacy record"],
    }
    metadata.update(metadata_updates)
    return {"id": "demo.example", "type": "demo", "_meta": metadata}


def _incomplete_record_with_present_missing_field() -> dict[str, object]:
    record = _incomplete_record()
    record["summary"] = "already present"
    return record


def test_record_metadata_is_importable() -> None:
    from asgs.records import (
        MetadataFailureReason,
        MetadataState,
        ParsedRecordMetadata,
        RecordMeta,
        RecordMetadataError,
        effective_revision,
        migration_missing_fields,
        parse_record_meta,
        parse_record_metadata,
        thaw_json,
        validate_live_record_metadata,
        with_migrated_meta,
        with_record_meta,
    )

    assert MetadataFailureReason is not None
    assert MetadataState is not None
    assert ParsedRecordMetadata is not None
    assert RecordMeta is not None
    assert issubclass(RecordMetadataError, ValueError)
    assert callable(effective_revision)
    assert callable(migration_missing_fields)
    assert callable(parse_record_meta)
    assert callable(parse_record_metadata)
    assert callable(thaw_json)
    assert callable(validate_live_record_metadata)
    assert callable(with_migrated_meta)
    assert callable(with_record_meta)


def test_metadata_parser_classifies_all_four_storage_shapes() -> None:
    from asgs.records.meta import MetadataState, parse_record_metadata

    unversioned = parse_record_metadata({"id": "demo.example", "type": "demo"})
    legacy = parse_record_metadata(_legacy_two_key_record())
    strict = parse_record_metadata(_strict_record())
    incomplete = parse_record_metadata(_incomplete_record())

    assert unversioned.state is MetadataState.LEGACY_UNVERSIONED
    assert unversioned.effective_schema == "legacy/unversioned"
    assert unversioned.meta is None
    assert legacy.state is MetadataState.LEGACY_REGISTRY
    assert legacy.effective_schema == "asgs-record/legacy-registry/v0"
    assert strict.state is MetadataState.STRICT
    assert strict.effective_schema == "asgs-record/demo/v1"
    assert incomplete.state is MetadataState.LEGACY_INCOMPLETE
    assert incomplete.effective_schema == "asgs-record/demo/legacy-incomplete/v0"


def test_metadata_model_dump_preserves_each_exact_wire_shape() -> None:
    from asgs.records.meta import parse_record_metadata

    legacy = parse_record_metadata(_legacy_two_key_record()).meta
    strict = parse_record_metadata(_strict_record()).meta
    migrated = parse_record_metadata(
        _strict_record(
            migration_state="complete",
            missing_fields=[],
            migration_notes=[],
        )
    ).meta
    incomplete = parse_record_metadata(_incomplete_record()).meta

    assert legacy is not None
    assert strict is not None
    assert migrated is not None
    assert incomplete is not None
    assert legacy.model_dump() == {
        "revision": 1,
        "last_transaction": _TRANSACTION_ID,
    }
    assert strict.model_dump() == {
        "revision": 2,
        "last_transaction": _TRANSACTION_ID,
        "schema_version": "asgs-record/demo/v1",
    }
    assert migrated.model_dump() == {
        "revision": 2,
        "last_transaction": _TRANSACTION_ID,
        "schema_version": "asgs-record/demo/v1",
        "migration_state": "complete",
        "missing_fields": [],
        "migration_notes": [],
    }
    assert incomplete.model_dump() == {
        "revision": 2,
        "last_transaction": _TRANSACTION_ID,
        "schema_version": "asgs-record/demo/legacy-incomplete/v0",
        "migration_state": "legacy_incomplete",
        "missing_fields": ["summary"],
        "migration_notes": ["summary was not present in the legacy record"],
    }


def test_metadata_model_dump_honors_pydantic_field_filters() -> None:
    from asgs.records.meta import parse_record_metadata

    metadata = parse_record_metadata(
        _strict_record(
            migration_state="complete",
            missing_fields=[],
            migration_notes=[],
        )
    ).meta

    assert metadata is not None
    assert metadata.model_dump(exclude={"last_transaction"}) == {
        "revision": 2,
        "schema_version": "asgs-record/demo/v1",
        "migration_state": "complete",
        "missing_fields": [],
        "migration_notes": [],
    }
    assert metadata.model_dump(include={"migration_notes"}) == {
        "migration_notes": [],
    }


def test_effective_revision_defaults_legacy_records_to_zero() -> None:
    from asgs.records.meta import effective_revision

    assert effective_revision({"id": "task.legacy", "type": "task"}) == 0


def test_parse_record_meta_returns_validated_immutable_metadata() -> None:
    from asgs.records.meta import RecordMeta, parse_record_meta

    metadata = parse_record_meta({"_meta": {"revision": 1, "last_transaction": _TRANSACTION_ID}})

    assert metadata == RecordMeta(revision=1, last_transaction=_TRANSACTION_ID)
    assert metadata is not None
    with pytest.raises(ValidationError):
        metadata.revision = 2  # type: ignore[misc]


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        [],
        {"revision": 1},
        {"revision": 1, "last_transaction": _TRANSACTION_ID, "extra": "nope"},
        {"revision": 0, "last_transaction": _TRANSACTION_ID},
        {"revision": True, "last_transaction": _TRANSACTION_ID},
        {"revision": 1, "last_transaction": "txn.test.0001"},
    ],
)
def test_parse_record_meta_rejects_invalid_system_metadata(metadata: object) -> None:
    from asgs.records.meta import (
        MetadataFailureReason,
        RecordMetadataError,
        parse_record_meta,
    )

    with pytest.raises(RecordMetadataError) as caught:
        parse_record_meta({"_meta": metadata})

    assert caught.value.reason is MetadataFailureReason.INVALID_SHAPE


@pytest.mark.parametrize(
    "schema_version",
    [
        "asgs-record/d\u00e9mo/v1",
        "asgs-record/demo/v2",
        "asgs-record/demo/legacy-incomplete/v1",
        "asgs-record/demo/v1/extra",
        " asgs-record/demo/v1",
    ],
)
def test_metadata_parser_rejects_non_ascii_and_unknown_schema_grammar(
    schema_version: str,
) -> None:
    from asgs.records.meta import (
        MetadataFailureReason,
        RecordMetadataError,
        parse_record_metadata,
    )

    with pytest.raises(RecordMetadataError) as caught:
        parse_record_metadata(_strict_record(schema_version=schema_version))

    assert caught.value.reason is MetadataFailureReason.INVALID_SHAPE


def test_metadata_parser_reports_schema_type_mismatch_separately() -> None:
    from asgs.records.meta import (
        MetadataFailureReason,
        RecordMetadataError,
        parse_record_metadata,
    )

    record = _strict_record()
    record["type"] = "other"

    with pytest.raises(RecordMetadataError) as caught:
        parse_record_metadata(record)

    assert caught.value.reason is MetadataFailureReason.SCHEMA_TYPE_MISMATCH


@pytest.mark.parametrize(
    "metadata",
    [
        {"revision": 1, "last_transaction": _TRANSACTION_ID, "schema_version": None},
        {
            "revision": 1,
            "last_transaction": _TRANSACTION_ID,
            "schema_version": "asgs-record/demo/v1",
            "migration_state": None,
        },
        {
            "revision": 1,
            "last_transaction": _TRANSACTION_ID,
            "schema_version": "asgs-record/demo/v1",
            "unknown": "value",
        },
    ],
)
def test_metadata_parser_rejects_explicit_null_and_unknown_keys(
    metadata: dict[str, object],
) -> None:
    from asgs.records.meta import (
        MetadataFailureReason,
        RecordMetadataError,
        parse_record_metadata,
    )

    with pytest.raises(RecordMetadataError) as caught:
        parse_record_metadata({"id": "demo.example", "type": "demo", "_meta": metadata})

    assert caught.value.reason is MetadataFailureReason.INVALID_SHAPE


@pytest.mark.parametrize(
    "missing_key",
    [
        "schema_version",
        "migration_state",
        "missing_fields",
        "migration_notes",
    ],
)
def test_incomplete_metadata_requires_all_six_fields(missing_key: str) -> None:
    from asgs.records.meta import RecordMetadataError, parse_record_metadata

    record = _incomplete_record()
    metadata = record["_meta"]
    assert isinstance(metadata, dict)
    del metadata[missing_key]

    with pytest.raises(RecordMetadataError):
        parse_record_metadata(record)


@pytest.mark.parametrize(
    "record",
    [
        _incomplete_record(missing_fields=[]),
        _incomplete_record(missing_fields=[""]),
        _incomplete_record(missing_fields=["summary", "summary"]),
        _incomplete_record(missing_fields=["id"]),
        _incomplete_record(missing_fields=["type"]),
        _incomplete_record(missing_fields=["_meta"]),
        _incomplete_record_with_present_missing_field(),
        _strict_record(migration_state="complete", missing_fields=["summary"]),
        _strict_record(migration_state="complete"),
        _strict_record(migration_notes=[]),
    ],
)
def test_metadata_parser_rejects_illegal_migration_field_combinations(
    record: dict[str, object],
) -> None:
    from asgs.records.meta import RecordMetadataError, parse_record_metadata

    with pytest.raises(RecordMetadataError):
        parse_record_metadata(record)


def test_with_record_meta_thaws_data_and_preserves_complete_metadata() -> None:
    from asgs.records.meta import with_record_meta

    source = MappingProxyType(
        {
            "id": "task.example",
            "type": "task",
            "tags": (MappingProxyType({"name": "before"}),),
            "_meta": MappingProxyType(
                {
                    "revision": 2,
                    "last_transaction": _TRANSACTION_ID,
                    "schema_version": "asgs-record/task/v1",
                    "migration_state": "complete",
                    "missing_fields": (),
                    "migration_notes": ("preserve me",),
                }
            ),
        }
    )

    result = with_record_meta(source, 3, _TRANSACTION_ID)
    result["tags"][0]["name"] = "after"  # type: ignore[index]
    result["_meta"]["migration_notes"].append("after")  # type: ignore[index,union-attr]

    assert result == {
        "id": "task.example",
        "type": "task",
        "tags": [{"name": "after"}],
        "_meta": {
            "revision": 3,
            "last_transaction": _TRANSACTION_ID,
            "schema_version": "asgs-record/task/v1",
            "migration_state": "complete",
            "missing_fields": [],
            "migration_notes": ["preserve me", "after"],
        },
    }
    assert source["tags"][0]["name"] == "before"  # type: ignore[index]
    assert source["_meta"]["migration_notes"] == ("preserve me",)  # type: ignore[index]


@pytest.mark.parametrize("invalid_kind", ["cycle", "nonfinite"])
def test_with_record_meta_rejects_invalid_old_metadata(invalid_kind: str) -> None:
    from asgs.records.meta import RecordMetadataError, with_record_meta

    if invalid_kind == "cycle":
        cyclic_metadata: dict[str, object] = {}
        cyclic_metadata["self"] = cyclic_metadata
        old_metadata: object = cyclic_metadata
    else:
        old_metadata = math.inf
    source = {"id": "task.example", "_meta": old_metadata}

    with pytest.raises(RecordMetadataError):
        with_record_meta(source, 3, _TRANSACTION_ID)

    assert source["_meta"] is old_metadata


def test_with_record_meta_create_can_write_strict_metadata() -> None:
    from asgs.records.meta import with_record_meta

    result = with_record_meta(
        {"id": "demo.example", "type": "demo"},
        1,
        _TRANSACTION_ID,
        operation="create",
        new_schema_version="asgs-record/demo/v1",
    )

    assert result["_meta"] == {
        "revision": 1,
        "last_transaction": _TRANSACTION_ID,
        "schema_version": "asgs-record/demo/v1",
    }


@pytest.mark.parametrize("operation", ["update", "invalid"])
def test_with_record_meta_rejects_new_schema_outside_create(operation: Any) -> None:
    from asgs.records.meta import with_record_meta

    with pytest.raises(ValueError):
        with_record_meta(
            {"id": "demo.example", "type": "demo"},
            1,
            _TRANSACTION_ID,
            operation=operation,
            new_schema_version="asgs-record/demo/v1",
        )


def test_with_record_meta_rejects_new_schema_when_metadata_already_exists() -> None:
    from asgs.records.meta import with_record_meta

    with pytest.raises(ValueError):
        with_record_meta(
            _legacy_two_key_record(),
            2,
            _TRANSACTION_ID,
            operation="create",
            new_schema_version="asgs-record/demo/v1",
        )


def _registry_for_live_policy(
    *,
    version: int,
    legacy_schemas: tuple[str, ...] = (),
    transitional: str | None = "asgs-record/demo/legacy-incomplete/v0",
) -> tuple[object, object]:
    from asgs.schema import RecordType, Registry, StoredRecordShape

    legacy_read = {
        schema: StoredRecordShape(required=("id", "type"), optional=()) for schema in legacy_schemas
    }
    record_type = RecordType(
        name="demo",
        required=("id", "type", "summary"),
        optional=(),
        current_schema="asgs-record/demo/v1" if version == 2 else None,
        legacy_read=legacy_read,
        transitional_schema=transitional if version == 2 else None,
    )
    registry = Registry(
        field_types={},
        fields={},
        record_types={"demo": record_type},
        format_version=version,
    )
    return registry, record_type


@pytest.mark.parametrize("record", [_strict_record(), _incomplete_record()])
def test_live_metadata_policy_rejects_strict_shapes_for_registry_v1(
    record: dict[str, object],
) -> None:
    from asgs.records.meta import (
        MetadataFailureReason,
        RecordMetadataError,
        parse_record_metadata,
        validate_live_record_metadata,
    )

    registry, record_type = _registry_for_live_policy(version=1)

    with pytest.raises(RecordMetadataError) as caught:
        validate_live_record_metadata(
            parse_record_metadata(record),
            registry=registry,
            record_type=record_type,
        )

    assert caught.value.reason is MetadataFailureReason.SCHEMA_TYPE_MISMATCH


@pytest.mark.parametrize(
    "record",
    [
        {"id": "demo.example", "type": "demo"},
        _legacy_two_key_record(),
    ],
)
def test_live_metadata_policy_accepts_legacy_shapes_for_registry_v1(
    record: dict[str, object],
) -> None:
    from asgs.records.meta import parse_record_metadata, validate_live_record_metadata

    registry, record_type = _registry_for_live_policy(version=1)

    validate_live_record_metadata(
        parse_record_metadata(record),
        registry=registry,
        record_type=record_type,
    )


@pytest.mark.parametrize(
    ("record", "profile"),
    [
        ({"id": "demo.example", "type": "demo"}, "legacy/unversioned"),
        (_legacy_two_key_record(), "asgs-record/legacy-registry/v0"),
    ],
)
def test_live_metadata_policy_requires_matching_v2_legacy_profile(
    record: dict[str, object], profile: str
) -> None:
    from asgs.records.meta import (
        MetadataFailureReason,
        RecordMetadataError,
        parse_record_metadata,
        validate_live_record_metadata,
    )

    missing_registry, missing_record_type = _registry_for_live_policy(version=2)
    with pytest.raises(RecordMetadataError) as caught:
        validate_live_record_metadata(
            parse_record_metadata(record),
            registry=missing_registry,
            record_type=missing_record_type,
        )
    assert caught.value.reason is MetadataFailureReason.SCHEMA_TYPE_MISMATCH

    registry, record_type = _registry_for_live_policy(
        version=2,
        legacy_schemas=(profile,),
    )
    validate_live_record_metadata(
        parse_record_metadata(record),
        registry=registry,
        record_type=record_type,
    )


def test_live_metadata_policy_requires_exact_current_schema() -> None:
    from asgs.records.meta import (
        RecordMetadataError,
        parse_record_metadata,
        validate_live_record_metadata,
    )
    from asgs.schema import RecordType, Registry

    registry, _ = _registry_for_live_policy(version=2)
    wrong_record_type = RecordType(
        name="demo",
        required=("id", "type"),
        optional=(),
        current_schema="asgs-record/demo/v2",
    )
    wrong_registry = Registry(
        field_types={},
        fields={},
        record_types={"demo": wrong_record_type},
        format_version=2,
    )

    validate_live_record_metadata(
        parse_record_metadata(_strict_record()),
        registry=registry,
        record_type=registry.record_types["demo"],
    )
    with pytest.raises(RecordMetadataError):
        validate_live_record_metadata(
            parse_record_metadata(_strict_record()),
            registry=wrong_registry,
            record_type=wrong_record_type,
        )


def test_live_metadata_policy_requires_declared_transitional_schema() -> None:
    from asgs.records.meta import (
        RecordMetadataError,
        parse_record_metadata,
        validate_live_record_metadata,
    )

    registry, record_type = _registry_for_live_policy(version=2)
    validate_live_record_metadata(
        parse_record_metadata(_incomplete_record()),
        registry=registry,
        record_type=record_type,
    )

    missing_registry, missing_record_type = _registry_for_live_policy(
        version=2,
        transitional=None,
    )
    with pytest.raises(RecordMetadataError):
        validate_live_record_metadata(
            parse_record_metadata(_incomplete_record()),
            registry=missing_registry,
            record_type=missing_record_type,
        )


@pytest.mark.parametrize("invalid_kind", ["cycle", "nonfinite"])
def test_with_record_meta_still_rejects_invalid_user_fields(invalid_kind: str) -> None:
    from asgs.records.meta import with_record_meta

    if invalid_kind == "cycle":
        cyclic_value: list[object] = []
        cyclic_value.append(cyclic_value)
        invalid_value: object = cyclic_value
    else:
        invalid_value = math.inf

    with pytest.raises(ValueError):
        with_record_meta(
            {"id": "task.example", "annotations": invalid_value},
            3,
            _TRANSACTION_ID,
        )


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_thaw_json_rejects_non_finite_floats(value: float) -> None:
    from asgs.records.meta import thaw_json

    with pytest.raises(ValueError):
        thaw_json(value)


def test_thaw_json_rejects_cycles() -> None:
    from asgs.records.meta import thaw_json

    cyclic: list[object] = []
    cyclic.append(cyclic)

    with pytest.raises(ValueError):
        thaw_json(cyclic)
