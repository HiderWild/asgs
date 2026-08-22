"""Committed per-worktree snapshot query contracts (plan C task 4).

Every committed fixture is a real temporary Git repository built with real
``git`` subprocesses: two worktrees of one repository carry different HEADs,
so ``WorktreeQueryService.read`` must resolve each worktree against its own
committed snapshot and always return ``commit_id`` + ``branch``.  Per-block
error isolation is asserted through version mismatches, uncontrolled repos,
an unborn worktree, and a missing AGENTS.md — the read never raises and the
other blocks keep their results.
"""

from __future__ import annotations

from collections.abc import Mapping
from importlib.resources import files
from pathlib import Path
import subprocess
from uuid import UUID

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.architecture.codec import dump_architecture_guide, dump_architecture_links
from asgs.architecture.models import (
    GUIDE_SCHEMA,
    LINKS_SCHEMA,
    ArchitectureCodeLocation,
    ArchitectureGuide,
    ArchitectureLinkSet,
    ArchitectureMaterial,
    ArchitectureRelation,
    ArchitectureSection,
    ArchitectureSubject,
)
from asgs.records import LoadedRecord, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.path_policy import canonical_record_repo_path
from asgs.schema.registry import load_registry_bytes
from asgs.visualization.projection_v2 import project_worktree_resource_items
from asgs.worktree.query import WorktreeQueryService
from tests.conftest import create_git_project

_PROJECT_ID = UUID("3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517")
_TRANSACTION_ID = "mcp-" + "a" * 64
_TRAJ_NAMESPACE = "asgs.exec_traj.v1"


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


def _head_commit_id(root: Path) -> str:
    return _git(root, "rev-parse", "HEAD").strip()


def _registry():
    package = files("asgs.templates.core_registry")
    return load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )


def _loaded(record_type: str, record_id: str, fields: dict[str, object]) -> LoadedRecord:
    data = with_record_meta(
        {"id": record_id, "type": record_type, **fields},
        1,
        _TRANSACTION_ID,
        operation="create",
        new_schema_version=f"asgs-record/{record_type}/v1",
    )
    path = canonical_record_repo_path(".agent-state", record_type, record_id, data)
    return LoadedRecord(
        record_id,
        record_type,
        path,
        data,
        canonical_record_bytes(record_type, data, _registry()),
    )


def _task_fields(status: str) -> dict[str, object]:
    return {
        "stage_id": "stage.one",
        "summary": "The todo-governed task",
        "description": "The task that receives the todo snapshot.",
        "status": status,
        "completion_requirement": "required",
        "planned_changes": [
            {
                "operation": "modify",
                "target_paths": ["src/todo.py"],
                "expected_after": "The snapshot applies.",
            }
        ],
        "completion_conditions": ["The snapshot lands."],
    }


def _core_records() -> tuple[LoadedRecord, ...]:
    return (
        _loaded(
            "Requirement",
            "requirement.one",
            {
                "summary": "Todo boundary requirement",
                "description": "Anchor the todo lifecycle plan.",
                "request_type": "new_feature",
                "request_details": {
                    "request_type": "new_feature",
                    "desired_behavior": "Sealed todos dump as weak credentials.",
                    "affected_users": ["maintainers"],
                },
                "user_stories": [
                    {
                        "story_id": "story.todo",
                        "actor": "maintainer",
                        "situation": "an agent finishes a branch",
                        "action": "seals and dumps its todo deque",
                        "expected_result": "the snapshot lands on the Task",
                    }
                ],
                "acceptance_criteria": [
                    {
                        "criterion_id": "criterion.todo",
                        "description": "Dumps are evidence-free.",
                        "verification_method": "module_test",
                        "required_evidence_kinds": ["assertion_report"],
                    }
                ],
                "must_not_happen": [],
                "must_not_change": [],
                "lifecycle_status": "active",
            },
        ),
        _loaded(
            "Plan",
            "plan.one",
            {
                "summary": "Todo boundary plan",
                "description": "The plan whose task carries the snapshot.",
                "requirement_ids": ["requirement.one"],
                "included_components": [],
                "included_paths": ["src/**"],
                "included_behaviors": [],
                "excluded_components": [],
                "excluded_paths": [],
                "excluded_behaviors": [],
                "execution_status": "active",
            },
        ),
        _loaded(
            "PlanStage",
            "stage.one",
            {
                "plan_id": "plan.one",
                "ordinal": 1,
                "summary": "Execute the todo lifecycle",
                "description": "The one execution stage.",
                "status": "active",
                "depends_on_stage_ids": [],
                "entry_conditions": [],
                "expected_results": [],
                "completion_conditions": ["The dump is exact."],
            },
        ),
        _loaded("Task", "task.one", _task_fields("planned")),
        _loaded("Task", "task.two", _task_fields("planned")),
    )


def _task_with_traj() -> LoadedRecord:
    fields = _task_fields("planned")
    fields["exec_traj"] = {
        _TRAJ_NAMESPACE: {
            "schema": "asgs-exec-traj/v1",
            "branch": "feature/x",
            "deque_revision": 2,
            "sealed_at": "2026-08-13T12:00:00Z",
            "sealed_by_agent_profile_id": "profile.one",
            "todo": {
                "id": "todo.alpha",
                "summary": "The head todo",
                "status": "active",
                "priority": "high",
                "module_id": "module.alpha",
                "order_index": 0,
                "created_at": "2026-08-13T12:00:00Z",
                "updated_at": "2026-08-13T12:00:00Z",
            },
            "result_summary": None,
            "truncated": False,
        }
    }
    return _loaded("Task", "task.traj", fields)


def _legacy_record_bytes(record_id: str, record_type: str, fields: dict[str, object]) -> bytes:
    document = {"id": record_id, "type": record_type, **fields}
    return yaml.safe_dump(document, sort_keys=False).encode("utf-8")


def _legacy_records() -> dict[str, bytes]:
    return {
        ".agent-state/records/plans/legacy.plan.yaml": _legacy_record_bytes(
            "legacy.plan", "plan", {"summary": "Legacy plan", "status": "active"}
        ),
        ".agent-state/records/tasks/legacy.task.yaml": _legacy_record_bytes(
            "legacy.task", "task", {"summary": "Legacy task", "status": "active"}
        ),
        ".agent-state/records/test-cases/legacy.test-case.yaml": _legacy_record_bytes(
            "legacy.test-case",
            "test_case",
            {
                "summary": "Legacy test case",
                "status": "active",
                "level": "module",
                "inputs": ["input"],
                "expected_outputs": ["output"],
                "required_properties": ["property"],
                "failure_conditions": ["failure"],
            },
        ),
        ".agent-state/records/todos/todo.alpha.yaml": _legacy_record_bytes(
            "todo.alpha",
            "todo",
            {"summary": "Todo alpha", "status": "active", "priority": "high"},
        ),
    }


def _declare_legacy_types(root: Path) -> None:
    """Extend the strict core registry with legacy lowercase record types."""
    fields_path = root / ".agent-state" / "registry" / "fields.yaml"
    fields_doc = yaml.safe_load(fields_path.read_text(encoding="utf-8"))
    fields_doc["fields"]["priority"] = {"type": "text"}
    fields_doc["fields"]["level"] = {"type": "text"}
    fields_doc["fields"]["required_properties"] = {"type": "text_list"}
    fields_doc["fields"]["failure_conditions"] = {"type": "text_list"}
    shapes = {
        "plan": {"required": ["id", "type", "summary", "status"], "optional": []},
        "task": {"required": ["id", "type", "summary", "status"], "optional": []},
        "todo": {
            "required": ["id", "type", "summary", "status", "priority"],
            "optional": [],
        },
        "test_case": {
            "required": [
                "id",
                "type",
                "summary",
                "status",
                "level",
                "inputs",
                "expected_outputs",
                "required_properties",
                "failure_conditions",
            ],
            "optional": [],
        },
    }
    for name, shape in shapes.items():
        fields_doc["record_types"][name] = {
            "schema": {
                "current": f"asgs-record/{name}/v1",
                "legacy_read": {
                    "legacy/unversioned": shape,
                    "asgs-record/legacy-registry/v0": shape,
                },
            },
            "required": shape["required"],
            "optional": shape["optional"],
        }
    fields_path.write_bytes(yaml.safe_dump(fields_doc, sort_keys=False).encode("utf-8"))


def _sample_guide() -> ArchitectureGuide:
    return ArchitectureGuide(
        guide_schema=GUIDE_SCHEMA,
        id="architecture.main",
        asset_revision=1,
        source_commit="c" * 40,
        title="ASGS 架构说明",
        summary="业务含义与代码位置的快速参考",
        sections=(
            ArchitectureSection(
                id="module.planning",
                kind="module",
                title="规划核心",
                summary="管理 Requirement、Plan、Stage 与 Task",
                responsibilities=("检查计划结构",),
                code_locations=(
                    ArchitectureCodeLocation(kind="directory", path="src/asgs/plans/"),
                    ArchitectureCodeLocation(
                        kind="symbol_hint",
                        path="src/asgs/plans/dependency_graph.py",
                        symbol="build_plan_stage_dependency_graph",
                    ),
                ),
                relations=(
                    ArchitectureRelation(
                        target_section_id="module.transactions",
                        kind="uses",
                        summary="写入",
                    ),
                ),
            ),
        ),
    )


def _sample_links() -> ArchitectureLinkSet:
    return ArchitectureLinkSet(
        link_schema=LINKS_SCHEMA,
        asset_revision=1,
        subject=ArchitectureSubject(kind="Plan", id="plan.example"),
        materials=(
            ArchitectureMaterial(
                kind="architecture_guide",
                guide_id="architecture.main",
                section_ids=("module.planning",),
                note="实施前快速了解规划模块",
            ),
        ),
    )


def _committed_repo(
    tmp_path: Path,
    name: str,
    *,
    records: tuple[LoadedRecord, ...] = (),
    legacy_records: Mapping[str, bytes] | None = None,
    with_assets: bool = False,
    with_agents_md: bool = True,
    engine_version: str = "0.2.0",
    with_manifest: bool = True,
) -> Path:
    """Build one committed ASGS repository with a strict core registry."""
    root = create_git_project(tmp_path, name, project_name=name)
    if with_manifest:
        manifest_path = root / ".asgs.yaml"
        manifest = manifest_path.read_text(encoding="utf-8")
        manifest = manifest.replace("registry_revision: 1", "registry_revision: 2")
        manifest = manifest.replace("engine_version: 0.1.0", f"engine_version: {engine_version}")
        manifest_path.write_text(manifest, encoding="utf-8", newline="")
        registry_root = root / ".agent-state" / "registry"
        registry_root.mkdir(parents=True)
        package = files("asgs.templates.core_registry")
        for registry_name in ("field-types.yaml", "fields.yaml"):
            (registry_root / registry_name).write_bytes(
                package.joinpath(registry_name).read_bytes()
            )
        _declare_legacy_types(root)
    else:
        (root / ".asgs.yaml").unlink()
    for record in records:
        target = root / record.repo_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(record.raw_bytes)
    for repo_path, raw in (legacy_records or {}).items():
        target = root / repo_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    if with_assets:
        assets_root = root / ".agent-state" / "assets"
        guide_path = assets_root / "architecture" / "architecture.main.yaml"
        guide_path.parent.mkdir(parents=True)
        guide_path.write_bytes(dump_architecture_guide(_sample_guide()))
        links_path = assets_root / "architecture-links" / "Plan" / "plan.example.yaml"
        links_path.parent.mkdir(parents=True)
        links_path.write_bytes(dump_architecture_links(_sample_links()))
    if with_agents_md:
        (root / "AGENTS.md").write_text(
            f"# {name}\n\nThe worktree guidance for {name}.\n", encoding="utf-8"
        )
    _git(root, "add", ".")
    _git(root, "commit", "-m", f"install {name} fixture")
    return root


def _service() -> WorktreeQueryService:
    return WorktreeQueryService()


def _error_reasons(committed) -> list[str]:
    return [error.reason for error in committed.errors]


def test_read_resolves_each_worktree_against_its_own_head(tmp_path: Path) -> None:
    main = _committed_repo(
        tmp_path,
        "main",
        records=(*_core_records(), _task_with_traj()),
        legacy_records=_legacy_records(),
        with_agents_md=True,
    )
    main_commit = _head_commit_id(main)

    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "--detach", str(linked))
    (linked / "AGENTS.md").write_text("# linked\n\nDifferent guidance.\n", encoding="utf-8")
    legacy_task = linked / ".agent-state" / "records" / "tasks" / "legacy.task.yaml"
    legacy_task.write_text(
        yaml.safe_dump(
            {"id": "legacy.task", "type": "task", "summary": "Linked task", "status": "active"},
            sort_keys=False,
        ),
        encoding="utf-8",
        newline="",
    )
    _git(linked, "add", ".")
    _git(linked, "commit", "-m", "linked worktree divergence")
    linked_commit = _head_commit_id(linked)
    assert linked_commit != main_commit

    main_read = _service().read(main, worktree_id="wt-main")
    linked_read = _service().read(linked, worktree_id="wt-linked")

    assert main_read.commit_id == main_commit
    assert linked_read.commit_id == linked_commit
    assert main_read.branch == _git(main, "branch", "--show-current").strip()
    assert linked_read.branch == "DETACHED"
    assert main_read.agents_md == "# main\n\nThe worktree guidance for main.\n"
    assert linked_read.agents_md == "# linked\n\nDifferent guidance.\n"
    assert main_read.records is not None
    assert linked_read.records is not None
    assert main_read.records.by_id["legacy.task"].data["summary"] == "Legacy task"
    assert linked_read.records.by_id["legacy.task"].data["summary"] == "Linked task"
    assert main_read.errors == ()
    assert linked_read.errors == ()


def test_read_isolates_version_mismatch_from_other_blocks(tmp_path: Path) -> None:
    root = _committed_repo(
        tmp_path,
        "future",
        records=_core_records(),
        with_assets=True,
        with_agents_md=True,
        engine_version="9.9.9",
    )

    committed = _service().read(root, worktree_id="wt-future")

    assert _error_reasons(committed) == ["version_mismatch"]
    assert committed.commit_id == _head_commit_id(root)
    assert committed.branch == _git(root, "branch", "--show-current").strip()
    assert committed.manifest is None
    assert committed.records is None
    assert committed.architecture is not None
    assert committed.architecture.present is True
    assert committed.agents_md == "# future\n\nThe worktree guidance for future.\n"


def test_read_marks_uncontrolled_and_still_reads_agents_md(tmp_path: Path) -> None:
    root = _committed_repo(
        tmp_path,
        "uncontrolled",
        with_manifest=False,
        with_agents_md=True,
    )

    committed = _service().read(root, worktree_id="wt-uncontrolled")

    assert _error_reasons(committed) == ["not_controlled"]
    assert committed.commit_id == _head_commit_id(root)
    assert committed.branch == _git(root, "branch", "--show-current").strip()
    assert committed.manifest is None
    assert committed.records is None
    assert committed.agents_md == "# uncontrolled\n\nThe worktree guidance for uncontrolled.\n"
    assert _service().resource(committed, "plans") == {
        "plans": [],
        "requirements": [],
        "stages": [],
        "tasks": [],
    }


def test_read_architecture_present_and_absent(tmp_path: Path) -> None:
    with_assets = _committed_repo(
        tmp_path,
        "with-assets",
        records=_core_records(),
        with_assets=True,
        with_agents_md=False,
    )
    without_assets = _committed_repo(
        tmp_path,
        "without-assets",
        records=_core_records(),
        with_assets=False,
        with_agents_md=False,
    )

    present = _service().read(with_assets, worktree_id="wt-assets")
    absent = _service().read(without_assets, worktree_id="wt-no-assets")

    assert present.architecture is not None
    assert present.architecture.present is True
    assert len(present.architecture.guides) == 1
    assert present.architecture.guides[0].repo_path == (
        ".agent-state/assets/architecture/architecture.main.yaml"
    )
    assert len(present.architecture.git_links) == 1
    assert present.architecture.errors == ()
    assert absent.architecture is not None
    assert absent.architecture.present is False
    assert absent.architecture.guides == ()
    assert absent.architecture.git_links == ()
    payload = _service().resource(present, "architecture")
    assert payload["present"] is True
    assert payload["guides"][0]["id"] == "architecture.main"
    assert payload["guides"][0]["title"] == "ASGS 架构说明"
    assert payload["guides"][0]["sections"][0]["code_locations"][0]["path"] == "src/asgs/plans/"
    assert payload["git_links"][0]["source"] == "git"
    assert payload["git_links"][0]["subject"]["kind"] == "Plan"
    assert payload["git_links"][0]["materials"][0]["guide_id"] == "architecture.main"
    assert payload["errors"] == []


def test_read_agents_md_present_and_missing(tmp_path: Path) -> None:
    present = _committed_repo(tmp_path, "has-agents", records=_core_records())
    missing = _committed_repo(tmp_path, "no-agents", records=_core_records(), with_agents_md=False)

    with_agents = _service().read(present, worktree_id="wt-has-agents")
    without_agents = _service().read(missing, worktree_id="wt-no-agents")

    assert with_agents.agents_md == "# has-agents\n\nThe worktree guidance for has-agents.\n"
    assert without_agents.agents_md is None
    assert _error_reasons(without_agents) == []
    assert _service().resource(without_agents, "agents_md") == {
        "present": False,
        "content": None,
    }
    assert _service().resource(with_agents, "agents_md") == {
        "present": True,
        "content": "# has-agents\n\nThe worktree guidance for has-agents.\n",
    }


def test_read_unborn_worktree_reports_head_unavailable(tmp_path: Path) -> None:
    root = tmp_path / "unborn"
    root.mkdir()
    _git(root, "init")
    _git(root, "config", "user.email", "tests@example.invalid")
    _git(root, "config", "user.name", "ASGS tests")

    committed = _service().read(root, worktree_id="wt-unborn")

    assert committed.commit_id is None
    assert committed.branch is None
    assert committed.manifest is None
    assert committed.records is None
    assert "head_unavailable" in _error_reasons(committed)
    assert committed.agents_md is None


def test_resource_plans_items_cover_legacy_and_core_cards(tmp_path: Path) -> None:
    root = _committed_repo(
        tmp_path,
        "plans",
        records=_core_records(),
        legacy_records=_legacy_records(),
    )
    committed = _service().read(root, worktree_id="wt-plans")
    assert committed.records is not None
    assert committed.registry is not None

    items = project_worktree_resource_items(committed.records, committed.registry, "plans")

    assert [type(item).__name__ for item in items] == [
        "PlanV2",  # legacy plan
        "CorePlanV2",
        "PlanRequirementV2",
        "PlanStageV2",
        "PlanTaskV2",
        "PlanTaskV2",
    ]
    assert items[0].model_dump(mode="json") == {
        "id": "legacy.plan",
        "summary": "Legacy plan",
        "status": "active",
    }
    assert items[1].model_dump(mode="json")["id"] == "plan.one"
    plan_requirement = items[2].model_dump(mode="json")
    assert plan_requirement["id"] == "requirement.one"
    assert plan_requirement["request_type"] == "new_feature"
    assert plan_requirement["user_stories"][0]["story_id"] == "story.todo"
    assert plan_requirement["acceptance_criteria"][0]["criterion_id"] == "criterion.todo"
    assert items[3].model_dump(mode="json")["id"] == "stage.one"
    assert {item.model_dump(mode="json")["id"] for item in items[4:]} == {
        "task.one",
        "task.two",
    }
    payload = _service().resource(committed, "plans")
    assert [item["id"] for item in payload["plans"]] == ["legacy.plan", "plan.one"]
    assert [item["id"] for item in payload["requirements"]] == ["requirement.one"]
    assert [item["id"] for item in payload["stages"]] == ["stage.one"]
    assert sorted(item["id"] for item in payload["tasks"]) == ["task.one", "task.two"]


def test_resource_stages_tasks_test_cases_items(tmp_path: Path) -> None:
    root = _committed_repo(
        tmp_path,
        "items",
        records=_core_records(),
        legacy_records=_legacy_records(),
    )
    committed = _service().read(root, worktree_id="wt-items")
    assert committed.records is not None
    assert committed.registry is not None

    stages = project_worktree_resource_items(committed.records, committed.registry, "stages")
    tasks = project_worktree_resource_items(committed.records, committed.registry, "tasks")
    test_cases = project_worktree_resource_items(
        committed.records, committed.registry, "test_cases"
    )

    assert len(stages) == 1
    assert stages[0].model_dump(mode="json") == {
        "id": "stage.one",
        "plan_id": "plan.one",
        "ordinal": 1,
        "summary": "Execute the todo lifecycle",
        "description": "The one execution stage.",
        "status": "active",
        "depends_on_stage_ids": [],
        "speculative_start_forbidden": False,
    }
    assert [item.model_dump(mode="json")["id"] for item in tasks] == ["legacy.task"]
    assert [item.model_dump(mode="json")["id"] for item in test_cases] == ["legacy.test-case"]
    assert _service().resource(committed, "stages") == {
        "stages": [stages[0].model_dump(mode="json")]
    }
    assert _service().resource(committed, "tasks") == {"tasks": [tasks[0].model_dump(mode="json")]}
    assert _service().resource(committed, "test_cases") == {
        "test_cases": [test_cases[0].model_dump(mode="json")]
    }


def test_todo_resource_reads_legacy_records_and_task_exec_traj(tmp_path: Path) -> None:
    root = _committed_repo(
        tmp_path,
        "todos",
        records=(*_core_records(), _task_with_traj()),
        legacy_records=_legacy_records(),
    )
    committed = _service().read(root, worktree_id="wt-todos")

    payload = _service().resource(committed, "todo")

    assert payload["live_read"] == "pending_plan_b"
    assert [item["id"] for item in payload["legacy_todos"]] == ["todo.alpha"]
    assert payload["legacy_todos"][0]["summary"] == "Todo alpha"
    assert payload["legacy_todos"][0]["priority"] == "high"
    assert payload["exec_traj"] == [
        {
            "task_id": "task.traj",
            "exec_traj": {
                "schema": "asgs-exec-traj/v1",
                "branch": "feature/x",
                "deque_revision": 2,
                "sealed_at": "2026-08-13T12:00:00Z",
                "sealed_by_agent_profile_id": "profile.one",
                "todo": {
                    "id": "todo.alpha",
                    "summary": "The head todo",
                    "status": "active",
                    "priority": "high",
                    "module_id": "module.alpha",
                    "order_index": 0,
                    "created_at": "2026-08-13T12:00:00Z",
                    "updated_at": "2026-08-13T12:00:00Z",
                },
                "result_summary": None,
                "truncated": False,
            },
        }
    ]


def test_todo_resource_exec_traj_empty_when_field_missing(tmp_path: Path) -> None:
    root = _committed_repo(
        tmp_path,
        "no-traj",
        records=_core_records(),
        legacy_records=_legacy_records(),
    )
    committed = _service().read(root, worktree_id="wt-no-traj")

    payload = _service().resource(committed, "todo")

    assert payload["exec_traj"] == []
    assert [item["id"] for item in payload["legacy_todos"]] == ["todo.alpha"]


def test_resource_rejects_unknown_resource(tmp_path: Path) -> None:
    root = _committed_repo(tmp_path, "unknown", records=_core_records())
    committed = _service().read(root, worktree_id="wt-unknown")

    with pytest.raises(ValueError, match="unknown worktree resource"):
        _service().resource(committed, "requirements")


def test_read_has_no_write_side_effects(tmp_path: Path) -> None:
    root = _committed_repo(
        tmp_path,
        "readonly",
        records=(*_core_records(), _task_with_traj()),
        legacy_records=_legacy_records(),
        with_assets=True,
    )
    before = _git(root, "status", "--porcelain")
    before_commit = _head_commit_id(root)

    committed = _service().read(root, worktree_id="wt-readonly")
    _service().resource(committed, "plans")
    _service().resource(committed, "todo")
    _service().resource(committed, "architecture")
    _service().resource(committed, "agents_md")

    assert _head_commit_id(root) == before_commit
    assert _git(root, "status", "--porcelain") == before
