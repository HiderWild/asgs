"""Committed core Plan DAG projection contracts."""

from __future__ import annotations

from uuid import UUID

from asgs.project import ProjectManifest
from asgs.records import LoadedRecord, RecordSet
from asgs.schema.models import Registry
from asgs.visualization.git_snapshot import CommittedProjectSnapshot, CommittedSnapshotMeta
from asgs.visualization.projection_v2 import project_plans

_PROJECT_ID = UUID("3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517")
_WORKSPACE_ID = UUID("550e8400-e29b-41d4-a716-446655440000")
_COMMIT_ID = "a" * 40


def _record(record_id: str, record_type: str, **fields: object) -> LoadedRecord:
    return LoadedRecord(
        record_id=record_id,
        type=record_type,
        repo_path=f".agent-state/records/{record_type}/{record_id}.yaml",
        data={"id": record_id, "type": record_type, **fields},
        raw_bytes=b"",
    )


def _plan(record_id: str, **fields: object) -> LoadedRecord:
    data: dict[str, object] = {
        "summary": f"{record_id} summary",
        "description": f"{record_id} description",
        "requirement_ids": ["requirement.alpha"],
        "execution_status": "active",
    }
    data.update(fields)
    return _record(record_id, "Plan", **data)


def _requirement(record_id: str) -> LoadedRecord:
    return _record(
        record_id,
        "Requirement",
        summary=f"{record_id} summary",
        description=f"{record_id} description",
        request_type="bug_fix",
        request_details={
            "request_type": "bug_fix",
            "reproduction_steps": ["reproduce the boundary leak"],
            "actual_result": "the boundary leaks",
            "expected_result": "the boundary holds",
            "affected_environments": ["linux"],
        },
        user_stories=[
            {
                "story_id": "story.alpha",
                "actor": "maintainer",
                "situation": "the boundary leaks",
                "action": "reproduces the leak",
                "expected_result": "the leak is fixed",
            }
        ],
        acceptance_criteria=[
            {
                "criterion_id": "criterion.alpha",
                "description": "the boundary holds",
                "verification_method": "module_test",
                "required_evidence_kinds": ["assertion_report"],
            }
        ],
        must_not_happen=["introduce a second leak"],
        must_not_change=[
            {
                "rule_id": "rule.alpha",
                "kind": "path",
                "path_rule": "src/boundary.py",
                "description": "Keep the boundary module unchanged.",
            }
        ],
        lifecycle_status="active",
    )


def _stage(
    record_id: str,
    *,
    plan_id: str,
    ordinal: int,
    depends_on_stage_ids: list[str],
    speculative_start_forbidden: bool | None = None,
) -> LoadedRecord:
    fields: dict[str, object] = {
        "plan_id": plan_id,
        "ordinal": ordinal,
        "summary": f"{record_id} summary",
        "description": f"{record_id} description",
        "status": "planned",
        "depends_on_stage_ids": depends_on_stage_ids,
    }
    if speculative_start_forbidden is not None:
        fields["speculative_start_forbidden"] = speculative_start_forbidden
    return _record(record_id, "PlanStage", **fields)


def _task(record_id: str, stage_id: str) -> LoadedRecord:
    return _record(
        record_id,
        "Task",
        stage_id=stage_id,
        summary=f"{record_id} summary",
        description=f"{record_id} description",
        status="planned",
    )


def _snapshot(records: tuple[LoadedRecord, ...]) -> CommittedProjectSnapshot:
    return CommittedProjectSnapshot(
        meta=CommittedSnapshotMeta(
            asgs_version="0.2.0",
            project_id=_PROJECT_ID,
            workspace_id=_WORKSPACE_ID,
            commit_id=_COMMIT_ID,
            commit_short_id=_COMMIT_ID[:12],
            commit_subject="Committed core DAG fixture",
            branch="main",
        ),
        project_name="Committed core DAG fixture",
        manifest=ProjectManifest(
            schema="asgs-project/v1",
            project_id=_PROJECT_ID,
            project_name="Committed core DAG fixture",
            state_root=".agent-state",
            engine_version="0.2.0",
            registry_revision=2,
        ),
        registry=Registry({}, {}, {}),
        records=RecordSet({record.record_id: record for record in records}),
    )


def _meta() -> dict[str, object]:
    return {
        "api_version": "v2",
        "asgs_version": "0.2.0",
        "project_id": str(_PROJECT_ID),
        "workspace_id": str(_WORKSPACE_ID),
        "commit_id": _COMMIT_ID,
        "commit_short_id": _COMMIT_ID[:12],
        "commit_subject": "Committed core DAG fixture",
        "branch": "main",
    }


def test_project_plans_builds_one_global_stage_graph_before_partitioning_by_plan() -> None:
    response = project_plans(
        _snapshot(
            (
                _requirement("requirement.alpha"),
                _plan("plan.gamma"),
                _plan("plan.beta"),
                _plan("plan.alpha"),
                _stage(
                    "stage.beta",
                    plan_id="plan.beta",
                    ordinal=1,
                    depends_on_stage_ids=["stage.alpha"],
                ),
                _stage(
                    "stage.alpha",
                    plan_id="plan.alpha",
                    ordinal=1,
                    depends_on_stage_ids=[],
                ),
                _task("task.beta", "stage.beta"),
            )
        )
    )

    assert response.model_dump(mode="json") == {
        "meta": _meta(),
        "plans": [
            {
                "id": "plan.alpha",
                "summary": "plan.alpha summary",
                "description": "plan.alpha description",
                "requirement_ids": ["requirement.alpha"],
                "execution_status": "active",
            },
            {
                "id": "plan.beta",
                "summary": "plan.beta summary",
                "description": "plan.beta description",
                "requirement_ids": ["requirement.alpha"],
                "execution_status": "active",
            },
            {
                "id": "plan.gamma",
                "summary": "plan.gamma summary",
                "description": "plan.gamma description",
                "requirement_ids": ["requirement.alpha"],
                "execution_status": "active",
            },
        ],
        "requirements": [
            {
                "id": "requirement.alpha",
                "summary": "requirement.alpha summary",
                "description": "requirement.alpha description",
                "request_type": "bug_fix",
                "user_stories": [
                    {
                        "story_id": "story.alpha",
                        "actor": "maintainer",
                        "situation": "the boundary leaks",
                        "action": "reproduces the leak",
                        "expected_result": "the leak is fixed",
                    }
                ],
                "acceptance_criteria": [
                    {
                        "criterion_id": "criterion.alpha",
                        "description": "the boundary holds",
                        "verification_method": "module_test",
                        "required_evidence_kinds": ["assertion_report"],
                    }
                ],
                "lifecycle_status": "active",
            }
        ],
        "stages": [
            {
                "id": "stage.alpha",
                "plan_id": "plan.alpha",
                "ordinal": 1,
                "summary": "stage.alpha summary",
                "description": "stage.alpha description",
                "status": "planned",
                "depends_on_stage_ids": [],
                "speculative_start_forbidden": False,
            },
            {
                "id": "stage.beta",
                "plan_id": "plan.beta",
                "ordinal": 1,
                "summary": "stage.beta summary",
                "description": "stage.beta description",
                "status": "planned",
                "depends_on_stage_ids": ["stage.alpha"],
                "speculative_start_forbidden": False,
            },
        ],
        "tasks": [
            {
                "id": "task.beta",
                "stage_id": "stage.beta",
                "summary": "task.beta summary",
                "description": "task.beta description",
                "status": "planned",
            }
        ],
        "graphs": [
            {
                "plan_id": "plan.alpha",
                "nodes": [
                    {
                        "stage_id": "stage.alpha",
                        "plan_id": "plan.alpha",
                        "dependency_ids": [],
                    }
                ],
                "edges": [],
                "components": [{"stage_ids": ["stage.alpha"]}],
                "isolated_stage_ids": ["stage.alpha"],
                "readiness_available": False,
                "diagnostics": [],
            },
            {
                "plan_id": "plan.beta",
                "nodes": [
                    {
                        "stage_id": "stage.beta",
                        "plan_id": "plan.beta",
                        "dependency_ids": ["stage.alpha"],
                    }
                ],
                "edges": [],
                "components": [{"stage_ids": ["stage.beta"]}],
                "isolated_stage_ids": ["stage.beta"],
                "readiness_available": False,
                "diagnostics": [
                    {
                        "code": "dependency_cross_plan",
                        "reason": "cross_plan",
                        "plan_id": "plan.beta",
                        "stage_ids": ["stage.alpha", "stage.beta"],
                        "edge": {
                            "dependency_stage_id": "stage.alpha",
                            "dependent_stage_id": "stage.beta",
                        },
                    }
                ],
            },
            {
                "plan_id": "plan.gamma",
                "nodes": [],
                "edges": [],
                "components": [],
                "isolated_stage_ids": [],
                "readiness_available": False,
                "diagnostics": [],
            },
        ],
    }


def test_project_plans_preserves_a_legacy_cycle_as_a_diagnostic() -> None:
    response = project_plans(
        _snapshot(
            (
                _plan("plan.alpha"),
                _stage(
                    "stage.alpha",
                    plan_id="plan.alpha",
                    ordinal=1,
                    depends_on_stage_ids=["stage.beta"],
                ),
                _stage(
                    "stage.beta",
                    plan_id="plan.alpha",
                    ordinal=2,
                    depends_on_stage_ids=["stage.alpha"],
                ),
            )
        )
    )

    assert response.model_dump(mode="json").get("graphs") == [
        {
            "plan_id": "plan.alpha",
            "nodes": [
                {
                    "stage_id": "stage.alpha",
                    "plan_id": "plan.alpha",
                    "dependency_ids": ["stage.beta"],
                },
                {
                    "stage_id": "stage.beta",
                    "plan_id": "plan.alpha",
                    "dependency_ids": ["stage.alpha"],
                },
            ],
            "edges": [
                {
                    "dependency_stage_id": "stage.alpha",
                    "dependent_stage_id": "stage.beta",
                },
                {
                    "dependency_stage_id": "stage.beta",
                    "dependent_stage_id": "stage.alpha",
                },
            ],
            "components": [{"stage_ids": ["stage.alpha", "stage.beta"]}],
            "isolated_stage_ids": [],
            "readiness_available": False,
            "diagnostics": [
                {
                    "code": "dependency_cycle",
                    "reason": "cycle",
                    "plan_id": "plan.alpha",
                    "stage_ids": ["stage.alpha", "stage.beta"],
                    "edge": None,
                }
            ],
        }
    ]


def test_project_plans_projects_effective_speculative_start_forbidden_for_new_and_legacy_stages() -> (
    None
):
    response = project_plans(
        _snapshot(
            (
                _plan("plan.alpha"),
                _stage(
                    "stage.forbidden",
                    plan_id="plan.alpha",
                    ordinal=1,
                    depends_on_stage_ids=[],
                    speculative_start_forbidden=True,
                ),
                _stage(
                    "stage.legacy",
                    plan_id="plan.alpha",
                    ordinal=2,
                    depends_on_stage_ids=[],
                ),
            )
        )
    )

    assert [stage.speculative_start_forbidden for stage in response.stages] == [True, False]


def test_plan_requirement_projects_exact_public_fields() -> None:
    response = project_plans(_snapshot((_requirement("requirement.alpha"), _plan("plan.alpha"))))

    assert set(response.requirements[0].model_dump()) == {
        "id",
        "summary",
        "description",
        "request_type",
        "user_stories",
        "acceptance_criteria",
        "lifecycle_status",
    }
    story = response.requirements[0].user_stories[0]
    assert set(story.model_dump()) == {
        "story_id",
        "actor",
        "situation",
        "action",
        "expected_result",
    }
    criterion = response.requirements[0].acceptance_criteria[0]
    assert set(criterion.model_dump()) == {
        "criterion_id",
        "description",
        "verification_method",
        "required_evidence_kinds",
    }
