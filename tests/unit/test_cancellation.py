"""CancellationAction objects, cancel_plan cascade bundles, fence, and reconciler.

Phase 2 follow-up Task 4: ``cancel_plan`` is no longer a single-record
execution-status transition.  It is a two-phase cancellation action: a
``prepared`` local object (fence active) whose durable bundle cancels the Plan
and every incomplete Stage/Task atomically, then ``ready``, then the
reconciler's ``completed``/``failed`` terminal states.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import UUID

import pytest

from asgs.application import AsgsApplication
from asgs.audit.inventory import git_head
from asgs.cancellation.models import CancellationAction
from asgs.cancellation.service import (
    cancel_plan,
    cancellation_fence_open,
    prepare_cancellation,
    reconcile_cancellation_actions,
)
from asgs.cancellation.store import CancellationActionStore
from asgs.commands import RecordBundleCommand, SetOperation, UpdateRecordCommand, plan_record_bundle
from asgs.errors import AsgsError, ErrorCode
from asgs.local_store.store import LocalStore
from asgs.project import ProjectContext, load_project_context
from asgs.records import LoadedRecord, RecordSet, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.path_policy import canonical_record_repo_path
from asgs.workspaces import WorkspaceCatalog
from tests.conftest import create_git_project

from tests.unit.test_execution_transitions import _registry


_WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
_MCP_ID = re.compile(r"^mcp-[0-9a-f]{64}$")

_ROOT = Path(__file__).resolve().parents[2]
_SOURCE_ROOT = _ROOT / "src"
_DRIVER = Path(__file__).resolve().parents[1] / "fault_injection" / "_cancellation_crash_driver.py"
_PROCESS_EXIT = 86
_PROCESS_TIMEOUT_SECONDS = 60


# -- in-memory record helpers ----------------------------------------------


def _loaded_core_record(
    record_type: str, record_id: str, fields: dict[str, object]
) -> LoadedRecord:
    registry = _registry()
    data = with_record_meta(
        {"id": record_id, "type": record_type, **fields},
        1,
        "mcp-" + "a" * 64,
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


def _requirement_record() -> dict[str, object]:
    return {
        "summary": "Strict cancellation",
        "description": "Validate cancellation bundles.",
        "request_type": "new_feature",
        "request_details": {
            "request_type": "new_feature",
            "desired_behavior": "Cancellation is atomic.",
            "affected_users": ["maintainers"],
        },
        "user_stories": [
            {
                "story_id": "story.cancellation",
                "actor": "maintainer",
                "situation": "a plan must stop",
                "action": "cancels the plan",
                "expected_result": "the members cancel atomically",
            }
        ],
        "acceptance_criteria": [
            {
                "criterion_id": "criterion.cancellation",
                "description": "Cancellation covers every incomplete member.",
                "verification_method": "module_test",
                "required_evidence_kinds": ["assertion_report"],
            }
        ],
        "must_not_happen": [],
        "must_not_change": [],
        "lifecycle_status": "active",
    }


def _plan_record(execution_status: str) -> dict[str, object]:
    return {
        "summary": "Cancellation plan",
        "description": "The plan that will be cancelled.",
        "requirement_ids": ["requirement.one"],
        "included_components": [],
        "included_paths": ["src/**"],
        "included_behaviors": [],
        "excluded_components": [],
        "excluded_paths": [],
        "excluded_behaviors": [],
        "execution_status": execution_status,
    }


def _stage_record(stage_id: str, status: str) -> dict[str, object]:
    return {
        "plan_id": "plan.one",
        "ordinal": 1,
        "summary": f"Stage {stage_id}",
        "description": f"Bounded change for {stage_id}.",
        "status": status,
        "depends_on_stage_ids": [],
        "entry_conditions": [],
        "expected_results": [],
        "completion_conditions": ["The focused verification passes."],
    }


def _task_record(task_id: str, stage_id: str, status: str) -> dict[str, object]:
    return {
        "stage_id": stage_id,
        "summary": f"Task {task_id}",
        "description": f"The implementation for {task_id}.",
        "status": status,
        "completion_requirement": "required",
        "planned_changes": [
            {
                "operation": "modify",
                "target_paths": ["src/implementation.py"],
                "expected_after": "The implementation changes.",
            }
        ],
        "completion_conditions": ["The focused tests pass."],
    }


def _stage_result_record(result_id: str, stage_id: str) -> dict[str, object]:
    return {
        "stage_id": stage_id,
        "plan_id": "plan.one",
        "subject_type": "stage",
        "subject_id": stage_id,
        "outcome": "passed",
        "test_evidence_ids": ["evidence.one"],
        "observed_at": "2026-08-14T00:00:00Z",
    }


def _test_case_record() -> dict[str, object]:
    return {
        "summary": "Cancellation module test",
        "purpose": "Verify the cancellation implementation.",
        "definition_status": "active",
        "verifies_criterion_ids": ["requirement.one#criterion.cancellation"],
        "required_platforms": ["windows"],
        "required_evidence_kinds": ["assertion_report"],
        "target_module_id": "src/asgs/cancellation.py",
        "inputs": ["plan.one"],
        "expected_outputs": ["cancelled"],
        "setup": ["prepare the fixture"],
        "fixtures": ["cancellation project"],
        "assertions": ["the plan is cancelled"],
        "cleanup": ["remove temp state"],
    }


def _test_binding_record() -> dict[str, object]:
    return {
        "test_case_id": "test_case.one",
        "test_method": "script",
        "paths": ["src/cancellation_test.py"],
        "supported_platforms": ["windows"],
        "artifact_role": "test_driver",
        "covers_step_ids": [],
        "produces_evidence_kinds": ["assertion_report"],
    }


def _test_evidence_record() -> dict[str, object]:
    return {
        "test_case_id": "test_case.one",
        "test_binding_id": "binding.one",
        "test_case_definition_digest": "sha256:" + "a" * 64,
        "test_binding_definition_digest": "sha256:" + "b" * 64,
        "tested_commit": "0" * 40,
        "tested_tree_digest": "sha256:" + "c" * 64,
        "outcome": "passed",
        "evidence_kind": "assertion_report",
        "observed_at": "2026-08-14T00:00:00Z",
    }


def _plan_graph(
    *,
    plan_status: str = "active",
    stage_status: str = "active",
    task_status: str = "active",
) -> tuple[LoadedRecord, ...]:
    """Requirement + Plan + 2 stages (active/completed) + 3 tasks + a result chain."""
    requirement = _loaded_core_record("Requirement", "requirement.one", _requirement_record())
    plan = _loaded_core_record("Plan", "plan.one", _plan_record(plan_status))
    stage_one = _loaded_core_record(
        "PlanStage", "stage.one", _stage_record("stage.one", stage_status)
    )
    stage_two = _loaded_core_record(
        "PlanStage", "stage.two", _stage_record("stage.two", "completed")
    )
    task_one = _loaded_core_record(
        "Task", "task.one", _task_record("task.one", "stage.one", task_status)
    )
    task_two = _loaded_core_record(
        "Task", "task.two", _task_record("task.two", "stage.one", "planned")
    )
    task_three = _loaded_core_record(
        "Task", "task.three", _task_record("task.three", "stage.two", "completed")
    )
    result = _loaded_core_record(
        "StageResult", "result.one", _stage_result_record("result.one", "stage.two")
    )
    test_case = _loaded_core_record("ModuleTestCase", "test_case.one", _test_case_record())
    binding = _loaded_core_record("TestBinding", "binding.one", _test_binding_record())
    evidence = _loaded_core_record("TestEvidence", "evidence.one", _test_evidence_record())
    return (
        requirement,
        plan,
        stage_one,
        stage_two,
        task_one,
        task_two,
        task_three,
        result,
        test_case,
        binding,
        evidence,
    )


def _opened(tmp_path: Path, *records: LoadedRecord) -> AsgsApplication:
    root = tmp_path / "project"
    root.mkdir(parents=True)
    manifest = _project_manifest("cancellation-in-memory")
    return AsgsApplication(
        context=ProjectContext(root, root / ".agent-state", root / ".asgs.yaml", manifest),
        registry=_registry(),
        records=RecordSet({record.record_id: record for record in records}),
        reference_graph=_reference_graph(),
    )


def _reference_graph():
    from asgs.query import ReferenceGraph

    return ReferenceGraph(nodes=(), edges=())


def _project_manifest(project_name: str):
    from asgs.project import ProjectManifest

    return ProjectManifest.model_validate(
        {
            "schema": "asgs-project/v1",
            "project_id": "3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517",
            "project_name": project_name,
            "state_root": ".agent-state",
            "engine_version": "0.2.0",
            "registry_revision": 2,
        }
    )


# -- on-disk project fixture (real git repo, catalog, durable commits) ------


def _install_core_registry(root: Path) -> None:
    from importlib.resources import files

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


def _git(root: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=root,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        timeout=_PROCESS_TIMEOUT_SECONDS,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return completed.stdout


def _cancellation_project(
    tmp_path: Path,
    *,
    plan_status: str = "active",
    stage_status: str = "active",
    task_status: str = "active",
) -> tuple[Path, ProjectContext, WorkspaceCatalog, object, LocalStore]:
    """A committed core project: Requirement + Plan + stages + tasks + result."""
    root = create_git_project(tmp_path, "cancellation-project", project_name="cancellation-project")
    _install_core_registry(root)
    records = _plan_graph(
        plan_status=plan_status, stage_status=stage_status, task_status=task_status
    )
    _write_records(root, records)
    _git(root, "add", ".")
    _git(root, "commit", "-m", "install cancellation fixture records")

    context = load_project_context(root)
    catalog = WorkspaceCatalog(tmp_path / "catalog" / "workspaces.yaml")
    workspace = catalog.attach(root)
    local_store = LocalStore(context.state_root)
    return root, context, catalog, workspace, local_store


# -- end-to-end cascade ------------------------------------------------------


def test_cancel_plan_cascades_plan_and_incomplete_members_e2e(tmp_path: Path) -> None:
    root, context, catalog, workspace, local_store = _cancellation_project(tmp_path)
    opened_before = AsgsApplication.open(root)
    result_path = root / opened_before.records.by_id["result.one"].repo_path
    result_bytes_before = result_path.read_bytes()

    result = cancel_plan(
        context,
        catalog,
        local_store,
        workspace.workspace_id,  # type: ignore[union-attr]
        request_id="cancel-e2e",
        plan_id="plan.one",
        expected_revision=1,
        expected_head=git_head(context),
    )

    assert _MCP_ID.fullmatch(result.transaction_id)
    assert result.action_id == "cancel-cancel-e2e"
    assert result.status == "ready"
    assert result.cancelled_count == 4  # Plan + stage.one + task.one + task.two
    assert result.idempotent is False

    opened = AsgsApplication.open(root)
    assert opened.records.by_id["plan.one"].data["execution_status"] == "cancelled"
    assert opened.records.by_id["stage.one"].data["status"] == "cancelled"
    assert opened.records.by_id["task.one"].data["status"] == "cancelled"
    assert opened.records.by_id["task.two"].data["status"] == "cancelled"
    # Completed members and their results are untouched.
    assert opened.records.by_id["stage.two"].data["status"] == "completed"
    assert opened.records.by_id["task.three"].data["status"] == "completed"
    assert opened.records.by_id["result.one"].data["outcome"] == "passed"
    assert result_path.read_bytes() == result_bytes_before

    # The action object is durable in the local area.
    action = CancellationActionStore(local_store, context.state_root).get("cancel-cancel-e2e")
    assert action is not None
    assert action.status == "ready"
    assert action.expected_record_revisions == {
        "plan.one": 1,
        "stage.one": 1,
        "task.one": 1,
        "task.two": 1,
    }
    assert action.expected_head == git_head(context)


def test_cancel_plan_replays_idempotently_without_rewriting_the_action(
    tmp_path: Path,
) -> None:
    root, context, catalog, workspace, local_store = _cancellation_project(tmp_path)
    first = cancel_plan(
        context,
        catalog,
        local_store,
        workspace.workspace_id,  # type: ignore[union-attr]
        request_id="cancel-replay",
        plan_id="plan.one",
        expected_revision=1,
        expected_head=git_head(context),
    )
    store = CancellationActionStore(local_store, context.state_root)
    action_before = store.get(first.action_id)
    assert action_before is not None

    second = cancel_plan(
        context,
        catalog,
        local_store,
        workspace.workspace_id,  # type: ignore[union-attr]
        request_id="cancel-replay",
        plan_id="plan.one",
        expected_revision=1,
        expected_head=git_head(context),
    )

    assert second.transaction_id == first.transaction_id
    assert second.status == "ready"
    action_after = store.get(first.action_id)
    assert action_after is not None
    assert action_after.revision == action_before.revision  # not rewritten
    assert action_after.status == "ready"


def test_cancel_plan_expected_head_conflict_persists_nothing(tmp_path: Path) -> None:
    root, context, catalog, workspace, local_store = _cancellation_project(tmp_path)
    wrong_head = "0" * 40

    with pytest.raises(AsgsError) as caught:
        cancel_plan(
            context,
            catalog,
            local_store,
            workspace.workspace_id,  # type: ignore[union-attr]
            request_id="cancel-head-conflict",
            plan_id="plan.one",
            expected_revision=1,
            expected_head=wrong_head,
        )

    assert caught.value.code is ErrorCode.REVISION_CONFLICT
    assert not (context.state_root / "local" / "cancellations").exists()
    journals = context.state_root / "tmp" / "transactions"
    assert not journals.exists() or not list(journals.iterdir())


def test_cancel_plan_expected_revision_conflict_persists_nothing(tmp_path: Path) -> None:
    root, context, catalog, workspace, local_store = _cancellation_project(tmp_path)

    with pytest.raises(AsgsError) as caught:
        cancel_plan(
            context,
            catalog,
            local_store,
            workspace.workspace_id,  # type: ignore[union-attr]
            request_id="cancel-revision-conflict",
            plan_id="plan.one",
            expected_revision=99,
            expected_head=git_head(context),
        )

    assert caught.value.code is ErrorCode.REVISION_CONFLICT
    assert not (context.state_root / "local" / "cancellations").exists()


def test_prepare_cancellation_is_idempotent_for_one_request_id(tmp_path: Path) -> None:
    root, context, catalog, workspace, local_store = _cancellation_project(tmp_path)

    def prepare() -> CancellationAction:
        return prepare_cancellation(
            context,
            local_store,
            plan_id="plan.one",
            request_id="prepare-twice",
            expected_revision=1,
            expected_head=git_head(context),
        )

    first = prepare()
    second = prepare()

    assert first.action_id == second.action_id == "cancel-prepare-twice"
    assert first.revision == second.revision == 0
    store = CancellationActionStore(local_store, context.state_root)
    assert store.get("cancel-prepare-twice") == first


def test_prepare_cancellation_rejects_request_id_bound_to_another_plan(
    tmp_path: Path,
) -> None:
    root, context, catalog, workspace, local_store = _cancellation_project(tmp_path)
    prepare_cancellation(
        context,
        local_store,
        plan_id="plan.one",
        request_id="shared-request",
        expected_revision=1,
        expected_head=git_head(context),
    )

    with pytest.raises(AsgsError) as caught:
        prepare_cancellation(
            context,
            local_store,
            plan_id="plan.other",
            request_id="shared-request",
            expected_revision=1,
            expected_head=git_head(context),
        )

    assert caught.value.code is ErrorCode.REQUEST_ID_REUSED


# -- fence -------------------------------------------------------------------


def test_fence_blocks_start_commands_while_a_cancellation_is_pending(
    tmp_path: Path,
) -> None:
    root, context, catalog, workspace, local_store = _cancellation_project(
        tmp_path, plan_status="not_started", stage_status="planned", task_status="planned"
    )
    prepare_cancellation(
        context,
        local_store,
        plan_id="plan.one",
        request_id="fence-preparing",
        expected_revision=1,
        expected_head=git_head(context),
    )
    assert cancellation_fence_open(local_store, context.state_root, "plan.one") == (
        "cancel-fence-preparing"
    )

    from asgs.core_records.execution_service import execution_status_action

    for action, record_id in (
        ("start_plan", "plan.one"),
        ("start_stage", "stage.one"),
        ("start_task", "task.one"),
    ):
        with pytest.raises(AsgsError) as caught:
            execution_status_action(
                context,
                catalog,
                workspace.workspace_id,  # type: ignore[union-attr]
                request_id=f"fence-block-{action}",
                action=action,  # type: ignore[arg-type]
                record_id=record_id,
                expected_revision=1,
            )
        assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
        assert caught.value.details["reason"] == "cancellation_pending"
        assert caught.value.details["action_id"] == "cancel-fence-preparing"


def test_fence_blocks_resume_plan_while_a_cancellation_is_pending(tmp_path: Path) -> None:
    root, context, catalog, workspace, local_store = _cancellation_project(
        tmp_path, plan_status="paused", stage_status="planned", task_status="planned"
    )
    prepare_cancellation(
        context,
        local_store,
        plan_id="plan.one",
        request_id="fence-resume",
        expected_revision=1,
        expected_head=git_head(context),
    )

    from asgs.core_records.execution_service import execution_status_action

    with pytest.raises(AsgsError) as caught:
        execution_status_action(
            context,
            catalog,
            workspace.workspace_id,  # type: ignore[union-attr]
            request_id="fence-block-resume",
            action="resume_plan",
            record_id="plan.one",
            expected_revision=1,
        )

    assert caught.value.details["reason"] == "cancellation_pending"


def test_fence_releases_after_the_action_reaches_a_terminal_state(tmp_path: Path) -> None:
    root, context, catalog, workspace, local_store = _cancellation_project(tmp_path)
    prepare_cancellation(
        context,
        local_store,
        plan_id="plan.one",
        request_id="fence-terminal",
        expected_revision=1,
        expected_head=git_head(context),
    )
    assert cancellation_fence_open(local_store, context.state_root, "plan.one") is not None

    opened = AsgsApplication.open(root)
    reconcile_cancellation_actions(local_store, opened)
    # No transaction was ever committed for this request: the reconciler fails it.
    assert cancellation_fence_open(local_store, context.state_root, "plan.one") is None

    from asgs.core_records.execution_service import execution_status_action

    with pytest.raises(AsgsError) as caught:
        execution_status_action(
            context,
            catalog,
            workspace.workspace_id,  # type: ignore[union-attr]
            request_id="fence-release-start",
            action="start_stage",
            record_id="stage.one",
            expected_revision=1,
        )
    # The fence is gone; the failure is now the ordinary state transition error.
    assert caught.value.details.get("reason") != "cancellation_pending"


# -- reconciler --------------------------------------------------------------


def _transition_action(
    local_store: LocalStore,
    state_root: Path,
    action_id: str,
    status: str,
    *,
    failure_reason: str | None = None,
) -> None:
    store = CancellationActionStore(local_store, state_root)
    current = store.get(action_id)
    assert current is not None
    from dataclasses import replace

    store.put(
        replace(current, status=status, failure_reason=failure_reason),  # type: ignore[arg-type]
        expected_revision=current.revision,
    )


def test_reconciler_marks_prepared_with_committed_transaction_ready(tmp_path: Path) -> None:
    root, context, catalog, workspace, local_store = _cancellation_project(tmp_path)
    result = cancel_plan(
        context,
        catalog,
        local_store,
        workspace.workspace_id,  # type: ignore[union-attr]
        request_id="reconcile-committed",
        plan_id="plan.one",
        expected_revision=1,
        expected_head=git_head(context),
    )
    # Simulate a crash between the committed transaction and the action update.
    _transition_action(local_store, context.state_root, result.action_id, "prepared")

    opened = AsgsApplication.open(root)
    actions = reconcile_cancellation_actions(local_store, opened)

    assert {action.action_id: action.status for action in actions} == {result.action_id: "ready"}


def test_reconciler_fails_a_prepared_action_without_a_committed_transaction(
    tmp_path: Path,
) -> None:
    root, context, catalog, workspace, local_store = _cancellation_project(tmp_path)
    action = prepare_cancellation(
        context,
        local_store,
        plan_id="plan.one",
        request_id="reconcile-orphan",
        expected_revision=1,
        expected_head=git_head(context),
    )

    opened = AsgsApplication.open(root)
    actions = reconcile_cancellation_actions(local_store, opened)

    assert len(actions) == 1
    assert actions[0].action_id == action.action_id
    assert actions[0].status == "failed"
    assert actions[0].failure_reason == "no_committed_transaction"


def test_reconciler_completes_a_ready_action_with_no_runtime_targets(tmp_path: Path) -> None:
    root, context, catalog, workspace, local_store = _cancellation_project(tmp_path)
    action = prepare_cancellation(
        context,
        local_store,
        plan_id="plan.one",
        request_id="reconcile-ready",
        expected_revision=1,
        expected_head=git_head(context),
    )
    _transition_action(local_store, context.state_root, action.action_id, "ready")

    opened = AsgsApplication.open(root)
    actions = reconcile_cancellation_actions(local_store, opened)

    assert len(actions) == 1
    assert actions[0].action_id == action.action_id
    assert actions[0].status == "completed"


@pytest.mark.parametrize("status", ["running", "cleanup_pending"])
def test_reconciler_leaves_runtime_statuses_untouched(tmp_path: Path, status: str) -> None:
    root, context, catalog, workspace, local_store = _cancellation_project(tmp_path)
    action = prepare_cancellation(
        context,
        local_store,
        plan_id="plan.one",
        request_id=f"reconcile-{status}",
        expected_revision=1,
        expected_head=git_head(context),
    )
    _transition_action(local_store, context.state_root, action.action_id, status)

    opened = AsgsApplication.open(root)
    actions = reconcile_cancellation_actions(local_store, opened)

    assert actions == ()  # runtime statuses are left for the Runtime slice
    stored = CancellationActionStore(local_store, context.state_root).get(action.action_id)
    assert stored is not None
    assert stored.status == status


def test_reconciler_is_idempotent_over_terminal_actions(tmp_path: Path) -> None:
    root, context, catalog, workspace, local_store = _cancellation_project(tmp_path)
    action = prepare_cancellation(
        context,
        local_store,
        plan_id="plan.one",
        request_id="reconcile-terminal",
        expected_revision=1,
        expected_head=git_head(context),
    )
    _transition_action(
        local_store,
        context.state_root,
        action.action_id,
        "failed",
        failure_reason="no_committed_transaction",
    )

    opened = AsgsApplication.open(root)
    reconcile_cancellation_actions(local_store, opened)
    second = reconcile_cancellation_actions(local_store, opened)

    assert second == ()


# -- old path removal and CRUD boundaries ------------------------------------


def test_cancel_plan_is_no_longer_an_execution_status_action(tmp_path: Path) -> None:
    root, context, catalog, workspace, local_store = _cancellation_project(tmp_path)

    from asgs.core_records.execution_service import execution_status_action

    with pytest.raises(KeyError):
        execution_status_action(
            context,
            catalog,
            workspace.workspace_id,  # type: ignore[union-attr]
            request_id="old-cancel-path",
            action="cancel_plan",  # type: ignore[arg-type]
            record_id="plan.one",
            expected_revision=1,
        )


def test_cancel_stage_and_cancel_task_still_work_as_single_record_commands(
    tmp_path: Path,
) -> None:
    root, context, catalog, workspace, local_store = _cancellation_project(
        tmp_path, plan_status="not_started"
    )

    from asgs.core_records.execution_service import execution_status_action

    stage_result = execution_status_action(
        context,
        catalog,
        workspace.workspace_id,  # type: ignore[union-attr]
        request_id="cancel-stage-still-works",
        action="cancel_stage",
        record_id="stage.one",
        expected_revision=1,
    )
    assert stage_result.idempotent is False

    task_result = execution_status_action(
        context,
        catalog,
        workspace.workspace_id,  # type: ignore[union-attr]
        request_id="cancel-task-still-works",
        action="cancel_task",
        record_id="task.one",
        expected_revision=1,
    )
    assert task_result.idempotent is False

    opened = AsgsApplication.open(root)
    assert opened.records.by_id["stage.one"].data["status"] == "cancelled"
    assert opened.records.by_id["task.one"].data["status"] == "cancelled"


def test_generic_crud_updates_are_still_blocked_for_cancelled_records() -> None:
    from asgs.core_records.mutation_policy import validate_generic_mutation

    for record_type, field in (
        ("Plan", "execution_status"),
        ("PlanStage", "status"),
        ("Task", "status"),
    ):
        record_id = f"{record_type.lower()}.one"
        with pytest.raises(AsgsError) as caught:
            validate_generic_mutation(
                operation="update",
                record_id=record_id,
                record_type=record_type,
                before={"id": record_id, "type": record_type, field: "cancelled"},
                after={
                    "id": record_id,
                    "type": record_type,
                    field: "cancelled",
                    "summary": "Changed",
                },
                changed_fields=frozenset({"summary"}),
                explicit_embedded_removals=frozenset(),
                command_name=None,
            )
        assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


# -- real-process crash, recovery, reconcile, replay -------------------------


def _child_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(_SOURCE_ROOT)
    environment["PYTHONIOENCODING"] = "utf-8"
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONNOUSERSITE"] = "1"
    for name in (
        "PYTHONHOME",
        "PYTHONWARNINGS",
        "PYTHONINSPECT",
        "PYTHONSTARTUP",
        "COVERAGE_PROCESS_START",
        "COVERAGE_FILE",
    ):
        environment.pop(name, None)
    for name in tuple(environment):
        if name.startswith("COV_CORE_"):
            environment.pop(name)
    return environment


def _run_driver(
    action: str,
    repository: Path,
    request_path: Path,
    *,
    boundary: str | None = None,
) -> subprocess.CompletedProcess[str]:
    arguments = [
        sys.executable,
        "-B",
        "-X",
        "utf8",
        str(_DRIVER),
        action,
        "--repository",
        str(repository),
        "--request",
        str(request_path),
    ]
    if boundary is not None:
        arguments.extend(("--boundary", boundary))
    try:
        return subprocess.run(
            arguments,
            cwd=repository,
            env=_child_environment(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="strict",
            timeout=_PROCESS_TIMEOUT_SECONDS,
            check=False,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as error:
        pytest.fail(
            f"driver timed out: action={action}, boundary={boundary}\n"
            f"stdout:\n{error.stdout}\n"
            f"stderr:\n{error.stderr}"
        )


def _assert_returncode(
    completed: subprocess.CompletedProcess[str], expected: int, *, action: str, boundary: str | None
) -> None:
    assert completed.returncode == expected, (
        f"action={action}, boundary={boundary}, returncode={completed.returncode}\n"
        f"stdout:\n{completed.stdout}\n"
        f"stderr:\n{completed.stderr}"
    )


def _load_json_stdout(completed: subprocess.CompletedProcess[str]) -> dict[str, object]:
    loaded = json.loads(completed.stdout)
    assert type(loaded) is dict
    return loaded


@pytest.mark.parametrize(
    "boundary",
    (
        "after_prepared",
        "after_mutation",
        "after_targets_applied",
        "after_committed",
    ),
)
def test_cancellation_process_exit_recovers_reconciles_and_replays(
    tmp_path: Path, boundary: str
) -> None:
    root, context, catalog, workspace, local_store = _cancellation_project(tmp_path)
    request_id = f"cancellation-crash-{boundary}"
    request_document = {
        "workspace_id": str(workspace.workspace_id),
        "request_id": request_id,
        "plan_id": "plan.one",
        "expected_revision": 1,
        "expected_head": git_head(context),
    }
    request_path = tmp_path / "cancellation-request.json"
    request_path.write_text(
        json.dumps(request_document, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    crashed = _run_driver("crash", root, request_path, boundary=boundary)
    _assert_returncode(crashed, _PROCESS_EXIT, action="crash", boundary=boundary)

    recovered = _run_driver("recover", root, request_path)
    _assert_returncode(recovered, 0, action="recover", boundary=boundary)
    recovery_result = _load_json_stdout(recovered)
    assert recovery_result["quarantined_transactions"] == []

    reconciled = _run_driver("reconcile", root, request_path)
    _assert_returncode(reconciled, 0, action="reconcile", boundary=boundary)
    reconcile_result = _load_json_stdout(reconciled)
    actions = reconcile_result["actions"]
    assert type(actions) is list and len(actions) == 1
    assert actions[0]["action_id"] == f"cancel-{request_id}"
    assert actions[0]["status"] == "ready"
    assert actions[0]["failure_reason"] is None

    replayed = _run_driver("replay", root, request_path)
    _assert_returncode(replayed, 0, action="replay", boundary=boundary)
    replay_result = _load_json_stdout(replayed)
    assert replay_result["action"] == "replay"
    assert _MCP_ID.fullmatch(str(replay_result["transaction_id"]))
    assert replay_result["idempotent"] is True
    assert replay_result["action_id"] == f"cancel-{request_id}"
    assert replay_result["status"] == "ready"
    assert replay_result["cancelled_count"] == 4

    reconciled_again = _run_driver("reconcile", root, request_path)
    _assert_returncode(reconciled_again, 0, action="reconcile", boundary=boundary)
    reconcile_again = _load_json_stdout(reconciled_again)
    actions_again = reconcile_again["actions"]
    assert type(actions_again) is list and len(actions_again) == 1
    assert actions_again[0]["status"] == "completed"

    opened = AsgsApplication.open(root)
    assert opened.records.by_id["plan.one"].data["execution_status"] == "cancelled"
    assert opened.records.by_id["stage.one"].data["status"] == "cancelled"
    assert opened.records.by_id["task.one"].data["status"] == "cancelled"
    assert opened.records.by_id["stage.two"].data["status"] == "completed"
    assert opened.records.by_id["task.three"].data["status"] == "completed"


def test_contract_crud_update_cannot_forge_a_cancellation_transition(
    tmp_path: Path,
) -> None:
    """A generic update must not be able to claim the cancel_plan command name."""
    from asgs.core_records.mutation_policy import validate_generic_mutation

    with pytest.raises(AsgsError) as caught:
        validate_generic_mutation(
            operation="update",
            record_id="plan.one",
            record_type="Plan",
            before={"id": "plan.one", "type": "Plan", "execution_status": "active"},
            after={"id": "plan.one", "type": "Plan", "execution_status": "cancelled"},
            changed_fields=frozenset({"execution_status"}),
            explicit_embedded_removals=frozenset(),
            command_name=None,
        )
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["required_command"] == "plan_lifecycle_command"

    # The final-state validator refuses a lone Plan update that leaves members.
    records = _plan_graph()
    lone = RecordBundleCommand(
        workspace_id=_WORKSPACE_ID,
        request_id="lone-plan-cancel",
        command_name="cancel_plan",
        commands=(
            UpdateRecordCommand(
                workspace_id=_WORKSPACE_ID,
                request_id="lone-plan-cancel",
                record_type="Plan",
                record_id="plan.one",
                expected_revision=1,
                operations=(SetOperation(field="execution_status", value="cancelled"),),
            ),
        ),
    )
    with pytest.raises(AsgsError) as caught:
        plan_record_bundle(_opened(tmp_path, *records), lone)
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
