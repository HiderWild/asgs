"""Plan completion: complete_plan cascade, preflight, and evidence aggregation.

Phase 2 follow-up Task 6: ``complete_plan`` is the one Plan update bundle
(``execution_status → completed``) that the service only issues when every
Stage is completed with a current-valid StageResult (§2.3 ③ minimal rule:
the Stage's latest-observed_at result).  The final-state validator refuses a
Plan status update that would mask an unfinished Stage or Task, and
``plan_completion_evidence`` aggregates the union of every Stage's
current-valid result evidence for the completion reply.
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
from asgs.core_records.completion_service import complete_plan, plan_completion_evidence
from asgs.core_records.mutation_policy import _COMPLETION_COMMANDS, _LIFECYCLE_COMMANDS
from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext, load_project_context
from asgs.records import LoadedRecord, RecordSet, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.path_policy import canonical_record_repo_path
from asgs.workspaces import WorkspaceCatalog
from tests.conftest import create_git_project

from tests.unit.test_execution_transitions import _registry


_MCP_ID = re.compile(r"^mcp-[0-9a-f]{64}$")
_HASH = re.compile(r"^sha256:[0-9a-f]{64}$")

_ROOT = Path(__file__).resolve().parents[2]
_SOURCE_ROOT = _ROOT / "src"
_DRIVER = (
    Path(__file__).resolve().parents[1] / "fault_injection" / "_plan_completion_crash_driver.py"
)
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
        "summary": "Plan completion",
        "description": "Validate the plan completion cascade.",
        "request_type": "new_feature",
        "request_details": {
            "request_type": "new_feature",
            "desired_behavior": "A plan completes when every stage has evidence.",
            "affected_users": ["maintainers"],
        },
        "user_stories": [
            {
                "story_id": "story.completion",
                "actor": "maintainer",
                "situation": "every stage finishes",
                "action": "completes the plan",
                "expected_result": "the plan becomes completed",
            }
        ],
        "acceptance_criteria": [
            {
                "criterion_id": "criterion.completion",
                "description": "Completion requires current stage results.",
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
        "summary": "Completion plan",
        "description": "The plan that will be completed.",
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


def _stage_result_record(
    result_id: str,
    stage_id: str,
    *,
    observed_at: str,
    evidence_ids: tuple[str, ...],
) -> dict[str, object]:
    return {
        "stage_id": stage_id,
        "plan_id": "plan.one",
        "subject_type": "stage",
        "subject_id": stage_id,
        "outcome": "passed",
        "test_evidence_ids": list(evidence_ids),
        "observed_at": observed_at,
    }


def _test_case_record() -> dict[str, object]:
    return {
        "summary": "Completion module test",
        "purpose": "Verify the completion implementation.",
        "definition_status": "active",
        "verifies_criterion_ids": ["requirement.one#criterion.completion"],
        "required_platforms": ["windows"],
        "required_evidence_kinds": ["assertion_report"],
        "target_module_id": "src/asgs/completion.py",
        "inputs": ["plan.one"],
        "expected_outputs": ["completed"],
        "setup": ["prepare the fixture"],
        "fixtures": ["completion project"],
        "assertions": ["the plan is completed"],
        "cleanup": ["remove temp state"],
    }


def _test_binding_record() -> dict[str, object]:
    return {
        "test_case_id": "test_case.one",
        "test_method": "script",
        "paths": ["src/completion_test.py"],
        "supported_platforms": ["windows"],
        "artifact_role": "test_driver",
        "covers_step_ids": [],
        "produces_evidence_kinds": ["assertion_report"],
    }


def _test_evidence_record(evidence_id: str) -> dict[str, object]:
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


def _completion_graph(
    *,
    plan_status: str = "active",
    stage_statuses: tuple[str, str] = ("completed", "completed"),
    stage_results: dict[str, tuple[tuple[str, str, tuple[str, ...]], ...]] | None = None,
    task_statuses: tuple[tuple[str, str, str], ...] = (),
) -> tuple[LoadedRecord, ...]:
    """Requirement + Plan + 2 Stages + StageResults + evidence chain."""
    requirement = _loaded_core_record("Requirement", "requirement.one", _requirement_record())
    plan = _loaded_core_record("Plan", "plan.one", _plan_record(plan_status))
    stage_one = _loaded_core_record(
        "PlanStage", "stage.one", _stage_record("stage.one", stage_statuses[0])
    )
    stage_two = _loaded_core_record(
        "PlanStage", "stage.two", _stage_record("stage.two", stage_statuses[1])
    )
    results: list[LoadedRecord] = []
    for stage_id, result_specs in (stage_results or {}).items():
        for result_id, observed_at, evidence_ids in result_specs:
            results.append(
                _loaded_core_record(
                    "StageResult",
                    result_id,
                    _stage_result_record(
                        result_id, stage_id, observed_at=observed_at, evidence_ids=evidence_ids
                    ),
                )
            )
    tasks = [
        _loaded_core_record("Task", task_id, _task_record(task_id, stage_id, status))
        for task_id, stage_id, status in task_statuses
    ]
    evidence_ids = {
        evidence_id
        for specs in (stage_results or {}).values()
        for _result_id, _observed_at, evidence in specs
        for evidence_id in evidence
    }
    evidence = [
        _loaded_core_record("TestEvidence", evidence_id, _test_evidence_record(evidence_id))
        for evidence_id in sorted(evidence_ids)
    ]
    test_case = _loaded_core_record("ModuleTestCase", "test_case.one", _test_case_record())
    binding = _loaded_core_record("TestBinding", "binding.one", _test_binding_record())
    return (
        requirement,
        plan,
        stage_one,
        stage_two,
        *results,
        *tasks,
        *evidence,
        test_case,
        binding,
    )


def _records_of(*records: LoadedRecord) -> RecordSet:
    return RecordSet({record.record_id: record for record in records})


def _assert_rejected(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    plan_id: str,
    expected_revision: int,
) -> AsgsError:
    with pytest.raises(AsgsError) as caught:
        complete_plan(
            context,
            catalog,
            workspace_id,
            request_id=request_id,
            plan_id=plan_id,
            expected_revision=expected_revision,
        )
    return caught.value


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


def _completion_project(
    tmp_path: Path,
    **graph_kwargs: object,
) -> tuple[Path, ProjectContext, WorkspaceCatalog, object]:
    """A committed core project: Requirement + Plan + completed Stages + results."""
    root = create_git_project(tmp_path, "completion-project", project_name="completion-project")
    _install_core_registry(root)
    records = _completion_graph(**graph_kwargs)
    _write_records(root, records)
    _git(root, "add", ".")
    _git(root, "commit", "-m", "install plan completion fixture records")

    context = load_project_context(root)
    catalog = WorkspaceCatalog(tmp_path / "catalog" / "workspaces.yaml")
    workspace = catalog.attach(root)
    return root, context, catalog, workspace


# -- evidence aggregation ---------------------------------------------------


def test_plan_completion_evidence_unions_and_deduplicates_every_stage_evidence() -> None:
    records = _records_of(
        *_completion_graph(
            stage_results={
                "stage.one": (
                    (
                        "result.stage.one",
                        "2026-08-14T00:00:00Z",
                        ("evidence.one", "evidence.shared"),
                    ),
                ),
                "stage.two": (
                    (
                        "result.stage.two",
                        "2026-08-14T01:00:00Z",
                        ("evidence.two", "evidence.shared"),
                    ),
                ),
            },
        )
    )
    assert plan_completion_evidence(records, "plan.one") == (
        "evidence.one",
        "evidence.shared",
        "evidence.two",
    )


def test_plan_completion_evidence_takes_the_observed_at_latest_result_per_stage() -> None:
    """The minimal §2.3 ③ rule: each Stage contributes its latest-observed_at
    result, so an old result's evidence is not part of the union once a newer
    result exists for the same Stage."""
    records = _records_of(
        *_completion_graph(
            stage_results={
                "stage.one": (
                    ("result.stage.old", "2026-08-12T00:00:00Z", ("evidence.old",)),
                    ("result.stage.new", "2026-08-14T00:00:00Z", ("evidence.new",)),
                ),
                "stage.two": (("result.stage.two", "2026-08-14T01:00:00Z", ("evidence.two",)),),
            },
        )
    )
    assert plan_completion_evidence(records, "plan.one") == ("evidence.new", "evidence.two")


def test_plan_completion_evidence_is_empty_without_any_stage_result() -> None:
    records = _records_of(*_completion_graph(stage_results={}))
    assert plan_completion_evidence(records, "plan.one") == ()


# -- service end-to-end -----------------------------------------------------


def test_complete_plan_green_path_completes_the_plan_and_aggregates_evidence(
    tmp_path: Path,
) -> None:
    root, context, catalog, workspace = _completion_project(
        tmp_path,
        stage_results={
            "stage.one": (
                ("result.stage.one", "2026-08-14T00:00:00Z", ("evidence.one", "evidence.shared")),
            ),
            "stage.two": (
                ("result.stage.two", "2026-08-14T01:00:00Z", ("evidence.two", "evidence.shared")),
            ),
        },
    )
    result = complete_plan(
        context,
        catalog,
        workspace.workspace_id,
        request_id="complete-plan-green",
        plan_id="plan.one",
        expected_revision=1,
    )
    assert result.idempotent is False
    assert tuple(change.operation for change in result.changes) == ("update",)
    assert tuple(change.record_type for change in result.changes) == ("Plan",)
    assert tuple(change.record_id for change in result.changes) == ("plan.one",)

    opened = AsgsApplication.open(root)
    plan = opened.records.by_id["plan.one"]
    assert plan.type == "Plan"
    assert plan.data["execution_status"] == "completed"
    # The reply evidence aggregate is the union of both Stages' evidence.
    assert plan_completion_evidence(opened.records, "plan.one") == (
        "evidence.one",
        "evidence.shared",
        "evidence.two",
    )


def test_complete_plan_replays_idempotently_with_the_original_transaction(
    tmp_path: Path,
) -> None:
    root, context, catalog, workspace = _completion_project(
        tmp_path,
        stage_results={
            "stage.one": (("result.stage.one", "2026-08-14T00:00:00Z", ("evidence.one",)),),
            "stage.two": (("result.stage.two", "2026-08-14T01:00:00Z", ("evidence.two",)),),
        },
    )
    first = complete_plan(
        context,
        catalog,
        workspace.workspace_id,
        request_id="complete-plan-replay",
        plan_id="plan.one",
        expected_revision=1,
    )
    replay = complete_plan(
        context,
        catalog,
        workspace.workspace_id,
        request_id="complete-plan-replay",
        plan_id="plan.one",
        expected_revision=1,
    )
    assert first.idempotent is False
    assert replay.idempotent is True
    assert replay.transaction_id == first.transaction_id
    assert replay.transaction_hash == first.transaction_hash
    assert tuple(change.record_id for change in replay.changes) == ("plan.one",)


def test_complete_plan_rejects_a_stage_that_is_not_completed(tmp_path: Path) -> None:
    root, context, catalog, workspace = _completion_project(
        tmp_path,
        stage_statuses=("active", "completed"),
        stage_results={
            "stage.one": (("result.stage.one", "2026-08-14T00:00:00Z", ("evidence.one",)),),
            "stage.two": (("result.stage.two", "2026-08-14T01:00:00Z", ("evidence.two",)),),
        },
    )
    error = _assert_rejected(
        context,
        catalog,
        workspace.workspace_id,
        request_id="complete-plan-stage-active",
        plan_id="plan.one",
        expected_revision=1,
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION
    assert error.details["stage_id"] == "stage.one"
    assert error.details["reason"] == "stage_not_completed"


def test_complete_plan_rejects_a_stage_without_a_current_valid_result(
    tmp_path: Path,
) -> None:
    root, context, catalog, workspace = _completion_project(
        tmp_path,
        stage_results={
            "stage.two": (("result.stage.two", "2026-08-14T01:00:00Z", ("evidence.two",)),),
        },
    )
    error = _assert_rejected(
        context,
        catalog,
        workspace.workspace_id,
        request_id="complete-plan-no-result",
        plan_id="plan.one",
        expected_revision=1,
    )
    assert error.code is ErrorCode.REFERENCE_VIOLATION
    assert error.details["stage_id"] == "stage.one"
    assert error.details["reason"] == "stage_result_missing"


@pytest.mark.parametrize(
    "plan_status",
    ("not_started", "paused", "blocked", "cancelled"),
)
def test_complete_plan_rejects_a_plan_that_is_not_active(tmp_path: Path, plan_status: str) -> None:
    root, context, catalog, workspace = _completion_project(
        tmp_path,
        plan_status=plan_status,
        stage_results={
            "stage.one": (("result.stage.one", "2026-08-14T00:00:00Z", ("evidence.one",)),),
            "stage.two": (("result.stage.two", "2026-08-14T01:00:00Z", ("evidence.two",)),),
        },
    )
    error = _assert_rejected(
        context,
        catalog,
        workspace.workspace_id,
        request_id=f"complete-plan-{plan_status}",
        plan_id="plan.one",
        expected_revision=1,
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION
    assert error.details["required_command"] == "complete_plan"


def test_complete_plan_cannot_mask_a_planned_task(tmp_path: Path) -> None:
    """The final-state validator refuses a Plan completion that would leave a
    Task unfinished — a Plan status update must never hide remaining work."""
    root, context, catalog, workspace = _completion_project(
        tmp_path,
        stage_results={
            "stage.one": (("result.stage.one", "2026-08-14T00:00:00Z", ("evidence.one",)),),
            "stage.two": (("result.stage.two", "2026-08-14T01:00:00Z", ("evidence.two",)),),
        },
        task_statuses=(("task.one", "stage.one", "planned"),),
    )
    error = _assert_rejected(
        context,
        catalog,
        workspace.workspace_id,
        request_id="complete-plan-masked-task",
        plan_id="plan.one",
        expected_revision=1,
    )
    assert error.code is ErrorCode.INVALID_STATE_TRANSITION


def test_complete_plan_is_not_a_single_record_lifecycle_command() -> None:
    assert "complete_plan" in _COMPLETION_COMMANDS
    assert "complete_plan" not in _LIFECYCLE_COMMANDS


# -- fault injection: process kill then recovery and replay ------------------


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
def test_plan_completion_process_exit_recovers_and_replays_atomically(
    tmp_path: Path, boundary: str
) -> None:
    root, _context, _catalog, workspace = _completion_project(
        tmp_path,
        stage_results={
            "stage.one": (("result.stage.one", "2026-08-14T00:00:00Z", ("evidence.one",)),),
            "stage.two": (("result.stage.two", "2026-08-14T01:00:00Z", ("evidence.two",)),),
        },
    )
    # A clean tree after the fixture commit proves recovery lands on a
    # committed baseline.
    assert _git(root, "status", "--porcelain") == ""

    request_id = f"plan-completion-crash-{boundary}"
    request_document = {
        "workspace_id": str(workspace.workspace_id),
        "request_id": request_id,
        "plan_id": "plan.one",
        "expected_revision": 1,
    }
    request_path = tmp_path / "plan-completion-request.json"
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

    replayed = _run_driver("replay", root, request_path)
    _assert_returncode(replayed, 0, action="replay", boundary=boundary)
    replay_result = _load_json_stdout(replayed)
    assert replay_result["action"] == "replay"
    assert _MCP_ID.fullmatch(str(replay_result["transaction_id"]))
    assert _HASH.fullmatch(str(replay_result["transaction_hash"]))
    assert replay_result["idempotent"] is True
    assert replay_result["recovered_transactions"] == []
    changes = replay_result["changes"]
    assert type(changes) is list
    assert tuple(change["operation"] for change in changes) == ("update",)
    assert tuple(change["record_type"] for change in changes) == ("Plan",)
    assert tuple(change["record_id"] for change in changes) == ("plan.one",)

    # The completed Plan is durable and readable with the completion state.
    opened = AsgsApplication.open(root)
    plan = opened.records.by_id["plan.one"]
    assert plan.type == "Plan"
    assert plan.data["execution_status"] == "completed"
    assert (root / ".agent-state" / "records" / "plans" / "plan.one.yaml").is_file()
