"""Approval gating for plan activation and deletion (Phase 2 follow-up Task 3).

``start_plan`` / ``resume_plan`` run a lock-held preflight (spec §9.2 step 2
and line 1094): every referenced Requirement must be ``active`` and the Plan
Approval plus every Requirement Approval must exist, be ``approved`` and not
``stale``.  Only the approval gate lives here — reference integrity, DAG
legality and binding readiness (§9.2 steps 3-7) are outside this slice.

Plan/Stage deletion is blocked while the Plan carries a current local Approval
in any state (``approval_in_plan``); the requirement-level approval never
blocks deletion because the Requirement record itself is not removed.  The
tests drive the real bundle writer, the workspace write lock and the local
approval store against a committed strict-core project.
"""

from __future__ import annotations

from collections.abc import Mapping
from importlib.resources import files
from pathlib import Path
import subprocess
from uuid import UUID

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.application import AsgsApplication
from asgs.approval.models import ApprovalView
from asgs.approval.service import (
    resubmit_stale_approval,
    set_approval_pending,
    set_approval_state,
)
from asgs.core_records.execution_service import ExecutionStatusAction, execution_status_action
from asgs.errors import AsgsError, ErrorCode
from asgs.local_store.store import LocalStore
from asgs.plans.commands import (
    AddPlanStageCommand,
    DeletePlanStageCommand,
    DeletePlanWithStagesCommand,
    PlanStageDraft,
    PlanStageRevision,
)
from asgs.plans.service import add_plan_stage, delete_plan_stage, delete_plan_with_stages
from asgs.project import ProjectContext, load_project_context
from asgs.workspaces import WorkspaceCatalog
from tests.conftest import create_git_project


_TXN = "mcp-" + "a" * 64
_GATED_PLAN_ID = "plan.one"
_GATED_REQUIREMENT_ID = "requirement.one"


def _git(root: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments],
        cwd=root,
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="strict",
        text=True,
    ).stdout.strip()


def _strict_project(tmp_path: Path, name: str = "project") -> Path:
    """A committed ASGS project with the strict core registry installed."""
    root = create_git_project(tmp_path, name, project_name="approval-gating")
    manifest_path = root / ".asgs.yaml"
    manifest_path.write_text(
        manifest_path.read_text(encoding="utf-8").replace(
            "registry_revision: 1", "registry_revision: 2"
        ),
        encoding="utf-8",
        newline="",
    )
    package = files("asgs.templates.core_registry")
    registry_root = root / ".agent-state" / "registry"
    registry_root.mkdir(parents=True)
    for name_ in ("field-types.yaml", "fields.yaml"):
        (registry_root / name_).write_bytes(package.joinpath(name_).read_bytes())
    _git(root, "add", ".")
    _git(root, "commit", "-m", "install strict core registry")
    return root


def _requirement_fields(*, lifecycle_status: str = "active") -> dict[str, object]:
    return {
        "summary": "Gate plan activation on approvals",
        "description": "A plan may only start when its approvals are fresh.",
        "request_type": "new_feature",
        "request_details": {
            "request_type": "new_feature",
            "desired_behavior": "Reject unapproved plan starts.",
            "affected_users": ["maintainers"],
        },
        "user_stories": [
            {
                "story_id": "story.gating",
                "actor": "maintainer",
                "situation": "starting a plan",
                "action": "submits the start",
                "expected_result": "unapproved plans are rejected",
            }
        ],
        "acceptance_criteria": [
            {
                "criterion_id": "criterion.gating",
                "description": "Plan activation requires fresh approvals.",
                "verification_method": "module_test",
                "required_evidence_kinds": ["assertion_report"],
            }
        ],
        "must_not_happen": [],
        "must_not_change": [],
        "lifecycle_status": lifecycle_status,
    }


def _plan_fields(requirement_ids: tuple[str, ...]) -> dict[str, object]:
    return {
        "summary": "Approval-gated Plan",
        "description": "A plan whose activation is gated on approvals.",
        "requirement_ids": list(requirement_ids),
        "included_components": [],
        "included_paths": ["src/**"],
        "included_behaviors": [],
        "excluded_components": [],
        "excluded_paths": [],
        "excluded_behaviors": [],
        "execution_status": "not_started",
    }


def _stage_fields(plan_id: str, *, ordinal: int, summary: str) -> dict[str, object]:
    return {
        "plan_id": plan_id,
        "ordinal": ordinal,
        "summary": summary,
        "description": "A stage of the gated plan.",
        "status": "planned",
        "depends_on_stage_ids": [],
        "entry_conditions": [],
        "expected_results": [],
        "completion_conditions": ["The focused tests pass."],
    }


def _task_fields(
    stage_id: str,
    *,
    summary: str,
    status: str = "planned",
    satisfies_criterion_ids: tuple[str, ...] = (),
) -> dict[str, object]:
    fields: dict[str, object] = {
        "stage_id": stage_id,
        "summary": summary,
        "description": "A task of the gated plan.",
        "status": status,
        "completion_requirement": "required",
        "planned_changes": [
            {
                "operation": "modify",
                "target_paths": ["src/gated.py"],
                "expected_after": "The gating works.",
            }
        ],
        "completion_conditions": ["The focused tests pass."],
    }
    if satisfies_criterion_ids:
        fields["satisfies_criterion_ids"] = list(satisfies_criterion_ids)
    return fields


def _module_test_case_fields(*, verifies_criterion_ids: tuple[str, ...]) -> dict[str, object]:
    return {
        "summary": "Coverage case",
        "purpose": "Verify the gated criteria.",
        "definition_status": "active",
        "verifies_criterion_ids": list(verifies_criterion_ids),
        "required_platforms": ["windows"],
        "required_evidence_kinds": ["assertion_report"],
        "target_module_id": "asgs.gating",
        "inputs": ["a covered criterion"],
        "expected_outputs": ["a passing focused test"],
        "setup": ["seed the fixture"],
        "fixtures": ["tests/fixtures/gating.yaml"],
        "assertions": ["the focused test passes"],
        "cleanup": ["remove artifacts"],
    }


def _add_criterion_coverage(context: ProjectContext) -> None:
    """Give the gated plan one Task and one active TestCase covering its criterion.

    Plan approval requires every active-requirement criterion to be assigned
    to a Task (``satisfies_criterion_ids``) and pointed at by an active
    TestCase (``verifies_criterion_ids``, spec §10.3 line 1210).
    """
    criterion = f"{_GATED_REQUIREMENT_ID}#criterion.gating"
    _write_record(
        context.root,
        "Task",
        "task.coverage",
        _task_fields(
            "stage.one",
            summary="Cover the gated criterion",
            satisfies_criterion_ids=(criterion,),
        ),
        revision=1,
    )
    _write_record(
        context.root,
        "ModuleTestCase",
        "case.coverage",
        _module_test_case_fields(verifies_criterion_ids=(criterion,)),
        revision=1,
    )


def _write_record(
    root: Path, record_type: str, record_id: str, fields: dict[str, object], *, revision: int
) -> None:
    directories = {
        "Requirement": "requirements",
        "Plan": "plans",
        "Task": "tasks",
        "ModuleTestCase": "module_test_cases",
    }
    if record_type == "PlanStage":
        directory = f"plan_stages/plan--{fields['plan_id']}"
    else:
        directory = directories[record_type]
    path = root / ".agent-state" / "records" / directory / f"{record_id}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "id": record_id,
        "type": record_type,
        **fields,
        "_meta": {
            "schema_version": f"asgs-record/{record_type}/v1",
            "revision": revision,
            "last_transaction": _TXN,
        },
    }
    path.write_text(yaml.safe_dump(document, sort_keys=True), encoding="utf-8")


def _gated_project(
    tmp_path: Path,
) -> tuple[Path, ProjectContext, WorkspaceCatalog, UUID]:
    """A strict-core project with one Requirement, one Plan and two Stages."""
    root = _strict_project(tmp_path)
    _write_record(
        root,
        "Requirement",
        _GATED_REQUIREMENT_ID,
        _requirement_fields(),
        revision=1,
    )
    _write_record(
        root,
        "Plan",
        _GATED_PLAN_ID,
        _plan_fields((_GATED_REQUIREMENT_ID,)),
        revision=1,
    )
    _write_record(
        root,
        "PlanStage",
        "stage.one",
        _stage_fields(_GATED_PLAN_ID, ordinal=1, summary="First stage"),
        revision=1,
    )
    _write_record(
        root,
        "PlanStage",
        "stage.two",
        _stage_fields(_GATED_PLAN_ID, ordinal=2, summary="Second stage"),
        revision=1,
    )
    context = load_project_context(root)
    catalog = WorkspaceCatalog(tmp_path / "catalog" / "workspaces.yaml")
    workspace = catalog.attach(root)
    return root, context, catalog, workspace.workspace_id


def _approve_all(
    context: ProjectContext,
    local_store: LocalStore,
    plan_id: str,
    requirement_ids: tuple[str, ...],
) -> ApprovalView:
    """Approve every requirement and the plan itself; return the plan view.

    The plan approval is gated on criterion coverage (spec §10.3 line 1210),
    so the gated plan gets its Task / active TestCase coverage first.
    """
    _add_criterion_coverage(context)
    for requirement_id in requirement_ids:
        pending = set_approval_pending(
            context, local_store, subject_type="requirement", subject_id=requirement_id
        )
        set_approval_state(
            context,
            local_store,
            subject_type="requirement",
            subject_id=requirement_id,
            expected_revision=pending.revision,
            state="approved",
        )
    pending = set_approval_pending(context, local_store, subject_type="plan", subject_id=plan_id)
    return set_approval_state(
        context,
        local_store,
        subject_type="plan",
        subject_id=plan_id,
        expected_revision=pending.revision,
        state="approved",
    )


def _start_plan(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    plan_id: str,
    *,
    expected_revision: int = 1,
) -> object:
    return execution_status_action(
        context,
        catalog,
        workspace_id,
        request_id="start-gated-plan",
        action="start_plan",
        record_id=plan_id,
        expected_revision=expected_revision,
    )


def _execution(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    action: ExecutionStatusAction,
    record_id: str,
    expected_revision: int,
    reason: str | None = None,
    request_id: str | None = None,
) -> object:
    return execution_status_action(
        context,
        catalog,
        workspace_id,
        request_id=request_id or f"exec-{action}-{record_id}",
        action=action,
        record_id=record_id,
        expected_revision=expected_revision,
        reason=reason,
    )


def _assert_rejection(
    caught: pytest.ExceptionInfo[AsgsError],
    *,
    code: ErrorCode,
    reason: str,
    **details: object,
) -> None:
    assert caught.value.code is code
    assert caught.value.details["reason"] == reason
    for key, value in details.items():
        assert caught.value.details[key] == value


def _assert_blocker_present(details: object, *, record_id: str, reason: str) -> None:
    references = details.get("references")
    assert isinstance(references, list)
    assert any(
        isinstance(item, Mapping)
        and item.get("record_id") == record_id
        and item.get("reason") == reason
        for item in references
    )


# -- start_plan gating ------------------------------------------------------


def test_start_plan_rejects_missing_plan_approval(tmp_path: Path) -> None:
    root, context, catalog, workspace_id = _gated_project(tmp_path)
    local_store = LocalStore(context.state_root)
    pending = set_approval_pending(
        context, local_store, subject_type="requirement", subject_id=_GATED_REQUIREMENT_ID
    )
    set_approval_state(
        context,
        local_store,
        subject_type="requirement",
        subject_id=_GATED_REQUIREMENT_ID,
        expected_revision=pending.revision,
        state="approved",
    )

    with pytest.raises(AsgsError) as caught:
        _start_plan(context, catalog, workspace_id, _GATED_PLAN_ID)

    _assert_rejection(
        caught,
        code=ErrorCode.REFERENCE_VIOLATION,
        reason="approval_missing",
        subject_type="plan",
        subject_id=_GATED_PLAN_ID,
    )
    # The gate is read-only: no state change was written.
    opened = AsgsApplication.open(root)
    assert opened.records.by_id[_GATED_PLAN_ID].data["execution_status"] == "not_started"


def test_start_plan_rejects_missing_requirement_approval(tmp_path: Path) -> None:
    root, context, catalog, workspace_id = _gated_project(tmp_path)
    local_store = LocalStore(context.state_root)
    _add_criterion_coverage(context)
    pending = set_approval_pending(
        context, local_store, subject_type="plan", subject_id=_GATED_PLAN_ID
    )
    set_approval_state(
        context,
        local_store,
        subject_type="plan",
        subject_id=_GATED_PLAN_ID,
        expected_revision=pending.revision,
        state="approved",
    )

    with pytest.raises(AsgsError) as caught:
        _start_plan(context, catalog, workspace_id, _GATED_PLAN_ID)

    _assert_rejection(
        caught,
        code=ErrorCode.REFERENCE_VIOLATION,
        reason="approval_missing",
        subject_type="requirement",
        subject_id=_GATED_REQUIREMENT_ID,
    )


def test_start_plan_passes_with_fresh_approved_approvals(tmp_path: Path) -> None:
    root, context, catalog, workspace_id = _gated_project(tmp_path)
    local_store = LocalStore(context.state_root)
    _approve_all(context, local_store, _GATED_PLAN_ID, (_GATED_REQUIREMENT_ID,))

    result = _start_plan(context, catalog, workspace_id, _GATED_PLAN_ID)

    assert result.idempotent is False
    opened = AsgsApplication.open(root)
    assert opened.records.by_id[_GATED_PLAN_ID].data["execution_status"] == "active"


def test_start_plan_rejects_inactive_requirement(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(
        root,
        "Requirement",
        _GATED_REQUIREMENT_ID,
        _requirement_fields(lifecycle_status="retired"),
        revision=1,
    )
    _write_record(root, "Plan", _GATED_PLAN_ID, _plan_fields((_GATED_REQUIREMENT_ID,)), revision=1)
    _write_record(
        root,
        "PlanStage",
        "stage.one",
        _stage_fields(_GATED_PLAN_ID, ordinal=1, summary="First stage"),
        revision=1,
    )
    context = load_project_context(root)
    catalog = WorkspaceCatalog(tmp_path / "catalog" / "workspaces.yaml")
    workspace = catalog.attach(root)

    with pytest.raises(AsgsError) as caught:
        _start_plan(context, catalog, workspace.workspace_id, _GATED_PLAN_ID)

    _assert_rejection(
        caught,
        code=ErrorCode.INVALID_STATE_TRANSITION,
        reason="requirement_inactive",
        requirement_id=_GATED_REQUIREMENT_ID,
        lifecycle_status="retired",
    )


def test_start_plan_rejects_stale_plan_approval_until_resubmit(tmp_path: Path) -> None:
    root, context, catalog, workspace_id = _gated_project(tmp_path)
    local_store = LocalStore(context.state_root)
    plan_approved = _approve_all(context, local_store, _GATED_PLAN_ID, (_GATED_REQUIREMENT_ID,))
    add_plan_stage(
        context,
        catalog,
        AddPlanStageCommand(
            workspace_id=workspace_id,
            request_id="add-stage-after-approval",
            plan_id=_GATED_PLAN_ID,
            stage=PlanStageDraft(
                stage_id="stage.three",
                ordinal=3,
                summary="Third stage",
                description="Added after approval.",
                depends_on_stage_ids=(),
                entry_conditions=(),
                expected_results=(),
                completion_conditions=("The focused tests pass.",),
            ),
        ),
    )

    with pytest.raises(AsgsError) as caught:
        _start_plan(context, catalog, workspace_id, _GATED_PLAN_ID)
    _assert_rejection(
        caught,
        code=ErrorCode.REFERENCE_VIOLATION,
        reason="approval_stale",
        subject_type="plan",
        subject_id=_GATED_PLAN_ID,
    )

    refreshed = resubmit_stale_approval(
        context,
        local_store,
        subject_type="plan",
        subject_id=_GATED_PLAN_ID,
        expected_revision=plan_approved.revision,
    )
    assert refreshed.state == "pending"
    assert refreshed.stale is False
    set_approval_state(
        context,
        local_store,
        subject_type="plan",
        subject_id=_GATED_PLAN_ID,
        expected_revision=refreshed.revision,
        state="approved",
    )

    result = _start_plan(context, catalog, workspace_id, _GATED_PLAN_ID)
    assert result.idempotent is False
    opened = AsgsApplication.open(root)
    assert opened.records.by_id[_GATED_PLAN_ID].data["execution_status"] == "active"


def test_start_plan_rejects_withdrawn_plan_approval(tmp_path: Path) -> None:
    root, context, catalog, workspace_id = _gated_project(tmp_path)
    local_store = LocalStore(context.state_root)
    plan_approved = _approve_all(context, local_store, _GATED_PLAN_ID, (_GATED_REQUIREMENT_ID,))
    set_approval_state(
        context,
        local_store,
        subject_type="plan",
        subject_id=_GATED_PLAN_ID,
        expected_revision=plan_approved.revision,
        state="withdrawn",
    )

    with pytest.raises(AsgsError) as caught:
        _start_plan(context, catalog, workspace_id, _GATED_PLAN_ID)

    _assert_rejection(
        caught,
        code=ErrorCode.INVALID_STATE_TRANSITION,
        reason="approval_not_approved",
        subject_type="plan",
        subject_id=_GATED_PLAN_ID,
        state="withdrawn",
    )


# -- resume_plan gating -----------------------------------------------------


def test_resume_plan_passes_with_valid_approvals(tmp_path: Path) -> None:
    root, context, catalog, workspace_id = _gated_project(tmp_path)
    local_store = LocalStore(context.state_root)
    _approve_all(context, local_store, _GATED_PLAN_ID, (_GATED_REQUIREMENT_ID,))
    _start_plan(context, catalog, workspace_id, _GATED_PLAN_ID)
    _execution(
        context,
        catalog,
        workspace_id,
        action="pause_plan",
        record_id=_GATED_PLAN_ID,
        expected_revision=2,
    )

    result = _execution(
        context,
        catalog,
        workspace_id,
        action="resume_plan",
        record_id=_GATED_PLAN_ID,
        expected_revision=3,
    )

    assert result.idempotent is False
    opened = AsgsApplication.open(root)
    assert opened.records.by_id[_GATED_PLAN_ID].data["execution_status"] == "active"


def test_resume_plan_rejects_stale_plan_approval(tmp_path: Path) -> None:
    root, context, catalog, workspace_id = _gated_project(tmp_path)
    local_store = LocalStore(context.state_root)
    _approve_all(context, local_store, _GATED_PLAN_ID, (_GATED_REQUIREMENT_ID,))
    _start_plan(context, catalog, workspace_id, _GATED_PLAN_ID)
    _execution(
        context,
        catalog,
        workspace_id,
        action="pause_plan",
        record_id=_GATED_PLAN_ID,
        expected_revision=2,
    )
    # A structural change to the paused Plan invalidates the aggregate digest.
    opened = AsgsApplication.open(root)
    plan_data = dict(opened.records.by_id[_GATED_PLAN_ID].data)
    plan_data["summary"] = "Revised while paused"
    _write_record(root, "Plan", _GATED_PLAN_ID, plan_data, revision=3)

    with pytest.raises(AsgsError) as caught:
        _execution(
            context,
            catalog,
            workspace_id,
            action="resume_plan",
            record_id=_GATED_PLAN_ID,
            expected_revision=3,
        )

    _assert_rejection(
        caught,
        code=ErrorCode.REFERENCE_VIOLATION,
        reason="approval_stale",
        subject_type="plan",
        subject_id=_GATED_PLAN_ID,
    )


def test_resume_plan_rejects_withdrawn_approval(tmp_path: Path) -> None:
    root, context, catalog, workspace_id = _gated_project(tmp_path)
    local_store = LocalStore(context.state_root)
    plan_approved = _approve_all(context, local_store, _GATED_PLAN_ID, (_GATED_REQUIREMENT_ID,))
    _start_plan(context, catalog, workspace_id, _GATED_PLAN_ID)
    _execution(
        context,
        catalog,
        workspace_id,
        action="pause_plan",
        record_id=_GATED_PLAN_ID,
        expected_revision=2,
    )
    set_approval_state(
        context,
        local_store,
        subject_type="plan",
        subject_id=_GATED_PLAN_ID,
        expected_revision=plan_approved.revision,
        state="withdrawn",
    )

    with pytest.raises(AsgsError) as caught:
        _execution(
            context,
            catalog,
            workspace_id,
            action="resume_plan",
            record_id=_GATED_PLAN_ID,
            expected_revision=3,
        )

    _assert_rejection(
        caught,
        code=ErrorCode.INVALID_STATE_TRANSITION,
        reason="approval_not_approved",
        subject_type="plan",
        subject_id=_GATED_PLAN_ID,
        state="withdrawn",
    )


# -- non-gated actions stay ungated ----------------------------------------


def test_non_gated_execution_actions_are_not_blocked_without_approvals(
    tmp_path: Path,
) -> None:
    root = _strict_project(tmp_path)
    _write_record(
        root,
        "Requirement",
        _GATED_REQUIREMENT_ID,
        _requirement_fields(),
        revision=1,
    )
    _write_record(root, "Plan", _GATED_PLAN_ID, _plan_fields((_GATED_REQUIREMENT_ID,)), revision=1)
    _write_record(
        root,
        "PlanStage",
        "stage.one",
        _stage_fields(_GATED_PLAN_ID, ordinal=1, summary="First stage"),
        revision=1,
    )
    _write_record(
        root,
        "Task",
        "task.one",
        _task_fields("stage.one", summary="Drive the gated plan"),
        revision=1,
    )
    _write_record(
        root,
        "Task",
        "task.two",
        _task_fields("stage.one", summary="Completed task", status="completed"),
        revision=1,
    )
    context = load_project_context(root)
    catalog = WorkspaceCatalog(tmp_path / "catalog" / "workspaces.yaml")
    workspace = catalog.attach(root)
    workspace_id = workspace.workspace_id

    _execution(
        context,
        catalog,
        workspace_id,
        action="start_stage",
        record_id="stage.one",
        expected_revision=1,
    )
    _execution(
        context,
        catalog,
        workspace_id,
        action="start_task",
        record_id="task.one",
        expected_revision=1,
    )
    _execution(
        context,
        catalog,
        workspace_id,
        action="pause_task",
        record_id="task.one",
        expected_revision=2,
    )
    _execution(
        context,
        catalog,
        workspace_id,
        action="resume_task",
        record_id="task.one",
        expected_revision=3,
    )
    _execution(
        context,
        catalog,
        workspace_id,
        action="block_task",
        record_id="task.one",
        expected_revision=4,
        reason="Blocked by the reviewer.",
    )
    _execution(
        context,
        catalog,
        workspace_id,
        action="rework_task",
        record_id="task.two",
        expected_revision=1,
        reason="The focused test is flaky.",
    )
    # cancel_plan moved to the cancellation bundle in the follow-up slice and
    # is no longer an execution-status action; complete_* routes through
    # completion_service and never touches this gate by construction.
    with pytest.raises(KeyError):
        _execution(
            context,
            catalog,
            workspace_id,
            action="cancel_plan",
            record_id=_GATED_PLAN_ID,
            expected_revision=1,
        )


# -- deletion blocking ------------------------------------------------------


def _delete_plan_command(
    workspace_id: UUID, *, request_id: str, plan_id: str = _GATED_PLAN_ID
) -> DeletePlanWithStagesCommand:
    return DeletePlanWithStagesCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        plan_id=plan_id,
        expected_revision=1,
        stage_revisions=(
            PlanStageRevision(stage_id="stage.one", expected_revision=1),
            PlanStageRevision(stage_id="stage.two", expected_revision=1),
        ),
    )


def test_delete_plan_with_stages_blocked_by_pending_plan_approval(tmp_path: Path) -> None:
    root, context, catalog, workspace_id = _gated_project(tmp_path)
    local_store = LocalStore(context.state_root)
    set_approval_pending(context, local_store, subject_type="plan", subject_id=_GATED_PLAN_ID)

    with pytest.raises(AsgsError) as caught:
        delete_plan_with_stages(
            context, catalog, _delete_plan_command(workspace_id, request_id="delete-gated")
        )

    assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
    _assert_blocker_present(
        caught.value.details, record_id=f"plan:{_GATED_PLAN_ID}", reason="approval_in_plan"
    )
    opened = AsgsApplication.open(root)
    assert _GATED_PLAN_ID in opened.records.by_id


def test_delete_plan_with_stages_blocked_by_approved_plan_approval(tmp_path: Path) -> None:
    root, context, catalog, workspace_id = _gated_project(tmp_path)
    local_store = LocalStore(context.state_root)
    _approve_all(context, local_store, _GATED_PLAN_ID, (_GATED_REQUIREMENT_ID,))

    with pytest.raises(AsgsError) as caught:
        delete_plan_with_stages(
            context, catalog, _delete_plan_command(workspace_id, request_id="delete-gated")
        )

    assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
    _assert_blocker_present(
        caught.value.details, record_id=f"plan:{_GATED_PLAN_ID}", reason="approval_in_plan"
    )


def test_delete_plan_with_stages_not_blocked_by_requirement_approval(tmp_path: Path) -> None:
    """A Requirement Approval binds a record the deletion never removes."""
    root, context, catalog, workspace_id = _gated_project(tmp_path)
    local_store = LocalStore(context.state_root)
    set_approval_pending(
        context, local_store, subject_type="requirement", subject_id=_GATED_REQUIREMENT_ID
    )

    result = delete_plan_with_stages(
        context, catalog, _delete_plan_command(workspace_id, request_id="delete-gated")
    )

    assert result.idempotent is False
    opened = AsgsApplication.open(root)
    assert _GATED_PLAN_ID not in opened.records.by_id
    assert _GATED_REQUIREMENT_ID in opened.records.by_id


def test_delete_plan_with_stages_without_approval_succeeds(tmp_path: Path) -> None:
    root, context, catalog, workspace_id = _gated_project(tmp_path)

    result = delete_plan_with_stages(
        context, catalog, _delete_plan_command(workspace_id, request_id="delete-gated")
    )

    assert result.idempotent is False
    opened = AsgsApplication.open(root)
    assert _GATED_PLAN_ID not in opened.records.by_id
    assert "stage.one" not in opened.records.by_id
    assert "stage.two" not in opened.records.by_id
    assert _GATED_REQUIREMENT_ID in opened.records.by_id


def test_delete_plan_stage_blocked_by_current_plan_approval(tmp_path: Path) -> None:
    root, context, catalog, workspace_id = _gated_project(tmp_path)
    local_store = LocalStore(context.state_root)
    set_approval_pending(context, local_store, subject_type="plan", subject_id=_GATED_PLAN_ID)

    command = DeletePlanStageCommand(
        workspace_id=workspace_id,
        request_id="delete-stage-gated",
        plan_id=_GATED_PLAN_ID,
        stage_id="stage.one",
        expected_revision=1,
    )
    with pytest.raises(AsgsError) as caught:
        delete_plan_stage(context, catalog, command)

    assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
    _assert_blocker_present(
        caught.value.details, record_id=f"plan:{_GATED_PLAN_ID}", reason="approval_in_plan"
    )
    opened = AsgsApplication.open(root)
    assert "stage.one" in opened.records.by_id


def test_delete_plan_stage_without_approval_succeeds(tmp_path: Path) -> None:
    root, context, catalog, workspace_id = _gated_project(tmp_path)

    command = DeletePlanStageCommand(
        workspace_id=workspace_id,
        request_id="delete-stage",
        plan_id=_GATED_PLAN_ID,
        stage_id="stage.one",
        expected_revision=1,
    )
    result = delete_plan_stage(context, catalog, command)

    assert result.idempotent is False
    opened = AsgsApplication.open(root)
    assert "stage.one" not in opened.records.by_id
    assert "stage.two" in opened.records.by_id
    assert _GATED_PLAN_ID in opened.records.by_id


# -- recovery activation approval recheck (spec line 1099) ------------------


def _block_stage(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    expected_revision: int,
) -> object:
    return _execution(
        context,
        catalog,
        workspace_id,
        action="block_stage",
        record_id="stage.one",
        expected_revision=expected_revision,
        reason="Infrastructure outage.",
    )


def test_recovery_start_stage_rejected_without_plan_approval(tmp_path: Path) -> None:
    """Recovery from blocked rechecks the parent Plan Approval; planned starts do not."""
    root, context, catalog, workspace_id = _gated_project(tmp_path)
    _execution(
        context,
        catalog,
        workspace_id,
        action="start_stage",
        record_id="stage.one",
        expected_revision=1,
    )
    _block_stage(context, catalog, workspace_id, expected_revision=2)

    with pytest.raises(AsgsError) as caught:
        _execution(
            context,
            catalog,
            workspace_id,
            action="start_stage",
            record_id="stage.one",
            expected_revision=3,
            request_id="recover-stage-without-approval",
        )

    _assert_rejection(
        caught,
        code=ErrorCode.REFERENCE_VIOLATION,
        reason="approval_missing",
        subject_type="plan",
        subject_id=_GATED_PLAN_ID,
        plan_id=_GATED_PLAN_ID,
        action="start_stage",
    )
    opened = AsgsApplication.open(root)
    assert opened.records.by_id["stage.one"].data["status"] == "blocked"


def test_recovery_start_task_rejected_by_withdrawn_plan_approval(tmp_path: Path) -> None:
    root, context, catalog, workspace_id = _gated_project(tmp_path)
    _write_record(
        root,
        "Task",
        "task.one",
        _task_fields("stage.one", summary="Recover this task", status="completed"),
        revision=1,
    )
    local_store = LocalStore(context.state_root)
    plan_approved = _approve_all(context, local_store, _GATED_PLAN_ID, (_GATED_REQUIREMENT_ID,))
    _execution(
        context,
        catalog,
        workspace_id,
        action="rework_task",
        record_id="task.one",
        expected_revision=1,
        reason="The focused test is flaky.",
    )
    set_approval_state(
        context,
        local_store,
        subject_type="plan",
        subject_id=_GATED_PLAN_ID,
        expected_revision=plan_approved.revision,
        state="withdrawn",
    )

    with pytest.raises(AsgsError) as caught:
        _execution(
            context,
            catalog,
            workspace_id,
            action="start_task",
            record_id="task.one",
            expected_revision=2,
        )

    _assert_rejection(
        caught,
        code=ErrorCode.INVALID_STATE_TRANSITION,
        reason="approval_not_approved",
        subject_type="plan",
        subject_id=_GATED_PLAN_ID,
        plan_id=_GATED_PLAN_ID,
        action="start_task",
        state="withdrawn",
    )


def test_recovery_start_stage_rejected_by_stale_plan_approval_until_resubmit(
    tmp_path: Path,
) -> None:
    root, context, catalog, workspace_id = _gated_project(tmp_path)
    local_store = LocalStore(context.state_root)
    plan_approved = _approve_all(context, local_store, _GATED_PLAN_ID, (_GATED_REQUIREMENT_ID,))
    _start_plan(context, catalog, workspace_id, _GATED_PLAN_ID)
    _execution(
        context,
        catalog,
        workspace_id,
        action="start_stage",
        record_id="stage.one",
        expected_revision=1,
    )
    _block_stage(context, catalog, workspace_id, expected_revision=2)
    # A structural change to the Plan invalidates the aggregate digest.
    opened = AsgsApplication.open(root)
    plan_data = dict(opened.records.by_id[_GATED_PLAN_ID].data)
    plan_data["summary"] = "Revised while a stage is blocked"
    _write_record(root, "Plan", _GATED_PLAN_ID, plan_data, revision=3)

    with pytest.raises(AsgsError) as caught:
        _execution(
            context,
            catalog,
            workspace_id,
            action="start_stage",
            record_id="stage.one",
            expected_revision=3,
            request_id="recover-stage-stale",
        )
    _assert_rejection(
        caught,
        code=ErrorCode.REFERENCE_VIOLATION,
        reason="approval_stale",
        subject_type="plan",
        subject_id=_GATED_PLAN_ID,
        plan_id=_GATED_PLAN_ID,
        action="start_stage",
    )

    refreshed = resubmit_stale_approval(
        context,
        local_store,
        subject_type="plan",
        subject_id=_GATED_PLAN_ID,
        expected_revision=plan_approved.revision,
    )
    assert refreshed.state == "pending"
    assert refreshed.stale is False
    set_approval_state(
        context,
        local_store,
        subject_type="plan",
        subject_id=_GATED_PLAN_ID,
        expected_revision=refreshed.revision,
        state="approved",
    )

    result = _execution(
        context,
        catalog,
        workspace_id,
        action="start_stage",
        record_id="stage.one",
        expected_revision=3,
        request_id="recover-stage-after-resubmit",
    )
    assert result.idempotent is False
    opened = AsgsApplication.open(root)
    stage = opened.records.by_id["stage.one"].data
    assert stage["status"] == "active"
    assert stage.get("blocked_reason") is None


def test_planned_start_stage_and_start_task_stay_ungated(tmp_path: Path) -> None:
    """Ordinary planned → active keeps the current contract: no approval needed."""
    root, context, catalog, workspace_id = _gated_project(tmp_path)
    _write_record(
        root,
        "Task",
        "task.one",
        _task_fields("stage.one", summary="Ungated start"),
        revision=1,
    )

    result = _execution(
        context,
        catalog,
        workspace_id,
        action="start_stage",
        record_id="stage.one",
        expected_revision=1,
    )
    assert result.idempotent is False
    result = _execution(
        context,
        catalog,
        workspace_id,
        action="start_task",
        record_id="task.one",
        expected_revision=1,
    )
    assert result.idempotent is False
    opened = AsgsApplication.open(root)
    assert opened.records.by_id["stage.one"].data["status"] == "active"
    assert opened.records.by_id["task.one"].data["status"] == "active"
