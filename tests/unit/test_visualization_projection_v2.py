"""Pure committed-snapshot contracts for V2 visualization projections."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import subprocess
from uuid import UUID

import pytest

from asgs.application import AsgsApplication
from asgs.errors import AsgsError, ErrorCode
from asgs.local_store import LocalStore
from asgs.local_store.todo_deque import LocalTodo, TodoDeque
from asgs.project import ProjectManifest
from asgs.records import LoadedRecord, RecordSet
from asgs.schema.models import Registry
from asgs.visualization.git_snapshot import CommittedProjectSnapshot, CommittedSnapshotMeta
from asgs.visualization.projection_v2 import (
    project_overview,
    project_plans,
    project_structure,
    project_stream_item,
    project_tasks,
    project_test_cases,
    project_todos,
)

_PROJECT_ID = UUID("3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517")
_WORKSPACE_ID = UUID("550e8400-e29b-41d4-a716-446655440000")
_COMMIT_ID = "a" * 40


def _record(record_id: str, record_type: str, **fields: object) -> LoadedRecord:
    return LoadedRecord(
        record_id=record_id,
        type=record_type,
        repo_path=f".agent-state/records/{record_type}s/{record_id}.yaml",
        data={"id": record_id, "type": record_type, **fields},
        raw_bytes=b"",
    )


def _plan(record_id: str, status: object = "active", **fields: object) -> LoadedRecord:
    data: dict[str, object] = {"summary": "Plan summary", "status": status}
    data.update(fields)
    return _record(record_id, "plan", **data)


def _todo(
    record_id: str, status: object = "pending", priority: object = "medium", **fields: object
) -> LoadedRecord:
    data: dict[str, object] = {
        "summary": "Todo summary",
        "status": status,
        "priority": priority,
    }
    data.update(fields)
    return _record(record_id, "todo", **data)


def _task(record_id: str, status: object = "active", **fields: object) -> LoadedRecord:
    data: dict[str, object] = {
        "summary": "Task summary",
        "status": status,
        "derived_from": "plan.alpha",
        "module_id": "module.alpha",
    }
    data.update(fields)
    return _record(record_id, "task", **data)


def _module(
    record_id: str,
    *,
    name: object = "Module",
    parent_module_id: object = None,
    **fields: object,
) -> LoadedRecord:
    data: dict[str, object] = {
        "name": name,
        "summary": "Module summary",
        "kind": "core",
        "status": "active",
        "parent_module_id": parent_module_id,
        "inputs": ["input"],
        "outputs": ["output"],
    }
    data.update(fields)
    return _record(record_id, "module", **data)


def _flow(
    record_id: str,
    *,
    source_module: object = "module.alpha",
    target_module: object = "module.beta",
    **fields: object,
) -> LoadedRecord:
    data: dict[str, object] = {
        "name": "Flow",
        "source_module": source_module,
        "target_module": target_module,
        "data": "payload",
        "status": "active",
    }
    data.update(fields)
    return _record(record_id, "business_flow", **data)


def _test_case(record_id: str, status: object = "active", **fields: object) -> LoadedRecord:
    data: dict[str, object] = {
        "summary": "Test case summary",
        "status": status,
        "level": "module",
        "module_id": "module.alpha",
        "inputs": ["input"],
        "expected_outputs": ["output"],
        "required_properties": ["property"],
        "failure_conditions": ["failure"],
    }
    data.update(fields)
    return _record(record_id, "test_case", **data)


def _requirement(record_id: str, **fields: object) -> LoadedRecord:
    data: dict[str, object] = {
        "summary": "Requirement summary",
        "description": "Requirement description",
        "request_type": "bug_fix",
        "request_details": {
            "request_type": "bug_fix",
            "reproduction_steps": ["reproduce the leak"],
            "actual_result": "the boundary leaks",
            "expected_result": "the boundary holds",
            "affected_environments": ["linux"],
        },
        "user_stories": [
            {
                "story_id": "story.one",
                "actor": "maintainer",
                "situation": "the boundary leaks",
                "action": "reproduces the leak",
                "expected_result": "the leak is fixed",
            }
        ],
        "acceptance_criteria": [
            {
                "criterion_id": "criterion.one",
                "description": "the boundary holds",
                "verification_method": "module_test",
                "required_evidence_kinds": ["assertion_report"],
            }
        ],
        "must_not_happen": [],
        "must_not_change": [],
        "lifecycle_status": "active",
    }
    data.update(fields)
    return _record(record_id, "Requirement", **data)


def _core_plan(
    record_id: str, execution_status: object = "active", **fields: object
) -> LoadedRecord:
    data: dict[str, object] = {
        "summary": "Core plan summary",
        "description": "Core plan description",
        "requirement_ids": ["requirement.alpha"],
        "execution_status": execution_status,
    }
    data.update(fields)
    return _record(record_id, "Plan", **data)


def _core_stage(
    record_id: str,
    plan_id: str,
    ordinal: int = 1,
    status: object = "active",
    depends_on_stage_ids: object = (),
    **fields: object,
) -> LoadedRecord:
    data: dict[str, object] = {
        "plan_id": plan_id,
        "ordinal": ordinal,
        "summary": "Stage summary",
        "description": "Stage description",
        "status": status,
        "depends_on_stage_ids": depends_on_stage_ids,
        "entry_conditions": [],
        "expected_results": [],
        "completion_conditions": [],
    }
    data.update(fields)
    return _record(record_id, "PlanStage", **data)


def _core_task(
    record_id: str,
    stage_id: str,
    status: object = "active",
    **fields: object,
) -> LoadedRecord:
    data: dict[str, object] = {
        "stage_id": stage_id,
        "summary": "Core task summary",
        "description": "Core task description",
        "status": status,
        "completion_requirement": "satisfied",
        "planned_changes": [],
        "completion_conditions": [],
    }
    data.update(fields)
    return _record(record_id, "Task", **data)


def _core_test_case(record_id: str, record_type: str, **fields: object) -> LoadedRecord:
    data: dict[str, object] = {
        "summary": "Core test case summary",
        "purpose": "Core test case purpose",
        "definition_status": "active",
    }
    data.update(fields)
    return _record(record_id, record_type, **data)


def _snapshot(records: tuple[LoadedRecord, ...] = ()) -> CommittedProjectSnapshot:
    return CommittedProjectSnapshot(
        meta=CommittedSnapshotMeta(
            asgs_version="0.2.0",
            project_id=_PROJECT_ID,
            workspace_id=_WORKSPACE_ID,
            commit_id=_COMMIT_ID,
            commit_short_id=_COMMIT_ID[:12],
            commit_subject="Committed fixture",
            branch="main",
        ),
        project_name="Committed fixture",
        manifest=ProjectManifest(
            schema="asgs-project/v1",
            project_id=_PROJECT_ID,
            project_name="Committed fixture",
            state_root=".agent-state",
            engine_version="0.2.0",
            registry_revision=1,
        ),
        registry=Registry({}, {}, {}),
        records=RecordSet({record.record_id: record for record in records}),
    )


def _assert_invalid_record(snapshot: CommittedProjectSnapshot, repo_path: str) -> None:
    with pytest.raises(AsgsError) as raised:
        project_overview(snapshot)

    assert raised.value.code is ErrorCode.INVALID_RECORD
    assert raised.value.details == {"record": repo_path}


def test_dedicated_resources_return_all_statuses_and_sort_by_id() -> None:
    snapshot = _snapshot(
        (
            _plan("plan.z", "paused"),
            _plan("plan.a", "active"),
            _plan("plan.d", "draft"),
            _plan("plan.c", "completed"),
            _plan("plan.b", "cancelled"),
            _todo("todo.z", "done"),
            _todo("todo.a", "cancelled"),
            _todo("todo.b", "blocked"),
            _todo("todo.c", "pending"),
            _todo("todo.d", "active"),
            _todo("todo.e", "in_progress"),
            _task("task.z", "skipped"),
            _task("task.a", "completed"),
            _task("task.b", "planned"),
            _task("task.c", "active"),
            _task("task.d", "in_progress"),
            _task("task.e", "blocked"),
            _task("task.f", "cancelled"),
            _test_case("test.z", "deprecated"),
            _test_case("test.a", "active"),
            _test_case("test.b", "draft"),
        )
    )

    assert [item.id for item in project_plans(snapshot).plans] == [
        "plan.a",
        "plan.b",
        "plan.c",
        "plan.d",
        "plan.z",
    ]
    assert {item.status for item in project_plans(snapshot).plans} == {
        "active",
        "cancelled",
        "completed",
        "draft",
        "paused",
    }
    assert [item.id for item in project_todos(snapshot).todos] == [
        "todo.a",
        "todo.b",
        "todo.c",
        "todo.d",
        "todo.e",
        "todo.z",
    ]
    assert {item.status for item in project_todos(snapshot).todos} == {
        "active",
        "blocked",
        "cancelled",
        "done",
        "in_progress",
        "pending",
    }
    assert [item.id for item in project_tasks(snapshot).tasks] == [
        "task.a",
        "task.b",
        "task.c",
        "task.d",
        "task.e",
        "task.f",
        "task.z",
    ]
    assert {item.status for item in project_tasks(snapshot).tasks} == {
        "active",
        "blocked",
        "cancelled",
        "completed",
        "in_progress",
        "planned",
        "skipped",
    }
    assert [item.id for item in project_test_cases(snapshot).test_cases] == [
        "test.a",
        "test.b",
        "test.z",
    ]


def test_task_and_business_flow_aliases_are_mapped_to_public_dto_fields() -> None:
    snapshot = _snapshot(
        (
            _module("module.alpha"),
            _module("module.beta", name="Beta"),
            _task("task.alpha", derived_from="plan.source", module_id="module.beta"),
            _flow("flow.alpha", source_module="module.beta", target_module="module.alpha"),
        )
    )

    task = project_tasks(snapshot).tasks[0]
    flow = project_structure(snapshot).flows[0]

    assert task.plan_id == "plan.source"
    assert task.module_id == "module.beta"
    assert flow.source_module_id == "module.beta"
    assert flow.target_module_id == "module.alpha"


def test_overview_uses_fixed_counts_and_first_five_id_sorted_previews() -> None:
    snapshot = _snapshot(
        tuple(_plan(f"plan.{index}", "active") for index in range(6))
        + tuple(_todo(f"todo.{index}", "pending") for index in range(6))
        + tuple(_task(f"task.{index}", "blocked") for index in range(6))
        + (_todo("todo.done", "done"), _task("task.completed", "completed"))
        + (_module("module.alpha"), _module("module.beta", name="Beta"))
        + (_flow("flow.alpha"),)
        + (_test_case("test.active", "active"), _test_case("test.draft", "draft"))
    )

    overview = project_overview(snapshot)

    assert overview.meta.asgs_version == snapshot.meta.asgs_version
    assert overview.meta.commit_id == snapshot.meta.commit_id
    assert overview.summary.active_plan_count == 6
    # Legacy-window todo: committed v1 todo records stay read-compatible and
    # feed the overview until the local migration imports them.  The aggregated
    # work-item count is the six open TODO plus the six open (blocked) tasks.
    assert overview.summary.open_work_item_count == 12
    assert overview.summary.current_task_count == 6
    assert overview.summary.module_count == 2
    assert overview.summary.flow_count == 1
    assert overview.summary.active_test_case_count == 1
    assert overview.active_plans.total_count == 6
    assert [item.id for item in overview.active_plans.items] == [
        "plan.0",
        "plan.1",
        "plan.2",
        "plan.3",
        "plan.4",
    ]
    assert overview.open_todos.total_count == 6
    assert [item.id for item in overview.open_todos.items] == [
        "todo.0",
        "todo.1",
        "todo.2",
        "todo.3",
        "todo.4",
    ]
    assert overview.current_tasks.total_count == 6
    assert [item.id for item in overview.current_tasks.items] == [
        "task.0",
        "task.1",
        "task.2",
        "task.3",
        "task.4",
    ]


def test_project_structure_sorts_modules_and_flows_stably() -> None:
    snapshot = _snapshot(
        (
            _module("module.z", name="Alpha"),
            _module("module.a", name="Alpha"),
            _module("module.beta", name="Beta"),
            _flow("flow.z", source_module="module.z", target_module="module.a"),
            _flow("flow.a", source_module="module.a", target_module="module.beta"),
            _flow("flow.b", source_module="module.a", target_module="module.beta"),
        )
    )

    structure = project_structure(snapshot)

    assert [(item.name, item.id) for item in structure.modules] == [
        ("Alpha", "module.a"),
        ("Alpha", "module.z"),
        ("Beta", "module.beta"),
    ]
    assert [item.id for item in structure.flows] == ["flow.a", "flow.b", "flow.z"]


@pytest.mark.parametrize(
    "records",
    [
        (_module("module.child", parent_module_id="module.missing"),),
        (_module("module.self", parent_module_id="module.self"),),
        (
            _module("module.one", parent_module_id="module.two"),
            _module("module.two", parent_module_id="module.one"),
        ),
        (
            _module("module.one", parent_module_id="module.two"),
            _module("module.two", parent_module_id="module.three"),
            _module("module.three", parent_module_id="module.one"),
        ),
        (_module("module.alpha"), _flow("flow.bad", target_module="module.missing")),
        (_module("module.beta"), _flow("flow.bad", source_module="module.missing")),
    ],
)
def test_project_structure_rejects_invalid_graphs_atomically(
    records: tuple[LoadedRecord, ...],
) -> None:
    with pytest.raises(AsgsError) as raised:
        project_structure(_snapshot(records))

    assert raised.value.code is ErrorCode.INVALID_PROJECT_STRUCTURE


def test_project_structure_rejects_duplicate_module_ids_atomically() -> None:
    duplicate = _module("module.same")
    snapshot = replace(
        _snapshot(),
        records=RecordSet({"module.first": duplicate, "module.second": duplicate}),
    )

    with pytest.raises(AsgsError) as raised:
        project_structure(snapshot)

    assert raised.value.code is ErrorCode.INVALID_PROJECT_STRUCTURE


def test_test_case_projection_has_exact_public_fields() -> None:
    response = project_test_cases(_snapshot((_test_case("test.alpha"),)))

    assert set(response.test_cases[0].model_dump()) == {
        "id",
        "summary",
        "status",
        "level",
        "module_id",
        "inputs",
        "expected_outputs",
        "required_properties",
        "failure_conditions",
    }


@pytest.mark.parametrize(
    "record",
    [
        _plan("plan.bad", status="unknown"),
        _task("task.bad", status="unknown"),
        _module("module.bad", status="unknown"),
        _flow("flow.bad", status="unknown"),
        _test_case("test.bad-status", status="unknown"),
        _test_case("test.bad-level", level="integration"),
        _plan("plan.bad-summary", summary=None),
        _module("module.bad-inputs", inputs="input"),
    ],
)
def test_invalid_target_records_map_to_invalid_record_with_repo_path(record: LoadedRecord) -> None:
    _assert_invalid_record(_snapshot((record,)), record.repo_path)


@pytest.mark.parametrize(
    "requirement",
    [
        _requirement("requirement.bad-type", request_type="unknown"),
        _requirement(
            "requirement.bad-details",
            request_details={"request_type": "bug_fix", "actual_result": "partial"},
        ),
        _requirement(
            "requirement.bad-union",
            request_details={"request_type": "unknown", "actual_result": "partial"},
        ),
        _requirement("requirement.bad-stories", user_stories=[{"story_id": "story.one"}]),
        _requirement(
            "requirement.bad-criteria",
            acceptance_criteria=[{"criterion_id": "criterion.one", "description": ""}],
        ),
        _requirement("requirement.bad-rule", must_not_change=[{"rule_id": "rule.one"}]),
        _requirement("requirement.bad-must-not-happen", must_not_happen=[""]),
        _requirement("requirement.missing-summary", summary=None),
    ],
)
def test_invalid_requirement_records_map_to_invalid_record_with_repo_path(
    requirement: LoadedRecord,
) -> None:
    with pytest.raises(AsgsError) as raised:
        project_plans(_snapshot((requirement,)))

    assert raised.value.code is ErrorCode.INVALID_RECORD
    assert raised.value.details == {"record": requirement.repo_path}


def test_id_or_data_type_mismatch_maps_to_invalid_record_with_repo_path() -> None:
    mismatched_id = LoadedRecord(
        record_id="plan.actual",
        type="plan",
        repo_path=".agent-state/records/plans/plan.actual.yaml",
        data={"id": "plan.other", "type": "plan", "summary": "Plan", "status": "active"},
        raw_bytes=b"",
    )
    mismatched_type = LoadedRecord(
        record_id="plan.type",
        type="plan",
        repo_path=".agent-state/records/plans/plan.type.yaml",
        data={"id": "plan.type", "type": "todo", "summary": "Plan", "status": "active"},
        raw_bytes=b"",
    )

    _assert_invalid_record(_snapshot((mismatched_id,)), mismatched_id.repo_path)
    _assert_invalid_record(_snapshot((mismatched_type,)), mismatched_type.repo_path)


def test_missing_required_projection_field_maps_to_invalid_record_with_repo_path() -> None:
    missing_summary = LoadedRecord(
        record_id="plan.missing-summary",
        type="plan",
        repo_path=".agent-state/records/plans/plan.missing-summary.yaml",
        data={"id": "plan.missing-summary", "type": "plan", "status": "active"},
        raw_bytes=b"",
    )

    _assert_invalid_record(_snapshot((missing_summary,)), missing_summary.repo_path)


def test_any_target_record_failure_is_not_silently_skipped_by_dedicated_resources() -> None:
    bad_task = _task("task.bad", status="unknown")

    with pytest.raises(AsgsError) as raised:
        project_plans(_snapshot((_plan("plan.good"), bad_task)))

    assert raised.value.code is ErrorCode.INVALID_RECORD
    assert raised.value.details == {"record": bad_task.repo_path}


def test_retired_v1_todos_feed_the_legacy_overview_and_stream() -> None:
    snapshot = _snapshot(
        (
            _todo("todo.alpha", "active"),
            _todo("todo.beta", "done"),
            _plan("plan.alpha"),
            _task("task.alpha"),
        )
    )

    # The dedicated todos stream never carries v1 records (its done payload is
    # the read source), but the overview stream now includes them inside the
    # pre-import retirement window ...
    assert project_stream_item(_todo("todo.alpha"), "todos") is None
    assert project_stream_item(_todo("todo.alpha"), "overview") is not None
    overview = project_overview(snapshot)
    # The aggregate covers the open TODO plus the open (active) task.
    assert overview.summary.open_work_item_count == 2
    assert [item.id for item in overview.open_todos.items] == ["todo.alpha"]
    # ... while the dedicated todos resource keeps its pre-import retirement
    # window: without a local store (or with the migration flag clear) the v1
    # Git records remain read-compatible, and the files stay untouched.
    legacy = project_todos(snapshot)
    assert [item.id for item in legacy.todos] == ["todo.alpha", "todo.beta"]
    assert {item.status for item in legacy.todos} == {"active", "done"}


def test_project_overview_reads_the_local_deque_when_migration_flag_set(
    tmp_path: Path,
) -> None:
    store = LocalStore(tmp_path / ".agent-state")
    store.write_state_field("migration", {"todo_imported": True})
    deque = TodoDeque(store)
    deque.enqueue(
        LocalTodo(
            id="local.one",
            type="Todo",
            summary="Local open todo",
            status="pending",
            priority="high",
            module_id=None,
            order_index=0,
            created_at="2026-08-20T00:00:00+00:00",
            updated_at="2026-08-20T00:00:00+00:00",
        )
    )
    deque.enqueue(
        LocalTodo(
            id="local.two",
            type="Todo",
            summary="Local done todo",
            status="done",
            priority="low",
            module_id=None,
            order_index=1,
            created_at="2026-08-20T00:00:00+00:00",
            updated_at="2026-08-20T00:00:00+00:00",
        )
    )
    snapshot = _snapshot((_todo("todo.v1", "pending"), _todo("todo.v1-done", "done")))

    # In the deque window the local deque is the only todo read source: the
    # committed v1 records are read-only history and never reach the overview.
    overview = project_overview(snapshot, local_store=store)

    assert overview.summary.open_work_item_count == 1
    assert [item.id for item in overview.open_todos.items] == ["local.one"]


def test_overview_counts_core_types_from_the_same_snapshot() -> None:
    snapshot = _snapshot(
        (
            # A completed legacy plan stays read-compatible beside migrated core
            # records (the read-compat gate only prunes non-completed ones).
            _plan("plan.legacy", "completed"),
            _core_plan("plan.core.a", "active"),
            _core_plan("plan.core.b", "not_started"),
            _core_stage("stage.a", "plan.core.a", ordinal=1, status="active"),
            _core_stage("stage.b", "plan.core.a", ordinal=2, status="planned"),
            _core_task("task.core.1", "stage.a", "blocked"),
            _core_task("task.core.2", "stage.b", "completed"),
            _core_task("task.core.3", "stage.b", "retired"),
            _requirement("requirement.alpha"),
            _core_test_case("test.module.1", "ModuleTestCase"),
            _core_test_case("test.journey.1", "UserJourneyTestCase"),
        )
    )

    overview = project_overview(snapshot)

    # Core counts reflect the same committed snapshot beside the legacy ones.
    assert overview.summary.core_plan_count == 2
    assert overview.summary.core_active_plan_count == 1
    assert overview.summary.core_task_count == 3
    # Only the blocked core task is open; completed and retired are not.
    assert overview.summary.core_open_task_count == 1
    assert overview.summary.core_requirement_count == 1
    assert overview.summary.core_test_case_count == 2
    # The open core task joins the legacy open work-item aggregate (no legacy
    # todos or tasks are present in this fixture).
    assert overview.summary.open_work_item_count == 1
    assert [item.id for item in overview.active_core_plans.items] == ["plan.core.a"]
    assert overview.active_core_plans.total_count == 1


def test_overview_stream_projects_core_cards_for_the_overview_resource() -> None:
    core_plan = _core_plan("plan.core.a", "active")
    core_stage = _core_stage("stage.a", "plan.core.a", ordinal=1, status="active")
    core_task = _core_task("task.core.1", "stage.a", "blocked")
    requirement = _requirement("requirement.alpha")
    module_test = _core_test_case("test.module.1", "ModuleTestCase")

    plan_item = project_stream_item(core_plan, "overview")
    assert plan_item is not None
    assert plan_item["execution_status"] == "active"
    assert set(plan_item) >= {"id", "summary", "description", "requirement_ids"}

    stage_item = project_stream_item(core_stage, "overview")
    assert stage_item is not None
    assert stage_item["plan_id"] == "plan.core.a"
    assert set(stage_item) >= {"id", "plan_id", "ordinal", "depends_on_stage_ids"}

    task_item = project_stream_item(core_task, "overview")
    assert task_item is not None
    assert task_item["stage_id"] == "stage.a"

    requirement_item = project_stream_item(requirement, "overview")
    assert requirement_item is not None
    assert requirement_item["request_type"] == "bug_fix"

    test_item = project_stream_item(module_test, "overview")
    assert test_item is not None
    assert test_item["type"] == "ModuleTestCase"

    # Dedicated resources keep their own record-type allowlists.
    assert project_stream_item(core_plan, "plans") is None
    assert project_stream_item(core_task, "tasks") is None


def test_projections_are_pure_snapshot_operations(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = _snapshot((_plan("plan.alpha"),))
    monkeypatch.setattr(Path, "read_bytes", lambda _self: pytest.fail("filesystem read"))
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: pytest.fail("git invocation"))
    monkeypatch.setattr(
        AsgsApplication,
        "open",
        lambda *_args, **_kwargs: pytest.fail("working tree application open"),
    )

    assert project_overview(snapshot).active_plans.items[0].id == "plan.alpha"
    assert project_structure(snapshot).modules == ()
    assert [item.id for item in project_plans(snapshot).plans] == ["plan.alpha"]
    assert project_todos(snapshot).todos == ()
    assert project_tasks(snapshot).tasks == ()
    assert project_test_cases(snapshot).test_cases == ()
