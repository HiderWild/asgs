"""Per-item legacy ``test_case`` preview and conversion contracts (Phase 3A Task 6)."""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path
import subprocess
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.application import AsgsApplication
from asgs.errors import AsgsError, ErrorCode
from asgs.migration.test_case_migration import (
    migrate_test_case,
    preview_test_case_migration,
)
from asgs.project import load_project_context
from asgs.records import parse_record_metadata
from asgs.workspaces import WorkspaceCatalog
from tests.conftest import create_git_project


def _git(root: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", *arguments],
        cwd=root,
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="strict",
        text=True,
    )


_TEST_CASE_LEGACY_FIELDS = [
    "id",
    "type",
    "summary",
    "status",
    "level",
    "module_id",
    "inputs",
    "expected_outputs",
    "required_properties",
    "failure_conditions",
]
# ``level``, ``inputs``, ``expected_outputs``, and ``module_id`` stay optional
# in the legacy read shape so level-less / inputs-less / output-less / module-
# less v1 records can still load and be previewed as ambiguous or unmappable.
_LEGACY_SHAPE_REQUIRED = [
    "id",
    "type",
    "summary",
    "status",
    "required_properties",
    "failure_conditions",
]


def _install_merged_registry(root: Path) -> None:
    """Install a core registry that also declares the legacy lowercase test_case."""
    package = files("asgs.templates.core_registry")
    registry_root = root / ".agent-state" / "registry"
    registry_root.mkdir(parents=True)
    (registry_root / "field-types.yaml").write_bytes(
        package.joinpath("field-types.yaml").read_bytes()
    )
    fields_document = yaml.safe_load(package.joinpath("fields.yaml").read_bytes())
    record_types = fields_document["record_types"]
    for type_name in (
        "Plan",
        "PlanStage",
        "Task",
        "Requirement",
        "ModuleTestCase",
        "UserJourneyTestCase",
    ):
        schema = record_types[type_name]["schema"]
        schema["transitional"] = f"asgs-record/{type_name}/legacy-incomplete/v0"
    fields = fields_document["fields"]
    fields["level"] = {"type": "text"}
    fields["required_properties"] = {"type": "text_list"}
    fields["failure_conditions"] = {"type": "text_list"}
    # The v1 registry permits empty inputs/outputs; the core schema does not
    # (nonempty_text_list), so the fixture must widen them for legacy records.
    fields["inputs"] = {"type": "text_list"}
    fields["expected_outputs"] = {"type": "text_list"}
    shape = {
        "required": _LEGACY_SHAPE_REQUIRED,
        "optional": ["level", "inputs", "expected_outputs", "module_id"],
    }
    unrelated_shape = {"required": ["id", "type", "summary", "status"], "optional": []}
    record_types.update(
        {
            "test_case": {
                "schema": {
                    "current": "asgs-record/test_case/v1",
                    "legacy_read": {
                        "legacy/unversioned": shape,
                        "asgs-record/legacy-registry/v0": shape,
                    },
                },
                "required": ["id", "type"],
                "optional": [],
            },
            "plan": {
                "schema": {
                    "current": "asgs-record/plan/v1",
                    "legacy_read": {
                        "legacy/unversioned": unrelated_shape,
                        "asgs-record/legacy-registry/v0": unrelated_shape,
                    },
                },
                "required": ["id", "type"],
                "optional": [],
            },
        }
    )
    (registry_root / "fields.yaml").write_bytes(
        yaml.safe_dump(fields_document, sort_keys=False).encode("utf-8")
    )


def _write_record(path: Path, document: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8", newline="")


def _legacy_test_case_record(
    test_case_id: str = "test_case.one", **overrides: object
) -> dict[str, object]:
    record: dict[str, object] = {
        "id": test_case_id,
        "type": "test_case",
        "summary": f"Verify {test_case_id}",
        "status": "active",
        "level": "module",
        "module_id": "module.one",
        "inputs": ["input.a"],
        "expected_outputs": ["output.a"],
        "required_properties": ["property.a"],
        "failure_conditions": ["condition.a"],
    }
    record.update(overrides)
    return record


def _legacy_test_case_project(tmp_path: Path) -> tuple[Path, Any, Any, Any]:
    root = create_git_project(
        tmp_path, "legacy-test-case-project", project_name="legacy-test-case-project"
    )
    _install_merged_registry(root)
    _write_record(
        root / ".agent-state" / "records" / "test_case" / "test_case.one.yaml",
        _legacy_test_case_record(),
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "install legacy test_case records")

    context = load_project_context(root)
    catalog = WorkspaceCatalog(tmp_path / "catalog" / "workspaces.yaml")
    workspace = catalog.attach(root)
    return root, context, catalog, workspace


def _records_snapshot(root: Path) -> bytes:
    """Hash every file below the record tree to prove preview/convert reads."""
    hashes: list[bytes] = []
    records_root = root / ".agent-state" / "records"
    for path in sorted(records_root.rglob("*.yaml")):
        hashes.append(path.relative_to(records_root).as_posix().encode("utf-8"))
        hashes.append(path.read_bytes())
    return b"".join(hashes)


def _migrate(
    context: Any,
    catalog: Any,
    workspace: Any,
    request_id: str,
    test_case_id: str = "test_case.one",
) -> Any:
    return migrate_test_case(
        context,
        catalog,
        workspace_id=workspace.workspace_id,
        request_id=request_id,
        test_case_id=test_case_id,
    )


# ---------------------------------------------------------------------------
# Preview (read-only per-item list)
# ---------------------------------------------------------------------------


def test_preview_projects_module_level_test_case_as_module_verdict(tmp_path: Path) -> None:
    root, context, catalog, _ = _legacy_test_case_project(tmp_path)

    result = preview_test_case_migration(context, catalog)

    assert result.all_convertible is True
    assert len(result.items) == 1
    item = result.items[0]
    assert item.legacy_id == "test_case.one"
    assert item.level == "module"
    assert item.verdict == "module"
    assert item.core_type == "ModuleTestCase"
    assert item.reason is None
    assert item.invalid_fields == ()
    assert item.projected_fields == {
        "id": "test_case.one",
        "type": "ModuleTestCase",
        "summary": "Verify test_case.one",
        "purpose": "Verify test_case.one",
        "definition_status": "active",
        "verifies_criterion_ids": [],
        "required_platforms": [],
        "target_module_id": "module.one",
        "inputs": ["input.a"],
        "expected_outputs": ["output.a"],
        "assertions": ["property.a"],
    }


def test_preview_maps_product_and_user_journey_levels_to_journey(tmp_path: Path) -> None:
    root, context, catalog, _ = _legacy_test_case_project(tmp_path)
    _write_record(
        root / ".agent-state" / "records" / "test_case" / "test_case.two.yaml",
        _legacy_test_case_record(
            "test_case.two",
            level="product",
            module_id="module.two",
            inputs=["screen.home"],
            expected_outputs=["order confirmed", "email sent"],
        ),
    )
    _write_record(
        root / ".agent-state" / "records" / "test_case" / "test_case.three.yaml",
        {
            key: value
            for key, value in _legacy_test_case_record("test_case.three").items()
            if key != "inputs"
        }
        | {"level": "user_journey"},
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "add journey level test cases")

    result = preview_test_case_migration(context, catalog)

    assert result.all_convertible is True
    assert tuple(item.legacy_id for item in result.items) == (
        "test_case.one",
        "test_case.three",
        "test_case.two",
    )
    for item in result.items[1:]:
        assert item.verdict == "journey"
        assert item.core_type == "UserJourneyTestCase"
        assert item.reason is None
        assert item.invalid_fields == ()
    journey = result.items[2]
    assert journey.projected_fields is not None
    assert journey.projected_fields["actor"] == "user"
    assert journey.projected_fields["starting_state"] == "screen.home"
    assert journey.projected_fields["steps"] == [
        {
            "step_id": "step-1",
            "action": "verify_expected_output",
            "execution_method": "manual",
            "required_evidence_kinds": ["backend_effect"],
            "expected_backend_effect": "order confirmed",
        },
        {
            "step_id": "step-2",
            "action": "verify_expected_output",
            "execution_method": "manual",
            "required_evidence_kinds": ["backend_effect"],
            "expected_backend_effect": "email sent",
        },
    ]
    assert "cleanup" not in journey.projected_fields
    assert journey.projected_fields["definition_status"] == "active"
    # The level-less record still converts: starting_state falls back to "".
    assert result.items[1].projected_fields is not None
    assert result.items[1].projected_fields["starting_state"] == ""


def test_preview_marks_missing_or_unknown_level_ambiguous(tmp_path: Path) -> None:
    root, context, catalog, _ = _legacy_test_case_project(tmp_path)
    _write_record(
        root / ".agent-state" / "records" / "test_case" / "test_case.unknown.yaml",
        _legacy_test_case_record("test_case.unknown", level="integration"),
    )
    _write_record(
        root / ".agent-state" / "records" / "test_case" / "test_case.nolevel.yaml",
        {
            key: value
            for key, value in _legacy_test_case_record("test_case.nolevel").items()
            if key != "level"
        },
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "add ambiguous test cases")

    result = preview_test_case_migration(context, catalog)

    assert result.all_convertible is False
    by_id = {item.legacy_id: item for item in result.items}
    assert by_id["test_case.unknown"].verdict == "ambiguous"
    assert by_id["test_case.unknown"].core_type is None
    assert by_id["test_case.unknown"].projected_fields is None
    assert by_id["test_case.unknown"].reason == "level_unknown"
    assert by_id["test_case.nolevel"].verdict == "ambiguous"
    assert by_id["test_case.nolevel"].level is None
    assert by_id["test_case.nolevel"].reason == "level_missing"


def test_preview_marks_unmappable_status_and_fields_invalid(tmp_path: Path) -> None:
    root, context, catalog, _ = _legacy_test_case_project(tmp_path)
    _write_record(
        root / ".agent-state" / "records" / "test_case" / "test_case.status.yaml",
        _legacy_test_case_record("test_case.status", status="planned"),
    )
    _write_record(
        root / ".agent-state" / "records" / "test_case" / "test_case.props.yaml",
        _legacy_test_case_record("test_case.props", required_properties=[]),
    )
    _write_record(
        root / ".agent-state" / "records" / "test_case" / "test_case.nosteps.yaml",
        _legacy_test_case_record("test_case.nosteps", level="product", expected_outputs=[]),
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "add unmappable test cases")

    result = preview_test_case_migration(context, catalog)

    assert result.all_convertible is False
    by_id = {item.legacy_id: item for item in result.items}
    status = by_id["test_case.status"]
    assert status.verdict == "module"
    assert status.reason == "unmappable_fields"
    assert status.invalid_fields == ("status",)
    assert status.projected_fields is None
    assert by_id["test_case.props"].invalid_fields == ("required_properties",)
    assert by_id["test_case.nosteps"].verdict == "journey"
    assert by_id["test_case.nosteps"].invalid_fields == ("expected_outputs",)


def test_preview_is_strictly_read_only(tmp_path: Path) -> None:
    root, context, catalog, _ = _legacy_test_case_project(tmp_path)
    _write_record(
        root / ".agent-state" / "records" / "test_case" / "test_case.two.yaml",
        _legacy_test_case_record("test_case.two", level="product"),
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "add second test case")
    before = _records_snapshot(root)

    preview_test_case_migration(context, catalog)

    assert _records_snapshot(root) == before


# ---------------------------------------------------------------------------
# Convert (single-item closed bundle)
# ---------------------------------------------------------------------------


def test_migrate_module_level_test_case_atomically(tmp_path: Path) -> None:
    root, context, catalog, workspace = _legacy_test_case_project(tmp_path)

    result = _migrate(context, catalog, workspace, "migrate-test-case")

    assert result.idempotent is False
    assert result.test_case_id == "test_case.one"
    assert result.core_type == "ModuleTestCase"
    assert result.repo_path.endswith("records/module_test_cases/test_case.one.yaml")
    assert tuple(change.operation for change in result.changes) == ("delete", "create")
    assert tuple(change.record_id for change in result.changes) == (
        "test_case.one",
        "test_case.one",
    )
    assert tuple(change.record_type for change in result.changes) == (
        "test_case",
        "ModuleTestCase",
    )

    opened = AsgsApplication.open(root)
    migrated = opened.records.by_id["test_case.one"]
    assert migrated.type == "ModuleTestCase"
    assert migrated.repo_path.endswith("records/module_test_cases/test_case.one.yaml")
    assert migrated.data["id"] == "test_case.one"
    assert migrated.data["purpose"] == "Verify test_case.one"
    assert migrated.data["definition_status"] == "active"
    assert migrated.data["target_module_id"] == "module.one"
    assert migrated.data["assertions"] == ("property.a",)
    meta = parse_record_metadata(migrated.data).meta
    assert meta is not None
    # The core schema requires non-empty setup/fixtures/cleanup, which the v1
    # record cannot supply, so every converted test case is legacy_incomplete.
    assert meta.migration_state == "legacy_incomplete"
    assert meta.schema_version == "asgs-record/ModuleTestCase/legacy-incomplete/v0"
    assert meta.missing_fields == (
        "cleanup",
        "fixtures",
        "required_evidence_kinds",
        "setup",
    )
    # The legacy lowercase file is gone.
    assert not (root / ".agent-state" / "records" / "test_case" / "test_case.one.yaml").exists()


def test_migrate_journey_level_test_case_creates_user_journey_test_case(
    tmp_path: Path,
) -> None:
    root, context, catalog, workspace = _legacy_test_case_project(tmp_path)
    _write_record(
        root / ".agent-state" / "records" / "test_case" / "test_case.journey.yaml",
        _legacy_test_case_record(
            "test_case.journey",
            level="product",
            module_id="module.journey",
            inputs=["screen.home"],
            expected_outputs=["order confirmed"],
        ),
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "add journey test case")

    result = _migrate(context, catalog, workspace, "migrate-journey", "test_case.journey")

    assert result.core_type == "UserJourneyTestCase"
    assert result.repo_path.endswith("records/user_journey_test_cases/test_case.journey.yaml")
    opened = AsgsApplication.open(root)
    migrated = opened.records.by_id["test_case.journey"]
    assert migrated.type == "UserJourneyTestCase"
    assert migrated.data["actor"] == "user"
    assert migrated.data["starting_state"] == "screen.home"
    assert migrated.data["steps"] == (
        {
            "step_id": "step-1",
            "action": "verify_expected_output",
            "execution_method": "manual",
            "required_evidence_kinds": ("backend_effect",),
            "expected_backend_effect": "order confirmed",
        },
    )
    meta = parse_record_metadata(migrated.data).meta
    assert meta is not None
    assert meta.migration_state == "legacy_incomplete"
    assert meta.missing_fields == ("cleanup", "required_evidence_kinds")
    # The legacy lowercase file is gone.
    assert not (root / ".agent-state" / "records" / "test_case" / "test_case.journey.yaml").exists()


def test_migrate_missing_legacy_fields_marks_legacy_incomplete(tmp_path: Path) -> None:
    root, context, catalog, workspace = _legacy_test_case_project(tmp_path)
    _write_record(
        root / ".agent-state" / "records" / "test_case" / "test_case.incomplete.yaml",
        {
            key: value
            for key, value in _legacy_test_case_record("test_case.incomplete").items()
            if key not in ("inputs", "module_id")
        },
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "add incomplete test case")

    result = _migrate(context, catalog, workspace, "migrate-incomplete", "test_case.incomplete")

    assert result.core_type == "ModuleTestCase"
    opened = AsgsApplication.open(root)
    migrated = opened.records.by_id["test_case.incomplete"]
    assert migrated.type == "ModuleTestCase"
    assert "inputs" not in migrated.data
    assert "target_module_id" not in migrated.data
    meta = parse_record_metadata(migrated.data).meta
    assert meta is not None
    assert meta.migration_state == "legacy_incomplete"
    assert meta.schema_version == "asgs-record/ModuleTestCase/legacy-incomplete/v0"
    assert meta.missing_fields == (
        "cleanup",
        "fixtures",
        "inputs",
        "required_evidence_kinds",
        "setup",
        "target_module_id",
    )


def test_migrate_same_request_id_replays_idempotently(tmp_path: Path) -> None:
    root, context, catalog, workspace = _legacy_test_case_project(tmp_path)

    first = _migrate(context, catalog, workspace, "migrate-test-case")
    second = _migrate(context, catalog, workspace, "migrate-test-case")

    assert first.idempotent is False
    assert second.idempotent is True
    assert second.transaction_id == first.transaction_id
    assert second.transaction_hash == first.transaction_hash
    assert second.core_type == first.core_type
    assert second.repo_path == first.repo_path
    assert tuple(change.record_id for change in second.changes) == tuple(
        change.record_id for change in first.changes
    )
    opened = AsgsApplication.open(root)
    assert opened.records.by_id["test_case.one"].data["_meta"]["revision"] == 1


def test_migrate_unknown_test_case_id_is_a_stable_error(tmp_path: Path) -> None:
    root, context, catalog, workspace = _legacy_test_case_project(tmp_path)

    with pytest.raises(AsgsError) as missing:
        _migrate(context, catalog, workspace, "migrate-missing", "test_case.missing")
    assert missing.value.code is ErrorCode.RECORD_NOT_FOUND


def test_migrate_an_already_migrated_test_case_is_rejected(tmp_path: Path) -> None:
    root, context, catalog, workspace = _legacy_test_case_project(tmp_path)
    _migrate(context, catalog, workspace, "migrate-test-case")

    with pytest.raises(AsgsError) as repeated:
        _migrate(context, catalog, workspace, "migrate-again")
    assert repeated.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert repeated.value.details["reason"] == "already_migrated"


def test_migrate_a_non_test_case_record_is_rejected(tmp_path: Path) -> None:
    root, context, catalog, workspace = _legacy_test_case_project(tmp_path)
    _write_record(
        root / ".agent-state" / "records" / "plan" / "plan.one.yaml",
        {
            "id": "plan.one",
            "type": "plan",
            "summary": "A plan",
            "status": "planned",
        },
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "add unrelated plan record")

    with pytest.raises(AsgsError) as wrong_type:
        _migrate(context, catalog, workspace, "migrate-plan", "plan.one")
    assert wrong_type.value.code is ErrorCode.INVALID_RECORD
    assert wrong_type.value.details["type"] == "plan"


def test_migrate_ambiguous_level_is_rejected_without_writing(tmp_path: Path) -> None:
    root, context, catalog, workspace = _legacy_test_case_project(tmp_path)
    _write_record(
        root / ".agent-state" / "records" / "test_case" / "test_case.unknown.yaml",
        _legacy_test_case_record("test_case.unknown", level="integration"),
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "add ambiguous test case")
    before = _records_snapshot(root)

    with pytest.raises(AsgsError) as ambiguous:
        _migrate(context, catalog, workspace, "migrate-ambiguous", "test_case.unknown")
    assert ambiguous.value.code is ErrorCode.INVALID_RECORD
    assert ambiguous.value.details["reason"] == "level_unknown"
    # The record tree is untouched (only the shared write-lock directory is
    # created by the transaction layer, as with every locked write attempt).
    assert _records_snapshot(root) == before


def test_migrate_unmappable_status_is_rejected_without_writing(tmp_path: Path) -> None:
    root, context, catalog, workspace = _legacy_test_case_project(tmp_path)
    _write_record(
        root / ".agent-state" / "records" / "test_case" / "test_case.status.yaml",
        _legacy_test_case_record("test_case.status", status="planned"),
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "add unmappable test case")
    before = _records_snapshot(root)

    with pytest.raises(AsgsError) as unmappable:
        _migrate(context, catalog, workspace, "migrate-status", "test_case.status")
    assert unmappable.value.code is ErrorCode.INVALID_RECORD
    assert unmappable.value.details["reason"] == "unmappable_fields"
    assert tuple(unmappable.value.details["invalid_fields"]) == ("status",)
    assert _records_snapshot(root) == before
