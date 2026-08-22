"""``exec_traj`` dump/undo bundle governance (Todo entity revision).

``todo_dump_finished`` is exactly one Task update whose changed fields are
``{exec_traj}`` (a ``set``); ``todo_undo_finished`` is exactly one Task
update whose changed fields are ``{exec_traj}`` (an ``unset``).  Both bundle
validators run in the ``validate_core_final_record_set`` chain, and generic
CRUD policy authorizes the narrow updates through
``validate_generic_mutation``'s lifecycle OR chain so the dump/undo are legal
on an active or completed Task.  The service layer intercepts repeated dumps
(``dump_state == dumped``) before any bundle is constructed, so the dump
validator only ever sees the first-dump shape (``before`` carries no
exec_traj) and the undo validator only ever sees the first-undo shape
(``before`` carries one, ``after`` and the final records do not).
"""

from __future__ import annotations

from collections.abc import Mapping
from importlib.resources import files
from pathlib import Path
import subprocess

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.application import AsgsApplication
from asgs.core_records.models import CoreMutationContext
from asgs.core_records.mutation_policy import (
    _EXEC_TRAJ_UNDO_COMMANDS,
    _TODO_DUMP_COMMANDS,
)
from asgs.core_records.validation import validate_core_final_record_set
from asgs.errors import AsgsError, ErrorCode
from asgs.local_store import LocalStore
from asgs.local_store.todo_deque import LocalTodo, TodoDeque, TodoDequeError
from asgs.project import ProjectContext, load_project_context
from asgs.records import LoadedRecord, RecordSet, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.meta import effective_revision
from asgs.records.path_policy import canonical_record_repo_path
from asgs.schema.registry import load_registry_bytes
from asgs.todo import service as todo_service
from asgs.todo.service import (
    TodoDumpResult,
    TodoUndoResult,
    branch_enqueue_todo,
    dump_todo_finished,
    finish_todo,
    undo_todo_finished,
)
from asgs.workspaces import Workspace, WorkspaceCatalog
from tests.conftest import create_git_project

_TXN = "mcp-" + "a" * 64

_TRAJ = {
    "asgs.exec_traj.v1": {
        "schema": "asgs-exec-traj/v1",
        "branch": "feature/x",
        "deque_revision": 4,
        "dumped_at": "2026-08-13T12:00:00Z",
        "dumped_by_agent_profile_id": None,
        "finished": [
            {
                "id": "todo.a",
                "summary": "Dump the trajectory",
                "status": "active",
                "priority": "medium",
                "module_id": "module.a",
                "order_index": 0,
                "created_at": "2026-08-13T12:00:00Z",
                "updated_at": "2026-08-13T12:00:00Z",
            }
        ],
        "truncated": False,
    }
}

_NOW = "2026-08-13T12:00:00Z"


def _todo(record_id: str, **overrides: object) -> LocalTodo:
    data: dict[str, object] = {
        "id": record_id,
        "type": "Todo",
        "summary": f"Todo {record_id}",
        "status": "active",
        "priority": "medium",
        "module_id": "module.alpha",
        "order_index": 0,
        "created_at": _NOW,
        "updated_at": _NOW,
    }
    data.update(overrides)
    return LocalTodo.from_data(data)


def _registry():
    package = files("asgs.templates.core_registry")
    return load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )


def _loaded(
    record_type: str, record_id: str, fields: dict[str, object], revision: int = 1
) -> LoadedRecord:
    registry = _registry()
    data = with_record_meta(
        {"id": record_id, "type": record_type, **fields},
        revision,
        _TXN,
        operation="create",
        new_schema_version=f"asgs-record/{record_type}/v1",
    )
    path = canonical_record_repo_path(".agent-state", record_type, record_id, data)
    return LoadedRecord(
        record_id,
        record_type,
        path,
        data,
        canonical_record_bytes(record_type, data, registry),
    )


def _requirement() -> LoadedRecord:
    return _loaded(
        "Requirement",
        "requirement.one",
        {
            "summary": "Dump requirement",
            "description": "Anchor the dump plan.",
            "request_type": "new_feature",
            "request_details": {
                "request_type": "new_feature",
                "desired_behavior": "Trajectories are weak credentials.",
                "affected_users": ["maintainers"],
            },
            "user_stories": [
                {
                    "story_id": "story.dump",
                    "actor": "maintainer",
                    "situation": "a task finishes",
                    "action": "dumps its finished todo trajectory",
                    "expected_result": "the trajectory lands on the Task",
                }
            ],
            "acceptance_criteria": [
                {
                    "criterion_id": "criterion.dump",
                    "description": "Dumps are evidence-free.",
                    "verification_method": "module_test",
                    "required_evidence_kinds": ["assertion_report"],
                }
            ],
            "must_not_happen": [],
            "must_not_change": [],
            "lifecycle_status": "active",
        },
    )


def _plan() -> LoadedRecord:
    return _loaded(
        "Plan",
        "plan.one",
        {
            "summary": "Dump plan",
            "description": "The plan whose task carries the trajectory.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": "active",
        },
    )


def _stage() -> LoadedRecord:
    return _loaded(
        "PlanStage",
        "stage.one",
        {
            "plan_id": "plan.one",
            "ordinal": 1,
            "summary": "Execute the dump",
            "description": "The one execution stage.",
            "status": "active",
            "depends_on_stage_ids": [],
            "entry_conditions": [],
            "expected_results": [],
            "completion_conditions": ["The dump is exact."],
        },
    )


def _task_fields(
    status: str, *, trajectory: Mapping[str, object] | None = None
) -> dict[str, object]:
    fields: dict[str, object] = {
        "stage_id": "stage.one",
        "summary": "Dump the todo trajectory",
        "description": "The task that receives the trajectory.",
        "status": status,
        "completion_requirement": "required",
        "planned_changes": [
            {
                "operation": "modify",
                "target_paths": ["src/dump.py"],
                "expected_after": "The dump applies.",
            }
        ],
        "completion_conditions": ["The trajectory lands."],
    }
    if trajectory is not None:
        fields["exec_traj"] = trajectory
    return fields


def _task(
    status: str = "active",
    *,
    trajectory: Mapping[str, object] | None = None,
    revision: int = 2,
) -> LoadedRecord:
    return _loaded(
        "Task", "task.one", _task_fields(status, trajectory=trajectory), revision=revision
    )


def _final_records(
    *,
    task_status: str = "active",
    trajectory: Mapping[str, object] | None = _TRAJ,
) -> RecordSet:
    records = {
        record.record_id: record
        for record in (
            _requirement(),
            _plan(),
            _stage(),
            _task(task_status, trajectory=trajectory),
        )
    }
    return RecordSet(records)


def _dump_update_context(
    *,
    command_name: str = "todo_dump_finished",
    task_status: str = "active",
    before_trajectory: Mapping[str, object] | None = None,
    after_trajectory: Mapping[str, object] | None = _TRAJ,
    changed_fields: frozenset[str] | None = None,
    operation_shapes: tuple[tuple[str, str], ...] | None = None,
) -> CoreMutationContext:
    before = _task(task_status, trajectory=before_trajectory).data
    after = _task(task_status, trajectory=after_trajectory).data
    return CoreMutationContext(
        record_id="task.one",
        record_type="Task",
        operation="update",
        before_data=before,
        after_data=after,
        changed_fields=frozenset({"exec_traj"}) if changed_fields is None else changed_fields,
        explicit_embedded_removals=frozenset(),
        operation_shapes=(("set", "exec_traj"),) if operation_shapes is None else operation_shapes,
        command_name=command_name,
    )


def _undo_update_context(
    *,
    command_name: str = "todo_undo_finished",
    task_status: str = "active",
    before_trajectory: Mapping[str, object] | None = _TRAJ,
    after_trajectory: Mapping[str, object] | None = None,
    changed_fields: frozenset[str] | None = None,
    operation_shapes: tuple[tuple[str, str], ...] | None = None,
) -> CoreMutationContext:
    before = _task(task_status, trajectory=before_trajectory).data
    after = _task(task_status, trajectory=after_trajectory).data
    return CoreMutationContext(
        record_id="task.one",
        record_type="Task",
        operation="update",
        before_data=before,
        after_data=after,
        changed_fields=frozenset({"exec_traj"}) if changed_fields is None else changed_fields,
        explicit_embedded_removals=frozenset(),
        operation_shapes=(("unset", "exec_traj"),)
        if operation_shapes is None
        else operation_shapes,
        command_name=command_name,
    )


def _assert_chain_rejects(
    contexts: tuple[CoreMutationContext, ...], records: RecordSet
) -> AsgsError:
    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(records, _registry(), contexts=contexts)
    return caught.value


def _json_equal(left: object, right: object) -> bool:
    """Compare two JSON-shaped values across the record layer's freeze.

    Loaded records deep-freeze annotations (mappingproxy/tuple containers),
    so plain equality against the raw trajectory fails on container types.
    """
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return set(left) == set(right) and all(_json_equal(left[key], right[key]) for key in left)
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(_json_equal(a, b) for a, b in zip(left, right))
    return left == right


# ---------------------------------------------------------------------------
# bundle validators (through the full validate_core_final_record_set chain)
# ---------------------------------------------------------------------------


def test_todo_dump_commands_are_exactly_the_one_dump_action() -> None:
    assert _TODO_DUMP_COMMANDS == frozenset({"todo_dump_finished"})
    assert _EXEC_TRAJ_UNDO_COMMANDS == frozenset({"todo_undo_finished"})


def test_dump_bundle_is_accepted_on_an_active_task_through_the_full_chain() -> None:
    # The chain also proves registration: without the bundle validator wired
    # into validate_core_final_record_set the dump-shaped bundle would fail
    # the generic final-state or shape checks.
    validate_core_final_record_set(
        _final_records(),
        _registry(),
        contexts=(_dump_update_context(task_status="active"),),
    )


def test_dump_bundle_is_accepted_on_a_completed_task() -> None:
    validate_core_final_record_set(
        _final_records(task_status="completed"),
        _registry(),
        contexts=(_dump_update_context(task_status="completed"),),
    )


def test_dump_bundle_is_accepted_on_a_planned_task() -> None:
    validate_core_final_record_set(
        _final_records(task_status="planned"),
        _registry(),
        contexts=(_dump_update_context(task_status="planned"),),
    )


def test_dump_bundle_rejects_a_second_change_in_the_same_bundle() -> None:
    # A second Task update under the same command name passes generic CRUD
    # policy, so only the registered bundle validator can reject it.
    extra_before = _loaded("Task", "task.two", _task_fields("planned"), revision=1)
    extra_after = _loaded(
        "Task", "task.two", {**_task_fields("planned"), "summary": "Changed summary"}, revision=1
    )
    extra = CoreMutationContext(
        record_id="task.two",
        record_type="Task",
        operation="update",
        before_data=extra_before.data,
        after_data=extra_after.data,
        changed_fields=frozenset({"summary"}),
        explicit_embedded_removals=frozenset(),
        operation_shapes=(("set", "summary"),),
        command_name="todo_dump_finished",
    )
    records = _final_records()
    final_with_extra = RecordSet({**records.by_id, "task.two": extra_after})

    error = _assert_chain_rejects((_dump_update_context(), extra), final_with_extra)
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_dump_bundle_rejects_a_mixed_completion_command() -> None:
    result_record = _loaded(
        "TaskResult",
        "result.task.one",
        {
            "task_id": "task.one",
            "stage_id": "stage.one",
            "plan_id": "plan.one",
            "subject_type": "task",
            "subject_id": "task.one",
            "outcome": "passed",
            "test_evidence_ids": ["evidence.one"],
            "observed_at": "2026-08-13T12:00:00Z",
        },
    )
    completion_extra = CoreMutationContext(
        record_id="result.task.one",
        record_type="TaskResult",
        operation="create",
        before_data=None,
        after_data=result_record.data,
        changed_fields=frozenset(),
        explicit_embedded_removals=frozenset(),
        command_name="complete_task",
    )
    records = _final_records()
    final_with_result = RecordSet({**records.by_id, result_record.record_id: result_record})

    error = _assert_chain_rejects((_dump_update_context(), completion_extra), final_with_result)
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_dump_bundle_rejects_a_create_instead_of_an_update() -> None:
    create_context = CoreMutationContext(
        record_id="task.one",
        record_type="Task",
        operation="create",
        before_data=None,
        after_data=_task("planned").data,
        changed_fields=frozenset(),
        explicit_embedded_removals=frozenset(),
        command_name="todo_dump_finished",
    )
    error = _assert_chain_rejects(
        (create_context,), _final_records(task_status="planned", trajectory=None)
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_dump_bundle_rejects_a_non_task_record() -> None:
    plan = _plan()
    plan_after = {**plan.data, "exec_traj": _TRAJ}
    plan_context = CoreMutationContext(
        record_id="plan.one",
        record_type="Plan",
        operation="update",
        before_data=plan.data,
        after_data=plan_after,
        changed_fields=frozenset({"exec_traj"}),
        explicit_embedded_removals=frozenset(),
        operation_shapes=(("set", "exec_traj"),),
        command_name="todo_dump_finished",
    )
    final_plan = LoadedRecord(plan.record_id, plan.type, plan.repo_path, plan_after, plan.raw_bytes)
    records = _final_records(trajectory=None)
    error = _assert_chain_rejects(
        (plan_context,), RecordSet({**records.by_id, "plan.one": final_plan})
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_dump_bundle_rejects_a_before_state_that_already_has_a_trajectory() -> None:
    # The idempotent second dump never constructs a bundle (the service
    # intercepts it), so this validator only accepts the first-dump shape.
    error = _assert_chain_rejects(
        (_dump_update_context(before_trajectory=_TRAJ),), _final_records()
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_dump_bundle_rejects_undeclared_changed_fields() -> None:
    error = _assert_chain_rejects(
        (
            _dump_update_context(
                changed_fields=frozenset({"exec_traj", "summary"}),
            ),
        ),
        _final_records(),
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_dump_bundle_rejects_wrong_operation_shapes() -> None:
    error = _assert_chain_rejects(
        (
            _dump_update_context(
                operation_shapes=(("set", "exec_traj"), ("set", "summary")),
            ),
        ),
        _final_records(),
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_dump_bundle_rejects_a_final_task_without_the_trajectory() -> None:
    # Through the chain, the context-vs-final-state equality check fires
    # first (INVALID_RECORD); the bundle validator's own final-state check is
    # pinned directly below.
    error = _assert_chain_rejects((_dump_update_context(),), _final_records(trajectory=None))
    assert error.code in {ErrorCode.INVALID_RECORD, ErrorCode.INVALID_STATE_TRANSITION}


def test_dump_bundle_validator_rejects_a_final_trajectory_mismatch() -> None:
    from asgs.core_records.mutation_policy import validate_exec_traj_dump_bundle_contexts

    with pytest.raises(AsgsError) as caught:
        validate_exec_traj_dump_bundle_contexts(
            (_dump_update_context(),), _final_records(trajectory=None)
        )
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_undo_bundle_is_accepted_on_an_active_task_through_the_full_chain() -> None:
    validate_core_final_record_set(
        _final_records(trajectory=None),
        _registry(),
        contexts=(_undo_update_context(task_status="active"),),
    )


def test_undo_bundle_is_accepted_on_a_completed_task() -> None:
    validate_core_final_record_set(
        _final_records(task_status="completed", trajectory=None),
        _registry(),
        contexts=(_undo_update_context(task_status="completed"),),
    )


def test_undo_bundle_rejects_a_second_change_in_the_same_bundle() -> None:
    extra_before = _loaded("Task", "task.two", _task_fields("planned"), revision=1)
    extra_after = _loaded(
        "Task", "task.two", {**_task_fields("planned"), "summary": "Changed summary"}, revision=1
    )
    extra = CoreMutationContext(
        record_id="task.two",
        record_type="Task",
        operation="update",
        before_data=extra_before.data,
        after_data=extra_after.data,
        changed_fields=frozenset({"summary"}),
        explicit_embedded_removals=frozenset(),
        operation_shapes=(("set", "summary"),),
        command_name="todo_undo_finished",
    )
    records = _final_records(trajectory=None)
    final_with_extra = RecordSet({**records.by_id, "task.two": extra_after})

    error = _assert_chain_rejects((_undo_update_context(), extra), final_with_extra)
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_undo_bundle_rejects_a_mixed_completion_command() -> None:
    result_record = _loaded(
        "TaskResult",
        "result.task.one",
        {
            "task_id": "task.one",
            "stage_id": "stage.one",
            "plan_id": "plan.one",
            "subject_type": "task",
            "subject_id": "task.one",
            "outcome": "passed",
            "test_evidence_ids": ["evidence.one"],
            "observed_at": "2026-08-13T12:00:00Z",
        },
    )
    completion_extra = CoreMutationContext(
        record_id="result.task.one",
        record_type="TaskResult",
        operation="create",
        before_data=None,
        after_data=result_record.data,
        changed_fields=frozenset(),
        explicit_embedded_removals=frozenset(),
        command_name="complete_task",
    )
    records = _final_records(trajectory=None)
    final_with_result = RecordSet({**records.by_id, result_record.record_id: result_record})

    error = _assert_chain_rejects((_undo_update_context(), completion_extra), final_with_result)
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_undo_bundle_rejects_a_create_instead_of_an_update() -> None:
    create_context = CoreMutationContext(
        record_id="task.one",
        record_type="Task",
        operation="create",
        before_data=None,
        after_data=_task("planned").data,
        changed_fields=frozenset(),
        explicit_embedded_removals=frozenset(),
        command_name="todo_undo_finished",
    )
    error = _assert_chain_rejects(
        (create_context,), _final_records(task_status="planned", trajectory=None)
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_undo_bundle_rejects_a_before_state_without_a_trajectory() -> None:
    # The repeated undo never constructs a bundle (the service rejects it as
    # "nothing to undo"), so this validator only accepts the first-undo shape.
    error = _assert_chain_rejects(
        (_undo_update_context(before_trajectory=None),), _final_records(trajectory=None)
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_undo_bundle_rejects_an_after_state_that_still_has_a_trajectory() -> None:
    error = _assert_chain_rejects((_undo_update_context(after_trajectory=_TRAJ),), _final_records())
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_undo_bundle_rejects_wrong_operation_shapes() -> None:
    error = _assert_chain_rejects(
        (
            _undo_update_context(
                operation_shapes=(("set", "exec_traj"),),
            ),
        ),
        _final_records(trajectory=None),
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_undo_bundle_rejects_a_final_task_that_still_has_a_trajectory() -> None:
    # Through the chain, the context-vs-final-state equality check fires
    # first (INVALID_RECORD); the bundle validator's own final-state check is
    # pinned directly below.
    error = _assert_chain_rejects((_undo_update_context(),), _final_records())
    assert error.code in {ErrorCode.INVALID_RECORD, ErrorCode.INVALID_STATE_TRANSITION}


def test_undo_bundle_validator_rejects_a_final_trajectory_remnant() -> None:
    from asgs.core_records.mutation_policy import validate_exec_traj_undo_bundle_contexts

    with pytest.raises(AsgsError) as caught:
        validate_exec_traj_undo_bundle_contexts((_undo_update_context(),), _final_records())
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


# ---------------------------------------------------------------------------
# service-level dump/undo flow against a committed core project
# ---------------------------------------------------------------------------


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


def _install_core_registry(root: Path) -> None:
    package = files("asgs.templates.core_registry")
    registry_root = root / ".agent-state" / "registry"
    registry_root.mkdir(parents=True)
    (registry_root / "field-types.yaml").write_bytes(
        package.joinpath("field-types.yaml").read_bytes()
    )
    (registry_root / "fields.yaml").write_bytes(package.joinpath("fields.yaml").read_bytes())


def _write_records(root: Path, records: tuple[LoadedRecord, ...]) -> None:
    for record in records:
        target = root / record.repo_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(record.raw_bytes)


def _dump_project(
    tmp_path: Path,
) -> tuple[Path, ProjectContext, WorkspaceCatalog, Workspace, LocalStore]:
    root = create_git_project(tmp_path, "dump-project", project_name="dump-project")
    _install_core_registry(root)
    records = (
        _requirement(),
        _plan(),
        _stage(),
        _task("planned", revision=1),
        _loaded("Task", "task.two", _task_fields("planned"), revision=1),
    )
    _write_records(root, records)
    _git(root, "add", ".")
    _git(root, "commit", "-m", "install dump fixture records")

    context = load_project_context(root)
    catalog = WorkspaceCatalog(tmp_path / "catalog" / "workspaces.yaml")
    workspace = catalog.attach(root)
    local_store = LocalStore(context.state_root)
    return root, context, catalog, workspace, local_store


def _task_revision(root: Path, task_id: str) -> int:
    opened = AsgsApplication.open(root)
    record = opened.records.by_id[task_id]
    return effective_revision(record.data)


def _finished_dump_project(
    tmp_path: Path,
    branch: str = "feature/x",
    *todo_ids: str,
):
    root, context, catalog, workspace, local_store = _dump_project(tmp_path)
    if not todo_ids:
        todo_ids = ("todo.a", "todo.b")
    for todo_id in todo_ids:
        branch_enqueue_todo(context, branch=branch, todo=_todo(todo_id))
    for todo_id in todo_ids:
        finish_todo(context, branch=branch, todo_id=todo_id)
    return root, context, catalog, workspace, local_store


def _dump(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace: Workspace,
    root: Path,
    *,
    task_id: str = "task.one",
    request_id: str = "dump-1",
    branch: str = "feature/x",
) -> TodoDumpResult:
    return dump_todo_finished(
        context,
        catalog,
        workspace_id=workspace.workspace_id,
        request_id=request_id,
        task_id=task_id,
        expected_revision=_task_revision(root, task_id),
        branch=branch,
    )


def _undo(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace: Workspace,
    root: Path,
    *,
    task_id: str = "task.one",
    request_id: str = "undo-1",
    branch: str = "feature/x",
) -> TodoUndoResult:
    return undo_todo_finished(
        context,
        catalog,
        workspace_id=workspace.workspace_id,
        request_id=request_id,
        task_id=task_id,
        expected_revision=_task_revision(root, task_id),
        branch=branch,
    )


def test_dump_requires_an_empty_active_deque(tmp_path: Path) -> None:
    root, context, catalog, workspace, local_store = _dump_project(tmp_path)
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.a"))
    finish_todo(context, branch="feature/x", todo_id="todo.a")
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.b"))

    with pytest.raises(TodoDequeError) as caught:
        _dump(context, catalog, workspace, root)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert "todo must be empty before dumping" in str(caught.value)
    assert TodoDeque(local_store).state().dump_state == "none"


def test_dump_rejects_an_empty_finished_list(tmp_path: Path) -> None:
    root, context, catalog, workspace, local_store = _dump_project(tmp_path)

    with pytest.raises(TodoDequeError) as caught:
        _dump(context, catalog, workspace, root)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert "nothing finished to dump" in str(caught.value)
    assert TodoDeque(local_store).state().dump_state == "none"


def test_dump_constructs_a_trajectory_from_the_finished_list(tmp_path: Path) -> None:
    root, context, catalog, workspace, local_store = _finished_dump_project(tmp_path)
    before_state = TodoDeque(local_store).state()

    result = _dump(context, catalog, workspace, root)

    assert isinstance(result, TodoDumpResult)
    assert result.already_dumped is False
    assert result.task_id == "task.one"
    assert result.finished_count == 2
    assert result.transaction_id is not None
    assert result.transaction_hash is not None
    inner = result.trajectory["asgs.exec_traj.v1"]
    assert isinstance(inner, Mapping)
    assert inner["schema"] == "asgs-exec-traj/v1"
    assert inner["branch"] == "feature/x"
    assert inner["deque_revision"] == before_state.revision
    assert inner["dumped_at"]  # dump metadata replaces the retired seal trio
    assert inner["dumped_by_agent_profile_id"] is None
    assert inner["truncated"] is False
    assert [item["id"] for item in inner["finished"]] == ["todo.a", "todo.b"]
    # Trajectory entries align with LocalTodo fields; updated_at reflects the
    # finish moment (finish refreshes it), so the frozen item is the source.
    finished_todo_a = TodoDeque(local_store).finished()[0].to_data()
    assert inner["finished"][0] == {
        key: finished_todo_a[key]
        for key in (
            "id",
            "summary",
            "status",
            "priority",
            "module_id",
            "order_index",
            "created_at",
            "updated_at",
        )
    }

    # The deque is marked dumped and frozen; the Task now carries the
    # trajectory.
    state = TodoDeque(local_store).state()
    assert state.dump_state == "dumped"
    assert state.dumped_task_id == "task.one"
    assert state.add_forbidden is True
    assert state.op_forbidden is True
    opened = AsgsApplication.open(root)
    assert _json_equal(opened.records.by_id["task.one"].data.get("exec_traj"), result.trajectory)


def test_repeated_dump_returns_the_original_result_without_rewriting(tmp_path: Path) -> None:
    root, context, catalog, workspace, local_store = _finished_dump_project(tmp_path)
    first = _dump(context, catalog, workspace, root, request_id="dump-1")
    revision_after_dump = TodoDeque(local_store).state().revision

    second = _dump(context, catalog, workspace, root, request_id="dump-2")

    assert second.already_dumped is True
    assert second.transaction_id == first.transaction_id
    assert second.transaction_hash == first.transaction_hash
    assert second.trajectory == first.trajectory
    assert second.finished_count == first.finished_count
    # Nothing was rewritten: the deque document and the Task record are intact.
    assert TodoDeque(local_store).state().revision == revision_after_dump
    opened = AsgsApplication.open(root)
    assert _json_equal(opened.records.by_id["task.one"].data.get("exec_traj"), first.trajectory)


def test_undo_strips_exec_traj_and_unfreezes_the_deque(tmp_path: Path) -> None:
    root, context, catalog, workspace, local_store = _finished_dump_project(tmp_path)
    _dump(context, catalog, workspace, root)
    before_undo = TodoDeque(local_store).state()

    result = _undo(context, catalog, workspace, root)

    assert isinstance(result, TodoUndoResult)
    assert result.task_id == "task.one"
    assert result.transaction_id is not None
    assert result.transaction_hash is not None
    assert result.add_forbidden is False
    assert result.op_forbidden is False
    # The Task no longer carries exec_traj and the deque is unfrozen.
    opened = AsgsApplication.open(root)
    assert "exec_traj" not in opened.records.by_id["task.one"].data
    state = TodoDeque(local_store).state()
    assert state.dump_state == "none"
    assert state.dumped_task_id is None
    assert state.add_forbidden is False
    assert state.op_forbidden is False
    assert state.revision == before_undo.revision + 1
    # The dump receipt is deleted with the dump mark.
    assert local_store.read_yaml("todos/dumps/task.one.yaml") is None
    # The trajectory itself stays frozen (finished items are untouched).
    assert [item.id for item in TodoDeque(local_store).finished()] == ["todo.a", "todo.b"]


def test_undo_before_any_dump_is_a_stable_error(tmp_path: Path) -> None:
    root, context, catalog, workspace, _local_store = _finished_dump_project(tmp_path)

    with pytest.raises(TodoDequeError) as caught:
        _undo(context, catalog, workspace, root)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert "nothing to undo" in str(caught.value)


def test_repeated_undo_is_a_stable_error(tmp_path: Path) -> None:
    root, context, catalog, workspace, _local_store = _finished_dump_project(tmp_path)
    _dump(context, catalog, workspace, root)
    _undo(context, catalog, workspace, root)

    with pytest.raises(TodoDequeError) as caught:
        _undo(context, catalog, workspace, root, request_id="undo-2")

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert "nothing to undo" in str(caught.value)


def test_undo_rejects_a_task_that_was_not_the_dump_target(tmp_path: Path) -> None:
    root, context, catalog, workspace, _local_store = _finished_dump_project(tmp_path)
    _dump(context, catalog, workspace, root, task_id="task.one")

    with pytest.raises(TodoDequeError) as caught:
        _undo(context, catalog, workspace, root, task_id="task.two")

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert "does not match the dumped task" in str(caught.value)


def test_undo_then_reseed_dumps_a_second_trajectory_with_revision_semantics(
    tmp_path: Path,
) -> None:
    root, context, catalog, workspace, local_store = _finished_dump_project(tmp_path)
    first = _dump(context, catalog, workspace, root)
    _undo(context, catalog, workspace, root)

    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.c", status="in_progress"))
    finish_todo(context, branch="feature/x", todo_id="todo.c")

    second = _dump(context, catalog, workspace, root, request_id="dump-2")

    assert second.already_dumped is False
    assert second.trajectory != first.trajectory
    second_inner = second.trajectory["asgs.exec_traj.v1"]
    first_inner = first.trajectory["asgs.exec_traj.v1"]
    assert second_inner["deque_revision"] > first_inner["deque_revision"]
    assert [item["id"] for item in second_inner["finished"]] == [
        "todo.a",
        "todo.b",
        "todo.c",
    ]
    assert second.finished_count == 3
    opened = AsgsApplication.open(root)
    assert _json_equal(opened.records.by_id["task.one"].data.get("exec_traj"), second.trajectory)


def test_dump_rejects_a_task_that_already_has_a_trajectory(tmp_path: Path) -> None:
    root, context, catalog, workspace, local_store = _finished_dump_project(tmp_path)
    _dump(context, catalog, workspace, root)
    # Simulate the torn state the "already dumped" guard exists for: the Task
    # carries the trajectory but the deque mark was lost, so the idempotent
    # replay cannot apply and the bundle resolver must refuse.
    state = TodoDeque(local_store).state()
    local_store.write_yaml(
        "todos/deque.yaml",
        {
            "schema": "asgs-local-todo-deque/v3",
            "ordered_ids": list(state.ordered_ids),
            "head_index": state.head_index,
            "revision": state.revision + 1,
            "owner_branch": state.owner_branch,
            "finished_ids": list(state.finished_ids),
            "add_forbidden": False,
            "op_forbidden": False,
            "dump_state": "none",
            "dumped_task_id": None,
        },
    )

    with pytest.raises(AsgsError) as caught:
        _dump(context, catalog, workspace, root, request_id="dump-2")

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert TodoDeque(local_store).state().dump_state == "none"


def test_dump_truncates_an_oversized_trajectory_and_marks_it(tmp_path: Path) -> None:
    root, context, catalog, workspace, _local_store = _dump_project(tmp_path)
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.a", summary="x" * 20_000))
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.b", summary="y" * 20_000))
    finish_todo(context, branch="feature/x", todo_id="todo.a")
    finish_todo(context, branch="feature/x", todo_id="todo.b")

    result = _dump(context, catalog, workspace, root)

    inner = result.trajectory["asgs.exec_traj.v1"]
    assert isinstance(inner, Mapping)
    assert inner["truncated"] is True
    assert [item["id"] for item in inner["finished"]] == ["todo.a", "todo.b"]
    for item in inner["finished"]:
        summary = item["summary"]
        assert isinstance(summary, str)
        assert len(summary.encode("utf-8")) < 8192
    assert (
        len(yaml.safe_dump(result.trajectory, allow_unicode=True, sort_keys=True).encode("utf-8"))
        <= 8192
    )


def test_dump_rejects_a_trajectory_whose_metadata_alone_exceeds_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(todo_service, "_SNAPSHOT_MAX_BYTES", 150)
    root, context, catalog, workspace, _local_store = _finished_dump_project(tmp_path)

    with pytest.raises(TodoDequeError) as caught:
        _dump(context, catalog, workspace, root)

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert "metadata alone exceeds" in str(caught.value)
