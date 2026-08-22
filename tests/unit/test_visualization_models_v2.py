"""Strict V2 visualization response-model contracts."""

from __future__ import annotations

from uuid import UUID

import pytest
from pydantic import ValidationError

from asgs.visualization.git_snapshot import CommittedSnapshotMeta
from asgs.visualization.models_v2 import (
    BusinessFlowV2,
    CorePlanPreviewV2,
    ErrorBodyV2,
    ErrorResponseV2,
    HealthResponseV2,
    ModuleV2,
    OverviewResponseV2,
    OverviewSummaryV2,
    PlanPreviewV2,
    PlanV2,
    PlansResponseV2,
    ProjectStructureResponseV2,
    RepositoriesResponseV2,
    RepositoryV2,
    ServiceMetaV2,
    SnapshotMetaV2,
    TaskPreviewV2,
    TaskV2,
    TasksResponseV2,
    TestCaseV2,
    TestCasesResponseV2,
    TodoPreviewV2,
    TodoV2,
    TodosResponseV2,
    WorktreeV2,
)

_PROJECT_ID = UUID("3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517")
_WORKSPACE_ID = UUID("550e8400-e29b-41d4-a716-446655440000")
_COMMIT_ID = "a" * 40


@pytest.fixture
def service_meta() -> ServiceMetaV2:
    return ServiceMetaV2(asgs_version="0.2.0")


@pytest.fixture
def snapshot_meta() -> SnapshotMetaV2:
    return SnapshotMetaV2(
        asgs_version="0.2.0",
        project_id=_PROJECT_ID,
        workspace_id=_WORKSPACE_ID,
        commit_id=_COMMIT_ID,
        commit_short_id=_COMMIT_ID[:12],
        commit_subject="Committed snapshot",
        branch="main",
    )


def _plan() -> PlanV2:
    return PlanV2(id="plan.workspace", summary="Workspace plan", status="active")


def _todo() -> TodoV2:
    return TodoV2(
        id="todo.workspace",
        summary="Workspace todo",
        status="in_progress",
        priority="high",
        module_id="module.workspace",
    )


def _task() -> TaskV2:
    return TaskV2(
        id="task.workspace",
        summary="Workspace task",
        status="active",
        plan_id="plan.workspace",
        module_id="module.workspace",
    )


def _module() -> ModuleV2:
    return ModuleV2(
        id="module.workspace",
        name="Workspace",
        summary="Read model boundary",
        kind="service",
        status="active",
        parent_module_id=None,
        inputs=("committed Git blobs",),
        outputs=("V2 snapshots",),
    )


def _flow() -> BusinessFlowV2:
    return BusinessFlowV2(
        id="flow.workspace",
        name="Load committed state",
        source_module_id="module.workspace",
        target_module_id="module.workspace",
        data="committed blobs",
        status="planned",
    )


def _test_case() -> TestCaseV2:
    return TestCaseV2(
        id="test.workspace",
        summary="Loads a committed state",
        status="active",
        level="module",
        module_id="module.workspace",
        inputs=("committed Git blobs",),
        expected_outputs=("immutable snapshot",),
        required_properties=("HEAD consistency",),
        failure_conditions=("invalid commit",),
    )


def test_snapshot_meta_contains_only_public_stable_identity() -> None:
    assert SnapshotMetaV2.model_fields.keys() == {
        "api_version",
        "asgs_version",
        "project_id",
        "workspace_id",
        "commit_id",
        "commit_short_id",
        "commit_subject",
        "branch",
    }


@pytest.mark.parametrize("version", ["0.2", "v0.2.0", "0.2.0-dev", "00.2.0"])
def test_service_meta_rejects_noncanonical_semver(version: str) -> None:
    with pytest.raises(ValidationError):
        ServiceMetaV2(asgs_version=version)


def test_snapshot_meta_rejects_extra_coercion_and_incoherent_commits() -> None:
    valid = {
        "asgs_version": "0.2.0",
        "project_id": _PROJECT_ID,
        "workspace_id": _WORKSPACE_ID,
        "commit_id": _COMMIT_ID,
        "commit_short_id": _COMMIT_ID[:12],
        "commit_subject": "Committed snapshot",
        "branch": "main",
    }
    with pytest.raises(ValidationError):
        SnapshotMetaV2(**valid, path="C:/internal")
    with pytest.raises(ValidationError):
        SnapshotMetaV2(**{**valid, "project_id": str(_PROJECT_ID)})
    with pytest.raises(ValidationError):
        SnapshotMetaV2(**{**valid, "commit_id": "z" * 40})
    with pytest.raises(ValidationError):
        SnapshotMetaV2(**{**valid, "commit_short_id": "b" * 12})
    with pytest.raises(ValidationError):
        SnapshotMetaV2(**{**valid, "branch": ""})


def test_snapshot_meta_maps_asgs_version_only_from_committed_snapshot_meta() -> None:
    committed = CommittedSnapshotMeta(
        asgs_version="0.2.1",
        project_id=_PROJECT_ID,
        workspace_id=_WORKSPACE_ID,
        commit_id=_COMMIT_ID,
        commit_short_id=_COMMIT_ID[:12],
        commit_subject="Committed snapshot",
        branch="DETACHED",
    )

    mapped = SnapshotMetaV2.from_committed_snapshot_meta(committed)

    assert mapped.asgs_version == committed.asgs_version
    assert mapped.project_id == committed.project_id
    assert mapped.workspace_id == committed.workspace_id
    assert mapped.commit_id == committed.commit_id
    assert mapped.commit_short_id == committed.commit_short_id
    assert mapped.commit_subject == committed.commit_subject
    assert mapped.branch == "DETACHED"


@pytest.mark.parametrize(
    ("available", "link_state", "branch", "head_commit_id"),
    [
        (True, "connected", "main", _COMMIT_ID),
        (True, "connected", "DETACHED", _COMMIT_ID),
        (False, "disconnected", None, None),
        (False, "missing", None, None),
    ],
)
def test_worktree_availability_requires_coherent_live_git_facts(
    available: bool,
    link_state: str,
    branch: str | None,
    head_commit_id: str | None,
) -> None:
    worktree = WorktreeV2(
        workspace_id=_WORKSPACE_ID,
        link_state=link_state,
        available=available,
        branch=branch,
        head_commit_id=head_commit_id,
    )

    assert worktree.available is available
    assert worktree.link_state == link_state


@pytest.mark.parametrize(
    ("available", "branch", "head_commit_id"),
    [
        (True, None, _COMMIT_ID),
        (True, "main", None),
        (False, "main", _COMMIT_ID),
        (False, "main", None),
        (False, None, _COMMIT_ID),
        ("true", "main", _COMMIT_ID),
    ],
)
def test_worktree_rejects_incoherent_or_coerced_availability(
    available: object, branch: str | None, head_commit_id: str | None
) -> None:
    with pytest.raises(ValidationError):
        WorktreeV2(
            workspace_id=_WORKSPACE_ID,
            link_state="connected",
            available=available,
            branch=branch,
            head_commit_id=head_commit_id,
        )


@pytest.mark.parametrize(
    ("available", "link_state"),
    [
        (True, "disconnected"),
        (True, "missing"),
        (False, "connected"),
    ],
)
def test_worktree_link_state_must_match_availability(
    available: bool, link_state: str
) -> None:
    with pytest.raises(ValidationError):
        WorktreeV2(
            workspace_id=_WORKSPACE_ID,
            link_state=link_state,
            available=available,
            branch=None,
            head_commit_id=None,
        )


@pytest.mark.parametrize(
    ("factory", "field", "value"),
    [
        (_plan, "status", "unknown"),
        (_todo, "status", "unknown"),
        (_todo, "priority", "urgent"),
        (_task, "status", "unknown"),
        (_module, "status", "unknown"),
        (_flow, "status", "unknown"),
        (_test_case, "status", "unknown"),
        (_test_case, "level", "integration"),
    ],
)
def test_resource_models_reject_unknown_enums(factory: object, field: str, value: str) -> None:
    model = factory()
    with pytest.raises(ValidationError):
        type(model)(**{**model.model_dump(), field: value})


@pytest.mark.parametrize(
    "factory",
    [_plan, _todo, _task, _module, _flow, _test_case],
)
def test_resource_models_reject_extra_fields_and_empty_identifiers(factory: object) -> None:
    model = factory()
    with pytest.raises(ValidationError):
        type(model)(**model.model_dump(), internal_score=1)
    with pytest.raises(ValidationError):
        type(model)(**{**model.model_dump(), "id": ""})


def test_models_require_tuples_of_nonempty_strings() -> None:
    with pytest.raises(ValidationError):
        ModuleV2(
            **{**_module().model_dump(), "inputs": ["working tree"]}  # type: ignore[dict-item]
        )
    with pytest.raises(ValidationError):
        TestCaseV2(**{**_test_case().model_dump(), "required_properties": ("",)})


def test_all_resource_envelopes_are_strict_and_complete(
    service_meta: ServiceMetaV2, snapshot_meta: SnapshotMetaV2
) -> None:
    repository = RepositoryV2(
        project_id=_PROJECT_ID,
        project_name="Committed project",
        worktrees=(
            WorktreeV2(
                workspace_id=_WORKSPACE_ID,
                link_state="connected",
                available=True,
                branch="main",
                head_commit_id=_COMMIT_ID,
            ),
        ),
    )
    summary = OverviewSummaryV2(
        active_plan_count=1,
        open_work_item_count=2,
        current_task_count=3,
        module_count=4,
        flow_count=5,
        active_test_case_count=6,
        core_plan_count=1,
        core_active_plan_count=1,
        core_task_count=2,
        core_open_task_count=1,
        core_requirement_count=1,
        core_test_case_count=1,
    )
    overview = OverviewResponseV2(
        meta=snapshot_meta,
        project_name="Committed project",
        summary=summary,
        active_plans=PlanPreviewV2(total_count=1, items=(_plan(),)),
        open_todos=TodoPreviewV2(total_count=2, items=(_todo(),)),
        current_tasks=TaskPreviewV2(total_count=3, items=(_task(),)),
        active_core_plans=CorePlanPreviewV2(total_count=0, items=()),
    )
    responses = (
        RepositoriesResponseV2(meta=service_meta, repositories=(repository,)),
        overview,
        ProjectStructureResponseV2(meta=snapshot_meta, modules=(_module(),), flows=(_flow(),)),
        PlansResponseV2(meta=snapshot_meta, plans=(_plan(),)),
        TodosResponseV2(meta=snapshot_meta, todos=(_todo(),)),
        TasksResponseV2(meta=snapshot_meta, tasks=(_task(),)),
        TestCasesResponseV2(meta=snapshot_meta, test_cases=(_test_case(),)),
        HealthResponseV2(meta=service_meta),
        ErrorResponseV2(
            meta=service_meta,
            error=ErrorBodyV2(code="INVALID_RECORD", message="Invalid record."),
        ),
    )

    assert all(response.meta.api_version == "v2" for response in responses)
    assert overview.active_plans.total_count == 1
    assert overview.open_todos.total_count == 2
    assert overview.current_tasks.total_count == 3
    with pytest.raises(ValidationError):
        HealthResponseV2(meta=service_meta, mode="write")
    with pytest.raises(ValidationError):
        ErrorResponseV2(meta=service_meta, error=ErrorBodyV2(code="", message="invalid"))


def test_models_are_frozen(snapshot_meta: SnapshotMetaV2) -> None:
    with pytest.raises(ValidationError):
        snapshot_meta.branch = "other"  # type: ignore[misc]
