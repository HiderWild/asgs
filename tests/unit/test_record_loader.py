"""Registry-driven YAML record loading contracts."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import FrozenInstanceError
from datetime import date
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Iterator, Mapping, cast

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.project import load_project_context

if TYPE_CHECKING:
    from asgs.records import LoadedRecord
    from asgs.schema.models import Registry


_PROJECT_FIXTURE = Path(__file__).parents[1] / "fixtures" / "project" / ".agent-state"


def _install_fixture_tree(project: Path) -> Path:
    state_root = project / ".agent-state"
    shutil.copytree(_PROJECT_FIXTURE / "registry", state_root / "registry")
    shutil.copytree(_PROJECT_FIXTURE / "records", state_root / "records")
    return state_root


def _write_card(path: Path, record_id: str, *, record_type: str = "task") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"id: {record_id}\ntype: {record_type}\nsummary: Example\nstatus: active\n",
        encoding="utf-8",
    )


def _git(root: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=root,
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="strict",
        text=True,
    )
    return completed.stdout


def _json_size(value: object) -> int:
    serialized = json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return len(serialized)


def _load_with_fixture_card(fixture_project: Path, content: bytes) -> None:
    from asgs.records import load_records
    from asgs.schema.registry import load_registry

    state_root = _install_fixture_tree(fixture_project)
    (state_root / "records" / "tasks" / "task.example.yaml").write_bytes(content)
    load_records(state_root / "records", load_registry(load_project_context(fixture_project)))


def _load_with_annotations(fixture_project: Path, annotations: object) -> LoadedRecord:
    from asgs.records import load_records
    from asgs.schema.registry import load_registry

    state_root = _install_fixture_tree(fixture_project)
    record_path = state_root / "records" / "tasks" / "task.example.yaml"
    document = yaml.safe_load(record_path.read_text(encoding="utf-8"))
    document["annotations"] = annotations
    record_path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return load_records(
        state_root / "records", load_registry(load_project_context(fixture_project))
    ).by_id["task.example"]


def _load_custom_kind(fixture_project: Path, kind: str, value: object) -> LoadedRecord:
    from asgs.records import load_records
    from asgs.schema.models import FieldSpec, RecordType, Registry

    records_dir = fixture_project / ".agent-state" / "records"
    records_dir.mkdir(parents=True)
    record_path = records_dir / "custom.yaml"
    record_path.write_text(
        yaml.safe_dump({"id": "custom.one", "type": "custom", "value": value}),
        encoding="utf-8",
    )
    fields = {
        "id": FieldSpec("id", "string", "string"),
        "type": FieldSpec("type", "string", "string"),
        "value": FieldSpec("value", kind, kind),
    }
    registry = Registry({}, fields, {"custom": RecordType("custom", ("id", "type", "value"), ())})
    return load_records(records_dir, registry).by_id["custom.one"]


def _v2_profile_registry(*, allow_legacy: bool = True) -> Registry:
    from asgs.schema.models import FieldSpec, FieldType, RecordType, Registry, StoredRecordShape

    text = FieldType("text", "string")
    fields = {
        name: FieldSpec(name, "text", "string")
        for name in (
            "id",
            "type",
            "new_required",
            "second_required",
            "current_optional",
            "old_field",
            "computed_display",
        )
    }
    legacy = StoredRecordShape(("id", "type", "old_field"), ())
    legacy_read = (
        {
            "legacy/unversioned": legacy,
            "asgs-record/legacy-registry/v0": legacy,
        }
        if allow_legacy
        else {}
    )
    return Registry(
        {"text": text},
        fields,
        {
            "demo": RecordType(
                "demo",
                ("id", "type", "new_required", "second_required"),
                ("current_optional",),
                computed=("computed_display",),
                current_schema="asgs-record/demo/v1",
                legacy_read=legacy_read,
                transitional_schema="asgs-record/demo/legacy-incomplete/v0",
            )
        },
        format_version=2,
    )


def _meta(*, schema: str = "asgs-record/demo/v1") -> dict[str, object]:
    return {
        "revision": 1,
        "last_transaction": "mcp-" + "a" * 64,
        "schema_version": schema,
    }


def _load_v2(document: Mapping[str, object], *, allow_legacy: bool = True) -> LoadedRecord:
    from asgs.records import load_record_bytes

    return load_record_bytes(
        yaml.safe_dump(dict(document), sort_keys=False).encode("utf-8"),
        ".agent-state/records/demos/demo.one.yaml",
        _v2_profile_registry(allow_legacy=allow_legacy),
    )


def test_record_loader_is_importable() -> None:
    from asgs.records import load_records

    assert callable(load_records)


def test_load_records_returns_exact_immutable_fixture_card(fixture_project: Path) -> None:
    from asgs.records import LoadedRecord, RecordSet, load_records
    from asgs.schema.registry import load_registry

    state_root = _install_fixture_tree(fixture_project)
    record_path = state_root / "records" / "tasks" / "task.example.yaml"

    result = load_records(
        state_root / "records", load_registry(load_project_context(fixture_project))
    )

    assert isinstance(result, RecordSet)
    assert isinstance(result.by_id, MappingProxyType)
    assert tuple(result.by_id) == ("task.example",)
    record = result.by_id["task.example"]
    assert isinstance(record, LoadedRecord)
    assert record.record_id == "task.example"
    assert record.type == "task"
    assert record.repo_path == ".agent-state/records/tasks/task.example.yaml"
    assert record.raw_bytes == record_path.read_bytes()
    assert isinstance(record.data, MappingProxyType)
    assert dict(record.data) == {
        "id": "task.example",
        "type": "task",
        "summary": "Example task",
        "status": "active",
    }


def test_load_records_uses_supplied_manifest_derived_repo_root(fixture_project: Path) -> None:
    from asgs.records import load_records
    from asgs.schema.registry import load_registry

    state_root = _install_fixture_tree(fixture_project)

    result = load_records(
        state_root / "records",
        load_registry(load_project_context(fixture_project)),
        repo_records_root=".custom-state/records",
    )

    assert result.by_id["task.example"].repo_path == ".custom-state/records/tasks/task.example.yaml"


@pytest.mark.parametrize(
    "repo_records_root",
    ["state:portable", "CON/records", "state\\records"],
)
def test_load_records_rejects_nonportable_or_non_normalized_repo_root(
    fixture_project: Path, repo_records_root: str
) -> None:
    from asgs.records import load_records
    from asgs.schema.models import Registry

    records_dir = fixture_project / "records"
    records_dir.mkdir()

    with pytest.raises(AsgsError) as caught:
        load_records(records_dir, Registry({}, {}, {}), repo_records_root=repo_records_root)

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {"record": repo_records_root}


@pytest.mark.parametrize(
    "metadata",
    [
        "not-a-mapping",
        {"revision": 1},
        {"revision": 0, "last_transaction": "mcp-" + "a" * 64},
        {"revision": True, "last_transaction": "mcp-" + "a" * 64},
        {"revision": 1, "last_transaction": "txn.test.0001"},
        {"revision": 1, "last_transaction": "mcp-" + "a" * 64, "extra": "nope"},
    ],
)
def test_load_records_normalizes_invalid_system_metadata(
    fixture_project: Path, metadata: object
) -> None:
    from asgs.records import load_records
    from asgs.schema.registry import load_registry

    state_root = _install_fixture_tree(fixture_project)
    record_path = state_root / "records" / "tasks" / "task.example.yaml"
    document = yaml.safe_load(record_path.read_text(encoding="utf-8"))
    document["_meta"] = metadata
    record_path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")

    with pytest.raises(AsgsError) as caught:
        load_records(state_root / "records", load_registry(load_project_context(fixture_project)))

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {"record": ".agent-state/records/tasks/task.example.yaml"}


def test_loaded_system_metadata_remains_valid_after_loader_freezes_it(
    fixture_project: Path,
) -> None:
    from asgs.records import effective_revision, load_records
    from asgs.records.canonical import canonical_record_bytes
    from asgs.schema.registry import load_registry

    transaction_id = "mcp-" + "a" * 64
    state_root = _install_fixture_tree(fixture_project)
    record_path = state_root / "records" / "tasks" / "task.example.yaml"
    document = yaml.safe_load(record_path.read_text(encoding="utf-8"))
    document["_meta"] = {"revision": 7, "last_transaction": transaction_id}
    record_path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    registry = load_registry(load_project_context(fixture_project))

    record = load_records(state_root / "records", registry).by_id["task.example"]

    assert isinstance(record.data["_meta"], MappingProxyType)
    assert effective_revision(record.data) == 7
    assert yaml.safe_load(
        canonical_record_bytes(record.type, record.data, registry).decode("utf-8")
    )["_meta"] == {
        "revision": 7,
        "last_transaction": transaction_id,
    }


def test_v1_loader_accepts_legacy_metadata_but_rejects_handwritten_strict_metadata(
    fixture_project: Path,
) -> None:
    strict = {
        "id": "task.example",
        "type": "task",
        "summary": "Example",
        "status": "active",
        "_meta": {
            "revision": 1,
            "last_transaction": "mcp-" + "a" * 64,
            "schema_version": "asgs-record/task/v1",
        },
    }

    with pytest.raises(AsgsError) as caught:
        _load_with_fixture_card(
            fixture_project, yaml.safe_dump(strict, sort_keys=False).encode("utf-8")
        )

    assert caught.value.code is ErrorCode.SCHEMA_VERSION_MISMATCH
    assert caught.value.details == {"record": ".agent-state/records/tasks/task.example.yaml"}


def test_v2_loader_accepts_current_strict_schema() -> None:
    record = _load_v2(
        {
            "id": "demo.one",
            "type": "demo",
            "new_required": "new",
            "second_required": "second",
            "_meta": _meta(),
        }
    )

    assert record.record_id == "demo.one"
    assert record.data["new_required"] == "new"


@pytest.mark.parametrize("with_metadata", [False, True], ids=["unversioned", "two_key"])
def test_v2_loader_uses_legacy_profile_instead_of_current_shape(
    with_metadata: bool,
) -> None:
    document: dict[str, object] = {
        "id": "legacy#historical",
        "type": "demo",
        "old_field": "still stored",
    }
    if with_metadata:
        document["_meta"] = {
            "revision": 1,
            "last_transaction": "mcp-" + "b" * 64,
        }

    record = _load_v2(document)

    assert record.data["old_field"] == "still stored"
    assert "new_required" not in record.data


def test_v2_loader_rejects_legacy_shape_when_profile_is_not_declared() -> None:
    with pytest.raises(AsgsError) as caught:
        _load_v2(
            {"id": "demo.one", "type": "demo", "old_field": "old"},
            allow_legacy=False,
        )

    assert caught.value.code is ErrorCode.SCHEMA_VERSION_MISMATCH
    assert caught.value.details == {"record": ".agent-state/records/demos/demo.one.yaml"}


def test_v2_loader_accepts_incomplete_only_for_the_exact_missing_required_set() -> None:
    document = {
        "id": "demo.one",
        "type": "demo",
        "current_optional": "present and validated",
        "_meta": {
            **_meta(schema="asgs-record/demo/legacy-incomplete/v0"),
            "migration_state": "legacy_incomplete",
            "missing_fields": ["new_required", "second_required"],
            "migration_notes": ["waiting for migration"],
        },
    }

    record = _load_v2(document)

    assert record.data["current_optional"] == "present and validated"


@pytest.mark.parametrize(
    "document",
    [
        {
            "id": "demo.one",
            "type": "demo",
            "_meta": {
                **_meta(schema="asgs-record/demo/legacy-incomplete/v0"),
                "migration_state": "legacy_incomplete",
                "missing_fields": ["new_required"],
                "migration_notes": [],
            },
        },
        {
            "id": "demo.one",
            "type": "demo",
            "current_optional": 7,
            "_meta": {
                **_meta(schema="asgs-record/demo/legacy-incomplete/v0"),
                "migration_state": "legacy_incomplete",
                "missing_fields": ["new_required", "second_required"],
                "migration_notes": [],
            },
        },
    ],
    ids=["missing_set_not_exact", "present_field_has_wrong_type"],
)
def test_v2_loader_rejects_invalid_incomplete_record_data(
    document: Mapping[str, object],
) -> None:
    with pytest.raises(AsgsError) as caught:
        _load_v2(document)

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {"record": ".agent-state/records/demos/demo.one.yaml"}


def test_loader_maps_schema_type_mismatch_separately_from_shape_errors() -> None:
    document = {
        "id": "demo.one",
        "type": "demo",
        "new_required": "new",
        "second_required": "second",
        "_meta": _meta(schema="asgs-record/other/v1"),
    }

    with pytest.raises(AsgsError) as caught:
        _load_v2(document)

    assert caught.value.code is ErrorCode.SCHEMA_VERSION_MISMATCH
    assert caught.value.details == {"record": ".agent-state/records/demos/demo.one.yaml"}


@pytest.mark.parametrize(
    "document",
    [
        {
            "id": "bad#strict",
            "type": "demo",
            "new_required": "new",
            "second_required": "second",
            "_meta": _meta(),
        },
        {
            "id": "bad#incomplete",
            "type": "demo",
            "_meta": {
                **_meta(schema="asgs-record/demo/legacy-incomplete/v0"),
                "migration_state": "legacy_incomplete",
                "missing_fields": ["new_required", "second_required"],
                "migration_notes": [],
            },
        },
    ],
    ids=["strict", "incomplete"],
)
def test_v2_loader_rejects_ambiguous_ids_for_versioned_records(
    document: Mapping[str, object],
) -> None:
    with pytest.raises(AsgsError) as caught:
        _load_v2(document)

    assert caught.value.code is ErrorCode.INVALID_RECORD


def test_v2_loader_rejects_computed_fields_on_disk() -> None:
    with pytest.raises(AsgsError) as caught:
        _load_v2(
            {
                "id": "demo.one",
                "type": "demo",
                "new_required": "new",
                "second_required": "second",
                "computed_display": "must be projected, never stored",
                "_meta": _meta(),
            }
        )

    assert caught.value.code is ErrorCode.INVALID_RECORD


def test_loaded_record_models_deep_freeze_caller_owned_data() -> None:
    from asgs.records import LoadedRecord, RecordSet

    nested: dict[str, object] = {"value": "before"}
    source: dict[str, object] = {"items": [nested]}
    record = LoadedRecord("task.example", "task", ".agent-state/records/task.yaml", source, b"x")
    records = RecordSet({"task.example": record})

    nested["value"] = "after"
    frozen_items = cast(tuple[object, ...], record.data["items"])
    frozen_item = cast(Mapping[str, object], frozen_items[0])

    assert frozen_item["value"] == "before"
    assert isinstance(record.data, MappingProxyType)
    assert isinstance(records.by_id, MappingProxyType)
    with pytest.raises(FrozenInstanceError):
        record.record_id = "changed"  # type: ignore[misc]


def test_load_records_sorts_paths_and_skips_every_archive_segment(fixture_project: Path) -> None:
    from asgs.records import load_records
    from asgs.schema.registry import load_registry

    state_root = _install_fixture_tree(fixture_project)
    _write_card(state_root / "records" / "z" / "task.z.yaml", "task.z")
    _write_card(state_root / "records" / "a" / "task.a.yaml", "task.a")
    archive = state_root / "records" / "nested" / "archive"
    archive.mkdir(parents=True)
    (archive / "ignored.yaml").write_text("not: [valid", encoding="utf-8")

    result = load_records(
        state_root / "records", load_registry(load_project_context(fixture_project))
    )

    assert tuple(result.by_id) == ("task.a", "task.example", "task.z")


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"- not-a-mapping\n",
        b"\xff",
        b"id: [\n",
        b"id: task.example\nid: duplicate\ntype: task\nsummary: x\nstatus: active\n",
        b"1: value\nid: task.example\ntype: task\nsummary: x\nstatus: active\n",
        b"type: task\nsummary: x\nstatus: active\n",
        b"id: task.example\ntype: task\nsummary: x\nstatus: active\nextra: nope\n",
        b"id: task.example\ntype: unknown\nsummary: x\nstatus: active\n",
        b"id: true\ntype: task\nsummary: x\nstatus: active\n",
        b"id: task.example\ntype: true\nsummary: x\nstatus: active\n",
        b"id: task.example\ntype: task\nsummary: 1\nstatus: active\n",
        b"id: task.example\ntype: task\nsummary: x\nstatus: active\nderived_from: ''\n",
        b"id: task.example\ntype: task\nsummary: x\nstatus: active\nlinks: link.one\n",
        b"id: task.example\ntype: task\nsummary: x\nstatus: active\nlinks: ['']\n",
        (b"id: task.example\ntype: task\nsummary: x\nstatus: active\nlinks: &links\n  - *links\n"),
    ],
)
def test_load_records_normalizes_invalid_documents_with_relative_details(
    fixture_project: Path, content: bytes
) -> None:
    with pytest.raises(AsgsError) as caught:
        _load_with_fixture_card(fixture_project, content)

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert str(caught.value) == "Invalid ASGS record."
    assert caught.value.details == {"record": ".agent-state/records/tasks/task.example.yaml"}


def test_load_records_rejects_duplicate_ids_at_second_sorted_path(fixture_project: Path) -> None:
    from asgs.records import load_records
    from asgs.schema.registry import load_registry

    state_root = _install_fixture_tree(fixture_project)
    _write_card(state_root / "records" / "z" / "duplicate.yaml", "task.example")

    with pytest.raises(AsgsError) as caught:
        load_records(state_root / "records", load_registry(load_project_context(fixture_project)))

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {"record": ".agent-state/records/z/duplicate.yaml"}


def test_load_records_accepts_registered_json_annotations_and_freezes_them(
    fixture_project: Path,
) -> None:
    annotations = {
        "example.com": {
            "none": None,
            "enabled": True,
            "count": 2,
            "ratio": 1.5,
            "label": "stable",
            "items": ["one", 2, False],
        }
    }

    record = _load_with_annotations(fixture_project, annotations)

    frozen_annotations = cast(Mapping[str, object], record.data["annotations"])
    frozen_namespace = cast(Mapping[str, object], frozen_annotations["example.com"])
    assert isinstance(frozen_annotations, MappingProxyType)
    assert isinstance(frozen_namespace, MappingProxyType)
    assert frozen_namespace["items"] == ("one", 2, False)


@pytest.mark.parametrize(
    "annotations",
    [
        {"not_namespaced": True},
        {".leading": True},
        {"trailing.": True},
        {"double..dot": True},
        {1: True},
        {"example.com": {1: "non-string nested key"}},
        {"example.com": float("nan")},
        {"example.com": float("inf")},
        {"example.com": b"bytes"},
        {"example.com": date(2026, 7, 18)},
    ],
)
def test_load_records_rejects_non_namespaced_or_non_json_annotations(
    fixture_project: Path, annotations: object
) -> None:
    with pytest.raises(AsgsError) as caught:
        _load_with_annotations(fixture_project, annotations)

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {"record": ".agent-state/records/tasks/task.example.yaml"}


def test_load_records_rejects_annotations_deeper_than_four_containers(
    fixture_project: Path,
) -> None:
    too_deep = {"example.com": {"two": {"three": {"four": {"five": True}}}}}

    with pytest.raises(AsgsError) as caught:
        _load_with_annotations(fixture_project, too_deep)

    assert caught.value.code is ErrorCode.INVALID_RECORD


def test_load_records_rejects_annotations_larger_than_sixteen_kibibytes(
    fixture_project: Path,
) -> None:
    with pytest.raises(AsgsError) as caught:
        _load_with_annotations(fixture_project, {"example.com": "x" * (16 * 1024)})

    assert caught.value.code is ErrorCode.INVALID_RECORD


def test_load_records_accepts_four_deep_annotations_at_exact_size_limit(
    fixture_project: Path,
) -> None:
    empty_boundary = {"example.com": {"two": {"three": {"value": ""}}}}
    empty_size = _json_size(empty_boundary)
    boundary = {"example.com": {"two": {"three": {"value": "x" * (16 * 1024 - empty_size)}}}}
    assert _json_size(boundary) == 16 * 1024

    record = _load_with_annotations(fixture_project, boundary)

    assert "annotations" in record.data


def test_load_records_rejects_cyclic_annotation_aliases(fixture_project: Path) -> None:
    cyclic: list[object] = []
    cyclic.append(cyclic)

    with pytest.raises(AsgsError) as caught:
        _load_with_annotations(fixture_project, {"example.com": cyclic})

    assert caught.value.code is ErrorCode.INVALID_RECORD


def test_annotations_are_not_allowed_without_a_record_type_declaration(
    fixture_project: Path,
) -> None:
    from asgs.records import load_records
    from asgs.schema.models import FieldSpec, RecordType, Registry

    records_dir = fixture_project / ".agent-state" / "records"
    record_path = records_dir / "task.yaml"
    record_path.parent.mkdir(parents=True)
    record_path.write_text(
        "id: task.one\ntype: task\nannotations:\n  example.com: true\n", encoding="utf-8"
    )
    registry = Registry(
        {},
        {
            "id": FieldSpec("id", "string", "string"),
            "type": FieldSpec("type", "string", "string"),
            "annotations": FieldSpec("annotations", "annotations", "annotations"),
        },
        {"task": RecordType("task", ("id", "type"), ())},
    )

    with pytest.raises(AsgsError) as caught:
        load_records(records_dir, registry)

    assert caught.value.code is ErrorCode.INVALID_RECORD


@pytest.mark.parametrize(
    ("kind", "value"),
    [("integer", 3), ("number", 2.5), ("boolean", True)],
)
def test_load_records_supports_strict_registered_scalar_kinds(
    fixture_project: Path, kind: str, value: object
) -> None:
    record = _load_custom_kind(fixture_project, kind, value)

    assert record.data["value"] == value


def test_load_records_rejects_bool_as_integer(fixture_project: Path) -> None:
    with pytest.raises(AsgsError) as caught:
        _load_custom_kind(fixture_project, "integer", True)

    assert caught.value.code is ErrorCode.INVALID_RECORD


def test_load_records_rejects_unimplemented_registry_kind(fixture_project: Path) -> None:
    with pytest.raises(AsgsError) as caught:
        _load_custom_kind(fixture_project, "opaque", "value")

    assert caught.value.code is ErrorCode.INVALID_RECORD


def test_load_records_does_not_change_bytes_mtime_or_git_state(fixture_project: Path) -> None:
    from asgs.records import load_records
    from asgs.schema.registry import load_registry

    state_root = _install_fixture_tree(fixture_project)
    _git(fixture_project, "add", ".")
    _git(fixture_project, "commit", "-m", "install records")
    records_dir = state_root / "records"
    paths = tuple(records_dir.rglob("*.yaml"))
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
    status_before = _git(fixture_project, "status", "--porcelain=v1")

    result = load_records(records_dir, load_registry(load_project_context(fixture_project)))

    after = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
    assert before == after
    assert status_before == ""
    assert _git(fixture_project, "status", "--porcelain=v1") == status_before
    assert result.by_id["task.example"].raw_bytes == before[paths[0]][0]


def test_load_records_maps_directory_enumeration_errors(
    fixture_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asgs.records import load_records
    from asgs.schema.models import Registry

    records_dir = fixture_project / ".agent-state" / "records"
    records_dir.mkdir(parents=True)

    def fail_rglob(self: Path, pattern: str) -> tuple[Path, ...]:
        if self == records_dir:
            raise OSError("unavailable")
        return ()

    monkeypatch.setattr(Path, "rglob", fail_rglob)

    with pytest.raises(AsgsError) as caught:
        load_records(records_dir, Registry({}, {}, {}))

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {"record": ".agent-state/records"}


def test_load_records_maps_file_read_errors(
    fixture_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asgs.records import load_records
    from asgs.schema.registry import load_registry

    state_root = _install_fixture_tree(fixture_project)
    record_path = (state_root / "records" / "tasks" / "task.example.yaml").resolve()
    original_read_bytes = Path.read_bytes

    def fail_read(self: Path) -> bytes:
        if self == record_path:
            raise OSError("unavailable")
        return original_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fail_read)

    with pytest.raises(AsgsError) as caught:
        load_records(state_root / "records", load_registry(load_project_context(fixture_project)))

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {"record": ".agent-state/records/tasks/task.example.yaml"}


def test_load_records_maps_resolver_errors(
    fixture_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asgs.records import load_records
    from asgs.schema.models import Registry

    records_dir = fixture_project / ".agent-state" / "records"
    records_dir.mkdir(parents=True)
    original_resolve = Path.resolve

    def fail_resolve(self: Path, strict: bool = False) -> Path:
        if self == records_dir:
            raise RuntimeError("resolver loop")
        return original_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fail_resolve)

    with pytest.raises(AsgsError) as caught:
        load_records(records_dir, Registry({}, {}, {}))

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {"record": ".agent-state/records"}


def test_load_records_rejects_real_symlink_escape(
    fixture_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asgs.records import load_records
    from asgs.schema.registry import load_registry

    state_root = _install_fixture_tree(fixture_project)
    outside_dir = fixture_project / "outside"
    outside = outside_dir / "escaped.yaml"
    _write_card(outside, "outside")
    link = state_root / "records" / "escape"
    try:
        link.symlink_to(outside_dir, target_is_directory=True)
    except OSError:
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/j", str(link), str(outside_dir)],
            check=True,
            capture_output=True,
        )
    escaped_card = link / "escaped.yaml"
    records_dir = state_root / "records"

    def enumerate_escape(self: Path, pattern: str) -> Iterator[Path]:
        assert self == records_dir
        assert pattern == "*.yaml"
        return iter((escaped_card,))

    monkeypatch.setattr(Path, "rglob", enumerate_escape)

    with pytest.raises(AsgsError) as caught:
        load_records(records_dir, load_registry(load_project_context(fixture_project)))

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {"record": ".agent-state/records/escape/escaped.yaml"}
