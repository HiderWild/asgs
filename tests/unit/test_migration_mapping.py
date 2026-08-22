"""Legacy lowercase type -> core type mapping and data projection."""

from importlib.resources import files

from asgs.migration.mapping import (
    DEFERRED_LEGACY_TYPES,
    LEGACY_FAMILIES,
    LEGACY_TO_CORE,
    canonical_migration_path,
    core_type_for_legacy,
    is_migratable_legacy_type,
    legacy_family_core_types,
    project_legacy_record_to_core,
)
from asgs.records.loader import LoadedRecord
from asgs.records.meta import migration_missing_fields
from asgs.schema.registry import load_registry_bytes


def _core_registry():  # type: ignore[no-untyped-def]
    package = files("asgs.templates.core_registry")
    return load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )


def _legacy(record_id: str, type_name: str, data: dict[str, object]) -> LoadedRecord:
    return LoadedRecord(
        record_id,
        type_name,
        f".agent-state/records/{type_name}/{record_id}.yaml",
        data,
        f"id: {record_id}\ntype: {type_name}\n".encode("utf-8"),
    )


def test_migratable_lowercase_types_map_to_core_types() -> None:
    assert LEGACY_TO_CORE == {
        "plan": "Plan",
        "planstage": "PlanStage",
        "task": "Task",
    }
    assert core_type_for_legacy("plan") == "Plan"
    assert core_type_for_legacy("planstage") == "PlanStage"
    assert core_type_for_legacy("task") == "Task"
    assert is_migratable_legacy_type("plan")
    assert is_migratable_legacy_type("planstage")
    assert is_migratable_legacy_type("task")


def test_canonical_migration_paths_follow_the_core_directory_table() -> None:
    assert (
        canonical_migration_path(".agent-state", "Plan", "plan.one", {"summary": "s"})
        == ".agent-state/records/plans/plan.one.yaml"
    )
    assert (
        canonical_migration_path(".agent-state", "PlanStage", "stage.one", {"plan_id": "plan.one"})
        == ".agent-state/records/plan_stages/plan--plan.one/stage.one.yaml"
    )
    assert (
        canonical_migration_path(".agent-state", "Task", "task.one", {"stage_id": "stage.one"})
        == ".agent-state/records/tasks/task.one.yaml"
    )


def test_planstage_parent_directory_is_computed_from_plan_id() -> None:
    assert canonical_migration_path(
        ".agent-state", "PlanStage", "stage.two", {"plan_id": "plan.two"}
    ).startswith(".agent-state/records/plan_stages/plan--plan.two/")
    assert (
        canonical_migration_path(".agent-state", "PlanStage", "stage.two", {"plan_id": "plan.two"})
        == ".agent-state/records/plan_stages/plan--plan.two/stage.two.yaml"
    )


def test_unknown_and_deferred_lowercase_types_are_not_migratable() -> None:
    assert "todo" in DEFERRED_LEGACY_TYPES
    assert "test_case" not in DEFERRED_LEGACY_TYPES
    for type_name in ("todo", "test_case", "module", "business_flow", "widget"):
        assert core_type_for_legacy(type_name) is None
        assert not is_migratable_legacy_type(type_name)


def test_test_case_has_a_type_family_but_not_a_single_target() -> None:
    # The per-item test_case conversion fans one legacy record out onto one of
    # two core types; the generic per-plan migration path must never see it.
    assert LEGACY_FAMILIES["test_case"] == ("ModuleTestCase", "UserJourneyTestCase")
    assert legacy_family_core_types("test_case") == (
        "ModuleTestCase",
        "UserJourneyTestCase",
    )
    assert "test_case" not in LEGACY_TO_CORE
    assert core_type_for_legacy("test_case") is None
    assert not is_migratable_legacy_type("test_case")


def test_legacy_family_core_types_is_none_outside_family_types() -> None:
    for type_name in ("plan", "planstage", "task", "todo", "module", "widget"):
        assert legacy_family_core_types(type_name) is None


def test_projection_preserves_id_drops_unknown_and_renames_type() -> None:
    registry = _core_registry()
    legacy = _legacy(
        "plan.one",
        "plan",
        {
            "id": "plan.one",
            "type": "plan",
            "summary": "Implement rules",
            "status": "planned",
            "unknown_field": "x",
        },
    )

    core_type, core_data = project_legacy_record_to_core(legacy, registry)

    assert core_type == "Plan"
    assert core_data["id"] == "plan.one"
    assert core_data["type"] == "Plan"
    assert core_data["summary"] == "Implement rules"
    assert "status" not in core_data
    assert "unknown_field" not in core_data


def test_projection_keeps_plan_id_for_planstage() -> None:
    registry = _core_registry()
    legacy = _legacy(
        "stage.one",
        "planstage",
        {"id": "stage.one", "type": "planstage", "plan_id": "plan.one", "summary": "Stage"},
    )

    core_type, core_data = project_legacy_record_to_core(legacy, registry)

    assert core_type == "PlanStage"
    assert core_data["plan_id"] == "plan.one"
    assert core_data["id"] == "stage.one"


def test_complete_legacy_plan_projects_with_no_missing_fields() -> None:
    registry = _core_registry()
    legacy = _legacy(
        "plan.one",
        "plan",
        {
            "id": "plan.one",
            "type": "plan",
            "summary": "Implement rules",
            "description": "Build the rules.",
            "requirement_ids": [],
            "included_components": [],
            "included_paths": [],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": "planned",
        },
    )

    core_type, core_data = project_legacy_record_to_core(legacy, registry)
    missing = migration_missing_fields(core_data, registry.record_types[core_type], registry)

    assert missing == ()


def test_incomplete_legacy_plan_projects_with_missing_fields_annotated() -> None:
    registry = _core_registry()
    legacy = _legacy(
        "plan.one",
        "plan",
        {"id": "plan.one", "type": "plan", "summary": "Implement rules", "status": "planned"},
    )

    core_type, core_data = project_legacy_record_to_core(legacy, registry)
    missing = migration_missing_fields(core_data, registry.record_types[core_type], registry)

    assert missing == (
        "description",
        "excluded_behaviors",
        "excluded_components",
        "excluded_paths",
        "execution_status",
        "included_behaviors",
        "included_components",
        "included_paths",
        "requirement_ids",
    )
