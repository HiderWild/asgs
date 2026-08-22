"""extreme_start: CAS, frozen dependency inputs, atomic activation (Phase 6B B3).

``extreme_start`` is the closed extreme activation of the B2 preparation:
under the workspace write lock it CAS-checks the preparation revision,
requires ``ready``, computes the B1 extreme claim set, freezes one
``WorkerAssignment`` per claimed Stage (every direct dependency exactly once:
a current-valid result, or a bound mock for a non-forbidden consumer), writes
the StartAction document, and advances the preparation to ``starting``; the
one record transaction then activates the claimed Stages ``planned → active``
through the shared frontier validator, and the executable bindings dispatch
through A3's scheduler outside the lock.  A failed record transaction marks
the action ``failed`` and repairs the preparation, leaving no Stage changed.

The frozen assignment is authoritative at completion: ``complete_stage`` reads
the latest action claiming the Stage inside its lock and writes
``StageResult.dependency_inputs`` item-for-item identical to the assignment —
a Stage without an assignment (an ordinary start) keeps the ordinary,
field-less result, so the normal completion path is untouched.

These tests drive the full service chain against a real strict-core project
(the workspace write lock, the local-store CAS and the v3 journal all run on
disk), plus the white-box freeze branches and the registered
``validate_dependency_inputs`` structure validator.
"""

from __future__ import annotations

from collections.abc import Mapping
from importlib.resources import files
from pathlib import Path
import hashlib
import re
import subprocess

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.application import AsgsApplication
from asgs.core_records.completion_service import (
    _stage_current_valid_result,
    complete_stage,
)
from asgs.core_records.models import CoreMutationContext
from asgs.core_records.validation import validate_core_final_record_set, validate_dependency_inputs
from asgs.errors import AsgsError, ErrorCode
from asgs.execution.scheduler import start_frontier
from asgs.extreme.models import (
    DependencyInput,
    ExtremePreparationError,
    PreparationView,
)
from asgs.extreme.service import (
    _frozen_worker_assignments,
    _plan_stage_graph,
    _start_action_id,
    extreme_add_mock,
    extreme_prepare,
    extreme_start,
)
from asgs.extreme.store import ExtremePreparationStore
from asgs.local_store.store import LocalStore
from asgs.project import ProjectContext, load_project_context
from asgs.records import LoadedRecord, RecordSet, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.meta import thaw_json
from asgs.records.path_policy import canonical_record_repo_path
from asgs.schema.models import Registry
from asgs.schema.registry import load_registry_bytes
from asgs.transactions.locking import record_revision
from asgs.workspaces import WorkspaceCatalog
from tests.conftest import create_git_project

_TXN = "mcp-" + "a" * 64
_MCP_ID = re.compile(r"^mcp-[0-9a-f]{64}$")

#: The design §7 linear example A→B→C(禁止)→D→E, matching B1/B2's tests.
_LINEAR_STAGES: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    ("stage.a", (), False),
    ("stage.b", ("stage.a",), False),
    ("stage.c", ("stage.b",), True),
    ("stage.d", ("stage.c",), False),
    ("stage.e", ("stage.d",), False),
)


def _registry() -> Registry:
    package = files("asgs.templates.core_registry")
    return load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )


def _loaded_core_record(
    record_type: str, record_id: str, fields: dict[str, object]
) -> LoadedRecord:
    registry = _registry()
    data = with_record_meta(
        {"id": record_id, "type": record_type, **fields},
        1,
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


def _git(root: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=root,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        timeout=60,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return completed.stdout


def _requirement_fields() -> dict[str, object]:
    return {
        "summary": "Extreme start",
        "description": "Validate the extreme start activation.",
        "request_type": "new_feature",
        "request_details": {
            "request_type": "new_feature",
            "desired_behavior": "The extreme frontier activates atomically on frozen inputs.",
            "affected_users": ["maintainers"],
        },
        "user_stories": [
            {
                "story_id": "story.extreme",
                "actor": "coordinator",
                "situation": "the frontier is prepared",
                "action": "starts it",
                "expected_result": "the claimed stages run on frozen dependency inputs",
            }
        ],
        "acceptance_criteria": [
            {
                "criterion_id": "criterion.extreme",
                "description": "The activation is atomic and the inputs frozen.",
                "verification_method": "module_test",
                "required_evidence_kinds": ["assertion_report"],
            }
        ],
        "must_not_happen": [],
        "must_not_change": [],
        "lifecycle_status": "active",
    }


def _plan_fields(*, execution_status: str = "active") -> dict[str, object]:
    return {
        "summary": "Extreme plan",
        "description": "The plan whose frontier starts early.",
        "requirement_ids": ["requirement.one"],
        "included_components": [],
        "included_paths": ["src/**"],
        "included_behaviors": [],
        "excluded_components": [],
        "excluded_paths": [],
        "excluded_behaviors": [],
        "execution_status": execution_status,
    }


def _stage_fields(
    stage_id: str,
    plan_id: str,
    *,
    depends_on: tuple[str, ...],
    speculative: bool,
    status: str = "planned",
    entry_conditions: tuple[str, ...] = (),
) -> dict[str, object]:
    fields: dict[str, object] = {
        "plan_id": plan_id,
        "ordinal": 1,
        "summary": f"Stage {stage_id}",
        "description": "The stage that starts.",
        "status": status,
        "depends_on_stage_ids": list(depends_on),
        "entry_conditions": list(entry_conditions),
        "expected_results": [],
        "completion_conditions": ["The focused verification passes."],
    }
    if speculative:
        fields["speculative_start_forbidden"] = True
    return fields


def _task_fields(task_id: str, stage_id: str) -> dict[str, object]:
    return {
        "stage_id": stage_id,
        "summary": f"Task {task_id}",
        "description": f"The implementation for {task_id}.",
        "status": "active",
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


def _evidence() -> LoadedRecord:
    return _loaded_core_record(
        "TestEvidence",
        "evidence.one",
        {
            "test_case_id": "moduletestcase.one",
            "test_binding_id": "testbinding.one",
            "test_case_definition_digest": "sha256:" + "1" * 64,
            "test_binding_definition_digest": "sha256:" + "2" * 64,
            "tested_commit": "a" * 40,
            "tested_tree_digest": "sha256:" + "3" * 64,
            "outcome": "passed",
            "evidence_kind": "assertion_report",
            "observed_at": "2026-08-15T00:00:00Z",
        },
    )


def _test_case() -> LoadedRecord:
    return _loaded_core_record(
        "ModuleTestCase",
        "moduletestcase.one",
        {
            "summary": "Extreme start gate test",
            "purpose": "Produce evidence for the extreme completion.",
            "definition_status": "active",
            "verifies_criterion_ids": ["requirement.one#criterion.extreme"],
            "required_platforms": ["windows"],
            "required_evidence_kinds": ["assertion_report"],
            "target_module_id": "asgs.extreme",
            "inputs": ["a frontier"],
            "expected_outputs": ["an activation"],
            "setup": ["seed the fixture"],
            "fixtures": ["tests/fixtures/extreme.yaml"],
            "assertions": ["the frontier activates"],
            "cleanup": ["remove artifacts"],
        },
    )


def _test_binding() -> LoadedRecord:
    return _loaded_core_record(
        "TestBinding",
        "testbinding.one",
        {
            "test_case_id": "moduletestcase.one",
            "test_method": "framework_test",
            "runner_id": "pytest",
            "paths": ["tests/test_extreme.py"],
            "supported_platforms": ["windows"],
            "artifact_role": "source_test",
            "covers_step_ids": [],
            "produces_evidence_kinds": ["assertion_report"],
        },
    )


def _stage_result_record(
    result_id: str,
    stage_id: str,
    *,
    observed_at: str = "2026-08-14T00:00:00Z",
    dependency_inputs: object | None = None,
) -> LoadedRecord:
    fields: dict[str, object] = {
        "stage_id": stage_id,
        "plan_id": "plan.one",
        "subject_type": "stage",
        "subject_id": stage_id,
        "outcome": "passed",
        "test_evidence_ids": ["evidence.one"],
        "observed_at": observed_at,
    }
    if dependency_inputs is not None:
        fields["dependency_inputs"] = dependency_inputs
    return _loaded_core_record("StageResult", result_id, fields)


def _linear_records(
    *, stage_status: str = "planned", plan_status: str = "active"
) -> tuple[LoadedRecord, ...]:
    return (
        _loaded_core_record("Requirement", "requirement.one", _requirement_fields()),
        _loaded_core_record("Plan", "plan.one", _plan_fields(execution_status=plan_status)),
        *(
            _loaded_core_record(
                "PlanStage",
                stage_id,
                _stage_fields(
                    stage_id,
                    "plan.one",
                    depends_on=depends_on,
                    speculative=speculative,
                    status=stage_status,
                ),
            )
            for stage_id, depends_on, speculative in _LINEAR_STAGES
        ),
        _loaded_core_record("Task", "task.b", _task_fields("task.b", "stage.b")),
        _loaded_core_record("Task", "task.c", _task_fields("task.c", "stage.c")),
        _loaded_core_record("Task", "task.d", _task_fields("task.d", "stage.d")),
        _evidence(),
        _test_case(),
        _test_binding(),
    )


def _extreme_project(
    tmp_path: Path, *, extreme_parallel: bool = True
) -> tuple[Path, ProjectContext, LocalStore, WorkspaceCatalog, object]:
    """A committed strict-core project with the extreme capability opt-in."""
    root = create_git_project(
        tmp_path, "extreme-start-project", project_name="extreme-start-project"
    )
    manifest_path = root / ".asgs.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert isinstance(manifest, Mapping)
    manifest["extreme_parallel"] = extreme_parallel
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=True), encoding="utf-8")
    _install_core_registry(root)
    _write_records(root, _linear_records())
    _git(root, "add", ".")
    _git(root, "commit", "-m", "install extreme start fixture records")
    context = load_project_context(root)
    catalog = WorkspaceCatalog(tmp_path / "catalog" / "workspaces.yaml")
    workspace = catalog.attach(root)
    return root, context, LocalStore(context.state_root), catalog, workspace


def _ready_linear_preparation(
    context: ProjectContext, local_store: LocalStore
) -> tuple[PreparationView, dict[str, str]]:
    """Prepare the linear plan and bind every mock gap; returns (view, digests)."""
    extreme_prepare(context, local_store, plan_id="plan.one")
    digests: dict[str, str] = {}
    for consumer, dependency, payload in (
        ("stage.b", "stage.a", _MOCK_PAYLOAD),
        ("stage.d", "stage.c", _MOCK_PAYLOAD_C),
        ("stage.e", "stage.d", _MOCK_PAYLOAD_E),
    ):
        view = extreme_add_mock(
            context,
            local_store,
            preparation_id="plan.one",
            consumer_stage_id=consumer,
            dependency_stage_id=dependency,
            payload=payload,
        )
        digests[(consumer, dependency)] = _expected_digest(payload)
    assert view.status == "ready"
    return view, digests


def _action_file(context: ProjectContext, action_id: str) -> Path:
    return context.state_root / "local" / "extreme" / "actions" / f"{action_id}.yaml"


def _canonical_payload_bytes(payload: Mapping[str, object]) -> bytes:
    return yaml.safe_dump(payload, allow_unicode=True, sort_keys=True).encode("utf-8")


def _expected_digest(payload: Mapping[str, object]) -> str:
    return hashlib.sha256(_canonical_payload_bytes(payload)).hexdigest()


_MOCK_PAYLOAD: dict[str, object] = {"type": "stage_result_stub", "outcome": "passed"}
_MOCK_PAYLOAD_C: dict[str, object] = {
    "type": "stage_result_stub",
    "outcome": "passed",
    "contract": "contract.c",
}
_MOCK_PAYLOAD_E: dict[str, object] = {
    "type": "stage_result_stub",
    "outcome": "passed",
    "evidence": "evidence.e",
}


def _complete(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: object,
    *,
    request_id: str,
    stage_id: str,
    expected_revision: int,
    result_id: str,
) -> None:
    complete_stage(
        context,
        catalog,
        workspace_id,  # type: ignore[arg-type]
        request_id=request_id,
        stage_id=stage_id,
        expected_revision=expected_revision,
        result_id=result_id,
        outcome="passed",
        test_evidence_ids=["evidence.one"],
        observed_at="2026-08-15T01:00:00Z",
    )


def _stage_revision(root: Path, stage_id: str) -> int:
    return record_revision(AsgsApplication.open(root).records.by_id[stage_id].data)


def _thawed(record: LoadedRecord) -> dict[str, object]:
    """The record data as plain JSON (the loader freezes lists and mappings)."""
    thawed = thaw_json(record.data)
    assert isinstance(thawed, dict)
    return thawed


# -- gating / CAS / preconditions ---------------------------------------------


def test_extreme_start_requires_the_extreme_capability(tmp_path: Path) -> None:
    _root, context, _local_store, catalog, workspace = _extreme_project(
        tmp_path, extreme_parallel=False
    )

    with pytest.raises(ExtremePreparationError) as caught:
        extreme_start(
            context,
            catalog,
            workspace.workspace_id,  # type: ignore[union-attr]
            request_id="extreme-start-gated",
            plan_id="plan.one",
            preparation_id="plan.one",
            expected_preparation_revision=0,
        )
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details.get("reason") == "extreme_parallel_not_enabled"


def test_extreme_start_rejects_a_missing_preparation(tmp_path: Path) -> None:
    _root, context, _local_store, catalog, workspace = _extreme_project(tmp_path)

    with pytest.raises(ExtremePreparationError) as caught:
        extreme_start(
            context,
            catalog,
            workspace.workspace_id,  # type: ignore[union-attr]
            request_id="extreme-start-missing",
            plan_id="plan.one",
            preparation_id="plan.one",
            expected_preparation_revision=0,
        )
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details.get("reason") == "preparation_not_found"


def test_extreme_start_cas_rejects_a_stale_preparation_revision(tmp_path: Path) -> None:
    _root, context, local_store, catalog, workspace = _extreme_project(tmp_path)
    extreme_prepare(context, local_store, plan_id="plan.one")
    extreme_add_mock(
        context,
        local_store,
        preparation_id="plan.one",
        consumer_stage_id="stage.b",
        dependency_stage_id="stage.a",
        payload=_MOCK_PAYLOAD,
    )

    with pytest.raises(ExtremePreparationError) as caught:
        extreme_start(
            context,
            catalog,
            workspace.workspace_id,  # type: ignore[union-attr]
            request_id="extreme-start-stale",
            plan_id="plan.one",
            preparation_id="plan.one",
            expected_preparation_revision=0,
        )
    assert caught.value.code is ErrorCode.REVISION_CONFLICT
    assert caught.value.details.get("expected") == 0
    assert caught.value.details.get("actual") == 1


def test_extreme_start_rejects_a_preparation_that_is_not_ready(tmp_path: Path) -> None:
    _root, context, local_store, catalog, workspace = _extreme_project(tmp_path)
    extreme_prepare(context, local_store, plan_id="plan.one")

    with pytest.raises(ExtremePreparationError) as caught:
        extreme_start(
            context,
            catalog,
            workspace.workspace_id,  # type: ignore[union-attr]
            request_id="extreme-start-not-ready",
            plan_id="plan.one",
            preparation_id="plan.one",
            expected_preparation_revision=0,
        )
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details.get("reason") == "preparation_not_ready"


def test_extreme_start_rejects_a_plan_that_is_not_active(tmp_path: Path) -> None:
    root, context, local_store, catalog, workspace = _extreme_project(tmp_path)
    _ready_linear_preparation(context, local_store)
    _write_records(
        root,
        (_loaded_core_record("Plan", "plan.one", _plan_fields(execution_status="not_started")),),
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "deactivate the plan fixture")

    with pytest.raises(ExtremePreparationError) as caught:
        extreme_start(
            context,
            catalog,
            workspace.workspace_id,  # type: ignore[union-attr]
            request_id="extreme-start-inactive",
            plan_id="plan.one",
            preparation_id="plan.one",
            expected_preparation_revision=3,
        )
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details.get("reason") == "plan_not_active"
    # Fail-fast: no action document and no preparation transition were written.
    assert not (context.state_root / "local" / "extreme" / "actions").exists()
    preparation = ExtremePreparationStore(local_store, context.state_root).get_preparation(
        "plan.one"
    )
    assert preparation is not None
    assert preparation.status == "ready"
    assert preparation.revision == 3


# -- the happy activation: claims, freeze, atomic bundle -----------------------


def test_extreme_start_activates_the_claim_set_with_frozen_assignments(
    tmp_path: Path,
) -> None:
    root, context, local_store, catalog, workspace = _extreme_project(tmp_path)
    view, digests = _ready_linear_preparation(context, local_store)

    result = extreme_start(
        context,
        catalog,
        workspace.workspace_id,  # type: ignore[union-attr]
        request_id="extreme-start-1",
        plan_id="plan.one",
        preparation_id="plan.one",
        expected_preparation_revision=view.revision,
    )

    assert result.empty_frontier is False
    assert result.idempotent is False
    assert _MCP_ID.fullmatch(result.transaction_id)
    assert result.transaction_hash is not None
    assert result.start_action_id.startswith("action.")
    assert result.preparation_id == "plan.one"
    assert result.preparation_revision == view.revision
    # The forbidden Stage is never claimed without a real result (design §14);
    # B, D and E are mock-bound; A is dependency-free.
    assert result.claimed_stage_ids == ("stage.a", "stage.b", "stage.d", "stage.e")
    assert result.activated_stage_ids == ("stage.a", "stage.b", "stage.d", "stage.e")
    assert result.binding_results == ()
    assert result.errors == ()

    by_stage = {
        assignment.consumer_stage_id: assignment for assignment in result.worker_assignments
    }
    assert set(by_stage) == {"stage.a", "stage.b", "stage.d", "stage.e"}
    assert by_stage["stage.a"].status_before == "planned"
    assert by_stage["stage.a"].dependency_inputs == ()
    assert by_stage["stage.b"].dependency_inputs == (
        DependencyInput(
            dependency_stage_id="stage.a",
            source="mock",
            mock_digest=digests[("stage.b", "stage.a")],
        ),
    )
    assert by_stage["stage.d"].dependency_inputs == (
        DependencyInput(
            dependency_stage_id="stage.c",
            source="mock",
            mock_digest=digests[("stage.d", "stage.c")],
        ),
    )
    assert by_stage["stage.e"].dependency_inputs == (
        DependencyInput(
            dependency_stage_id="stage.d",
            source="mock",
            mock_digest=digests[("stage.e", "stage.d")],
        ),
    )

    # The stages are active in the committed snapshot; C stays planned.
    opened = AsgsApplication.open(root)
    for stage_id in ("stage.a", "stage.b", "stage.d", "stage.e"):
        assert opened.records.by_id[stage_id].data["status"] == "active"
    assert opened.records.by_id["stage.c"].data["status"] == "planned"

    # The action document is durable and the preparation advanced to starting.
    action_data = yaml.safe_load(
        _action_file(context, result.start_action_id).read_text(encoding="utf-8")
    )
    assert isinstance(action_data, Mapping)
    assert action_data["schema"] == "asgs-local-extreme-start-action/v1"
    assert action_data["status"] == "running"
    assert action_data["claimed_stage_ids"] == ["stage.a", "stage.b", "stage.d", "stage.e"]
    preparation = ExtremePreparationStore(local_store, context.state_root).get_preparation(
        "plan.one"
    )
    assert preparation is not None
    assert preparation.status == "starting"
    assert preparation.revision == view.revision + 1

    # Stage-internal tasks cannot bypass: the forbidden Stage's task stays out
    # of the allowed set (B2) and the Stage itself is never claimed (B3).
    open_view = extreme_prepare(context, local_store, plan_id="plan.one")
    assert "task.c" not in open_view.allowed_task_ids
    assert "stage.c" not in result.claimed_stage_ids


def test_extreme_start_binds_a_real_result_when_the_dependency_is_completed(
    tmp_path: Path,
) -> None:
    root = create_git_project(
        tmp_path, "extreme-result-project", project_name="extreme-result-project"
    )
    manifest_path = root / ".asgs.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert isinstance(manifest, Mapping)
    manifest["extreme_parallel"] = True
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=True), encoding="utf-8")
    _install_core_registry(root)
    _write_records(
        root,
        (
            _loaded_core_record("Requirement", "requirement.one", _requirement_fields()),
            _loaded_core_record("Plan", "plan.one", _plan_fields()),
            _loaded_core_record(
                "PlanStage",
                "stage.a",
                _stage_fields(
                    "stage.a", "plan.one", depends_on=(), speculative=False, status="completed"
                ),
            ),
            _loaded_core_record(
                "PlanStage",
                "stage.b",
                _stage_fields("stage.b", "plan.one", depends_on=("stage.a",), speculative=False),
            ),
            _loaded_core_record(
                "PlanStage",
                "stage.c",
                _stage_fields("stage.c", "plan.one", depends_on=("stage.b",), speculative=True),
            ),
            _loaded_core_record(
                "PlanStage",
                "stage.d",
                _stage_fields("stage.d", "plan.one", depends_on=("stage.c",), speculative=False),
            ),
            _loaded_core_record(
                "PlanStage",
                "stage.e",
                _stage_fields("stage.e", "plan.one", depends_on=("stage.d",), speculative=False),
            ),
            _loaded_core_record("Task", "task.b", _task_fields("task.b", "stage.b")),
            _loaded_core_record("Task", "task.d", _task_fields("task.d", "stage.d")),
            _stage_result_record("result.stage.a", "stage.a"),
            _evidence(),
            _test_case(),
            _test_binding(),
        ),
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "install completed-upstream fixture records")
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)
    catalog = WorkspaceCatalog(tmp_path / "catalog" / "workspaces.yaml")
    workspace = catalog.attach(root)

    view = extreme_prepare(context, local_store, plan_id="plan.one")
    assert view.status == "repair_needed"
    for consumer, dependency, payload in (
        ("stage.d", "stage.c", _MOCK_PAYLOAD_C),
        ("stage.e", "stage.d", _MOCK_PAYLOAD_E),
    ):
        view = extreme_add_mock(
            context,
            local_store,
            preparation_id="plan.one",
            consumer_stage_id=consumer,
            dependency_stage_id=dependency,
            payload=payload,
        )
    assert view.status == "ready"

    result = extreme_start(
        context,
        catalog,
        workspace.workspace_id,  # type: ignore[union-attr]
        request_id="extreme-start-real-result",
        plan_id="plan.one",
        preparation_id="plan.one",
        expected_preparation_revision=view.revision,
    )

    # A is completed, C forbidden: only B, D and E are claimed.
    assert result.claimed_stage_ids == ("stage.b", "stage.d", "stage.e")
    b_assignment = next(
        assignment
        for assignment in result.worker_assignments
        if assignment.consumer_stage_id == "stage.b"
    )
    # The completed dependency freezes as source=result, not as a mock.
    assert b_assignment.dependency_inputs == (
        DependencyInput(dependency_stage_id="stage.a", source="result", result_id="result.stage.a"),
    )
    _complete(
        context,
        catalog,
        workspace.workspace_id,
        request_id="complete-b-real",
        stage_id="stage.b",
        expected_revision=_stage_revision(root, "stage.b"),
        result_id="result.stage.b",
    )
    opened = AsgsApplication.open(root)
    result_record = opened.records.by_id["result.stage.b"]
    assert _thawed(result_record).get("dependency_inputs") == [
        {"dependency_stage_id": "stage.a", "source": "result", "result_id": "result.stage.a"}
    ]


def test_extreme_start_empty_claim_set_is_a_successful_noop(tmp_path: Path) -> None:
    root = create_git_project(
        tmp_path, "extreme-empty-project", project_name="extreme-empty-project"
    )
    manifest_path = root / ".asgs.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert isinstance(manifest, Mapping)
    manifest["extreme_parallel"] = True
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=True), encoding="utf-8")
    _install_core_registry(root)
    _write_records(
        root,
        (
            _loaded_core_record("Requirement", "requirement.one", _requirement_fields()),
            _loaded_core_record("Plan", "plan.one", _plan_fields()),
            # A completed with a real result; B entry-conditions pending (never
            # entry-ready); C forbidden and still waiting for B's real result.
            _loaded_core_record(
                "PlanStage",
                "stage.a",
                _stage_fields(
                    "stage.a", "plan.one", depends_on=(), speculative=False, status="completed"
                ),
            ),
            _loaded_core_record(
                "PlanStage",
                "stage.b",
                _stage_fields(
                    "stage.b",
                    "plan.one",
                    depends_on=("stage.a",),
                    speculative=False,
                    entry_conditions=("operator approval",),
                ),
            ),
            _loaded_core_record(
                "PlanStage",
                "stage.c",
                _stage_fields("stage.c", "plan.one", depends_on=("stage.b",), speculative=True),
            ),
            _stage_result_record("result.stage.a", "stage.a"),
            _evidence(),
            _test_case(),
            _test_binding(),
        ),
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "install empty-frontier fixture records")
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)
    catalog = WorkspaceCatalog(tmp_path / "catalog" / "workspaces.yaml")
    workspace = catalog.attach(root)

    view = extreme_prepare(context, local_store, plan_id="plan.one")
    # The only issue is C waiting for B; no mock gap, so the preparation is
    # ready with an empty extreme claim set.
    assert view.status == "ready"

    result = extreme_start(
        context,
        catalog,
        workspace.workspace_id,  # type: ignore[union-attr]
        request_id="extreme-start-empty",
        plan_id="plan.one",
        preparation_id="plan.one",
        expected_preparation_revision=view.revision,
    )

    assert result.empty_frontier is True
    assert result.claimed_stage_ids == ()
    assert result.activated_stage_ids == ()
    assert result.worker_assignments == ()
    # No action, no preparation transition, no stage change.
    assert not (context.state_root / "local" / "extreme" / "actions").exists()
    preparation = ExtremePreparationStore(local_store, context.state_root).get_preparation(
        "plan.one"
    )
    assert preparation is not None
    assert preparation.status == "ready"
    assert preparation.revision == view.revision
    opened = AsgsApplication.open(root)
    assert opened.records.by_id["stage.b"].data["status"] == "planned"
    assert opened.records.by_id["stage.c"].data["status"] == "planned"


# -- the freeze branches (white-box) -------------------------------------------


def test_freeze_rejects_a_forbidden_claimed_stage(tmp_path: Path) -> None:
    root, context, local_store, _catalog, _workspace = _extreme_project(tmp_path)
    view = extreme_prepare(context, local_store, plan_id="plan.one")
    opened = AsgsApplication.open(root)
    graph = _plan_stage_graph(opened.records)

    with pytest.raises(ExtremePreparationError) as caught:
        _frozen_worker_assignments(opened.records, graph, view, ("stage.c",))
    assert caught.value.code is ErrorCode.SPECULATIVE_START_FORBIDDEN
    assert caught.value.details.get("stage_id") == "stage.c"
    assert caught.value.details.get("dependency_stage_id") == "stage.b"


def test_freeze_rejects_a_claimed_stage_without_result_or_mock(tmp_path: Path) -> None:
    root, context, local_store, _catalog, _workspace = _extreme_project(tmp_path)
    view = extreme_prepare(context, local_store, plan_id="plan.one")
    opened = AsgsApplication.open(root)
    graph = _plan_stage_graph(opened.records)

    with pytest.raises(ExtremePreparationError) as caught:
        _frozen_worker_assignments(opened.records, graph, view, ("stage.b",))
    assert caught.value.code is ErrorCode.MOCK_UNAVAILABLE
    assert caught.value.details.get("stage_id") == "stage.b"
    assert caught.value.details.get("dependency_stage_id") == "stage.a"


# -- frozen inputs are authoritative at completion -----------------------------


def test_completed_stage_results_match_the_frozen_assignments_item_wise(
    tmp_path: Path,
) -> None:
    root, context, local_store, catalog, workspace = _extreme_project(tmp_path)
    view, digests = _ready_linear_preparation(context, local_store)
    result = extreme_start(
        context,
        catalog,
        workspace.workspace_id,  # type: ignore[union-attr]
        request_id="extreme-start-2",
        plan_id="plan.one",
        preparation_id="plan.one",
        expected_preparation_revision=view.revision,
    )

    for stage_id, result_id in (
        ("stage.a", "result.stage.a"),
        ("stage.b", "result.stage.b"),
        ("stage.d", "result.stage.d"),
        ("stage.e", "result.stage.e"),
    ):
        _complete(
            context,
            catalog,
            workspace.workspace_id,
            request_id=f"complete-{stage_id}",
            stage_id=stage_id,
            expected_revision=_stage_revision(root, stage_id),
            result_id=result_id,
        )

    opened = AsgsApplication.open(root)
    expected_inputs = {
        "stage.a": [],
        "stage.b": [
            {
                "dependency_stage_id": "stage.a",
                "source": "mock",
                "mock_digest": digests[("stage.b", "stage.a")],
            }
        ],
        "stage.d": [
            {
                "dependency_stage_id": "stage.c",
                "source": "mock",
                "mock_digest": digests[("stage.d", "stage.c")],
            }
        ],
        "stage.e": [
            {
                "dependency_stage_id": "stage.d",
                "source": "mock",
                "mock_digest": digests[("stage.e", "stage.d")],
            }
        ],
    }
    for stage_id, expected in expected_inputs.items():
        record = opened.records.by_id[f"result.{stage_id}"]
        assert _thawed(record).get("dependency_inputs") == expected
        # Item-wise equality with the frozen assignment of the same Stage.
        assignment = next(
            item for item in result.worker_assignments if item.consumer_stage_id == stage_id
        )
        assert [entry.to_data() for entry in assignment.dependency_inputs] == expected


def test_frozen_inputs_are_not_hot_swapped_by_a_later_preparation_change(
    tmp_path: Path,
) -> None:
    root, context, local_store, catalog, workspace = _extreme_project(tmp_path)
    view, digests = _ready_linear_preparation(context, local_store)
    result = extreme_start(
        context,
        catalog,
        workspace.workspace_id,  # type: ignore[union-attr]
        request_id="extreme-start-3",
        plan_id="plan.one",
        preparation_id="plan.one",
        expected_preparation_revision=view.revision,
    )
    action_path = _action_file(context, result.start_action_id)
    action_bytes_before = action_path.read_bytes()

    # A later attempt to change the bound edge's payload is rejected, and the
    # frozen action document is byte-identical afterwards (no hot-swap).
    with pytest.raises(ExtremePreparationError) as caught:
        extreme_add_mock(
            context,
            local_store,
            preparation_id="plan.one",
            consumer_stage_id="stage.b",
            dependency_stage_id="stage.a",
            payload={"type": "stage_result_stub", "outcome": "failed"},
        )
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details.get("reason") == "mock_already_bound"
    assert action_path.read_bytes() == action_bytes_before

    # The completed StageResult still binds the ORIGINAL frozen digest.
    _complete(
        context,
        catalog,
        workspace.workspace_id,
        request_id="complete-b-frozen",
        stage_id="stage.b",
        expected_revision=_stage_revision(root, "stage.b"),
        result_id="result.stage.b",
    )
    opened = AsgsApplication.open(root)
    assert _thawed(opened.records.by_id["result.stage.b"]).get("dependency_inputs") == [
        {
            "dependency_stage_id": "stage.a",
            "source": "mock",
            "mock_digest": digests[("stage.b", "stage.a")],
        }
    ]


def test_mock_started_stage_completes_ordinarily_and_is_not_invalidated(
    tmp_path: Path,
) -> None:
    root, context, local_store, catalog, workspace = _extreme_project(tmp_path)
    view, _digests = _ready_linear_preparation(context, local_store)
    extreme_start(
        context,
        catalog,
        workspace.workspace_id,  # type: ignore[union-attr]
        request_id="extreme-start-4",
        plan_id="plan.one",
        preparation_id="plan.one",
        expected_preparation_revision=view.revision,
    )

    _complete(
        context,
        catalog,
        workspace.workspace_id,
        request_id="complete-b-mock",
        stage_id="stage.b",
        expected_revision=_stage_revision(root, "stage.b"),
        result_id="result.stage.b",
    )
    opened = AsgsApplication.open(root)
    assert opened.records.by_id["stage.b"].data["status"] == "completed"
    result_record = opened.records.by_id["result.stage.b"]
    assert result_record.data["outcome"] == "passed"
    # An ordinary completion: no mock_finished state anywhere in the result.
    assert "mock_finished" not in result_record.data
    assert opened.records.by_id["stage.b"].data.get("status") != "mock_finished"

    # The real upstream later differs from the mock: A completes with its own
    # real result, yet B's result stays current-valid — no auto-invalidation.
    _complete(
        context,
        catalog,
        workspace.workspace_id,
        request_id="complete-a-real",
        stage_id="stage.a",
        expected_revision=_stage_revision(root, "stage.a"),
        result_id="result.stage.a",
    )
    opened = AsgsApplication.open(root)
    assert opened.records.by_id["stage.a"].data["status"] == "completed"
    assert _stage_current_valid_result(opened.records, "stage.b") is not None
    assert _stage_current_valid_result(opened.records, "stage.b").record_id == "result.stage.b"
    assert opened.records.by_id["stage.b"].data["status"] == "completed"


def test_forbidden_stage_waits_for_the_ordinary_result_and_completes_without_inputs(
    tmp_path: Path,
) -> None:
    root, context, local_store, catalog, workspace = _extreme_project(tmp_path)
    view, _digests = _ready_linear_preparation(context, local_store)
    extreme_start(
        context,
        catalog,
        workspace.workspace_id,  # type: ignore[union-attr]
        request_id="extreme-start-5",
        plan_id="plan.one",
        preparation_id="plan.one",
        expected_preparation_revision=view.revision,
    )
    # B completes on its frozen mock input (an ordinary completion).
    _complete(
        context,
        catalog,
        workspace.workspace_id,
        request_id="complete-b",
        stage_id="stage.b",
        expected_revision=_stage_revision(root, "stage.b"),
        result_id="result.stage.b",
    )

    # C sees B's ordinary result and starts through the NORMAL scheduler
    # (mixed mode, §17 未定点 5): C was never extreme-claimed.
    started = start_frontier(
        context,
        catalog,
        workspace.workspace_id,  # type: ignore[arg-type]
        request_id="frontier-c",
        plan_id="plan.one",
    )
    assert started.activated_stage_ids == ("stage.c",)
    _complete(
        context,
        catalog,
        workspace.workspace_id,
        request_id="complete-c",
        stage_id="stage.c",
        expected_revision=_stage_revision(root, "stage.c"),
        result_id="result.stage.c",
    )
    opened = AsgsApplication.open(root)
    assert opened.records.by_id["stage.c"].data["status"] == "completed"
    # No frozen assignment exists for C: the result carries no field.
    assert "dependency_inputs" not in opened.records.by_id["result.stage.c"].data


def test_normal_completion_without_an_assignment_has_no_dependency_inputs(
    tmp_path: Path,
) -> None:
    # A plain project with no extreme objects at all: the ordinary completion
    # path writes a field-less StageResult (zero regression).
    root = create_git_project(tmp_path, "plain-project", project_name="plain-project")
    _install_core_registry(root)
    _write_records(
        root,
        (
            _loaded_core_record("Requirement", "requirement.one", _requirement_fields()),
            _loaded_core_record("Plan", "plan.one", _plan_fields()),
            _loaded_core_record(
                "PlanStage",
                "stage.one",
                _stage_fields(
                    "stage.one", "plan.one", depends_on=(), speculative=False, status="active"
                ),
            ),
            _evidence(),
            _test_case(),
            _test_binding(),
        ),
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "install plain completion fixture records")
    context = load_project_context(root)
    catalog = WorkspaceCatalog(tmp_path / "catalog" / "workspaces.yaml")
    workspace = catalog.attach(root)

    _complete(
        context,
        catalog,
        workspace.workspace_id,
        request_id="complete-plain",
        stage_id="stage.one",
        expected_revision=1,
        result_id="result.stage.one",
    )
    opened = AsgsApplication.open(root)
    assert opened.records.by_id["result.stage.one"].data.get("dependency_inputs") is None
    assert "dependency_inputs" not in opened.records.by_id["result.stage.one"].data


# -- idempotency and atomicity -------------------------------------------------


def test_extreme_start_is_idempotent_for_the_same_request(tmp_path: Path) -> None:
    root, context, local_store, catalog, workspace = _extreme_project(tmp_path)
    view, _digests = _ready_linear_preparation(context, local_store)
    request_id = "extreme-start-retry"

    first = extreme_start(
        context,
        catalog,
        workspace.workspace_id,  # type: ignore[union-attr]
        request_id=request_id,
        plan_id="plan.one",
        preparation_id="plan.one",
        expected_preparation_revision=view.revision,
    )
    revisions_before = {
        stage_id: _stage_revision(root, stage_id) for stage_id in first.activated_stage_ids
    }

    second = extreme_start(
        context,
        catalog,
        workspace.workspace_id,  # type: ignore[union-attr]
        request_id=request_id,
        plan_id="plan.one",
        preparation_id="plan.one",
        expected_preparation_revision=view.revision,
    )

    # The durable replay returns the original outcome without re-activating.
    assert second.transaction_id == first.transaction_id
    assert second.transaction_hash == first.transaction_hash
    assert second.activated_stage_ids == first.activated_stage_ids
    assert second.worker_assignments == first.worker_assignments
    assert second.idempotent is True
    assert second.start_action_id == first.start_action_id
    for stage_id, revision in revisions_before.items():
        assert _stage_revision(root, stage_id) == revision


def test_extreme_start_atomicity_on_a_failed_record_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, context, local_store, catalog, workspace = _extreme_project(tmp_path)
    view, _digests = _ready_linear_preparation(context, local_store)

    def failing_commit(*_args: object, **_kwargs: object) -> object:
        raise AsgsError(
            ErrorCode.REVISION_CONFLICT,
            "Simulated revision conflict at the record transaction.",
            details={"expected": 1, "actual": 2},
        )

    monkeypatch.setattr("asgs.extreme.service.commit_mcp_semantic_bundle_action", failing_commit)
    with pytest.raises(AsgsError) as caught:
        extreme_start(
            context,
            catalog,
            workspace.workspace_id,  # type: ignore[union-attr]
            request_id="extreme-start-atomic",
            plan_id="plan.one",
            preparation_id="plan.one",
            expected_preparation_revision=view.revision,
        )
    assert caught.value.code is ErrorCode.REVISION_CONFLICT

    # Atomic fallout: the action is failed, the preparation repaired, and no
    # Stage changed — the record transaction never committed.
    action_id = _start_action_id(workspace.workspace_id, "extreme-start-atomic")  # type: ignore[union-attr]
    action_data = yaml.safe_load(_action_file(context, action_id).read_text(encoding="utf-8"))
    assert isinstance(action_data, Mapping)
    assert action_data["status"] == "failed"
    preparation = ExtremePreparationStore(local_store, context.state_root).get_preparation(
        "plan.one"
    )
    assert preparation is not None
    assert preparation.status == "repair_needed"
    assert preparation.revision == view.revision + 2
    opened = AsgsApplication.open(root)
    for stage_id in ("stage.a", "stage.b", "stage.c", "stage.d", "stage.e"):
        assert opened.records.by_id[stage_id].data["status"] == "planned"
    journals = context.state_root / "tmp" / "transactions"
    assert not journals.exists() or not list(journals.iterdir())


# -- validate_dependency_inputs (registered structure validator) --------------


def _dependency_inputs_context(
    inputs: object,
    *,
    record_type: str = "StageResult",
    stage_id: str = "stage.b",
) -> CoreMutationContext:
    after: dict[str, object] = {
        "id": f"result.{stage_id}",
        "type": record_type,
        "stage_id": stage_id,
        "plan_id": "plan.one",
        "subject_type": "stage",
        "subject_id": stage_id,
        "outcome": "passed",
        "test_evidence_ids": ["evidence.one"],
        "observed_at": "2026-08-15T00:00:00Z",
        "dependency_inputs": inputs,
    }
    return CoreMutationContext(
        record_id=f"result.{stage_id}",
        record_type=record_type,
        operation="create",
        before_data=None,
        after_data=after,
        changed_fields=frozenset(),
        explicit_embedded_removals=frozenset(),
        operation_shapes=(),
        command_name="complete_stage",
    )


def _dependency_records() -> RecordSet:
    return RecordSet(
        {
            record.record_id: record
            for record in (
                _loaded_core_record("Plan", "plan.one", _plan_fields()),
                _loaded_core_record(
                    "PlanStage",
                    "stage.a",
                    _stage_fields("stage.a", "plan.one", depends_on=(), speculative=False),
                ),
                _loaded_core_record(
                    "PlanStage",
                    "stage.b",
                    _stage_fields(
                        "stage.b", "plan.one", depends_on=("stage.a",), speculative=False
                    ),
                ),
            )
        }
    )


def _assert_dependency_inputs_rejected(
    context: CoreMutationContext, records: RecordSet
) -> AsgsError:
    with pytest.raises(AsgsError) as caught:
        validate_dependency_inputs((context,), records)
    assert caught.value.code is ErrorCode.INVALID_RECORD
    return caught.value


def test_dependency_inputs_accepts_the_frozen_stage_shape() -> None:
    records = _dependency_records()
    validate_dependency_inputs(
        (
            _dependency_inputs_context(
                [{"dependency_stage_id": "stage.a", "source": "mock", "mock_digest": "a" * 64}]
            ),
        ),
        records,
    )
    validate_dependency_inputs(
        (
            _dependency_inputs_context(
                [
                    {
                        "dependency_stage_id": "stage.a",
                        "source": "result",
                        "result_id": "result.stage.a",
                    }
                ]
            ),
        ),
        records,
    )


def test_dependency_inputs_rejects_a_duplicate_dependency() -> None:
    entry = {"dependency_stage_id": "stage.a", "source": "mock", "mock_digest": "a" * 64}
    error = _assert_dependency_inputs_rejected(
        _dependency_inputs_context([entry, entry]), _dependency_records()
    )
    assert error.details.get("reason") == "dependency_inputs_exactly_once"


def test_dependency_inputs_rejects_a_missing_dependency() -> None:
    error = _assert_dependency_inputs_rejected(
        _dependency_inputs_context([]), _dependency_records()
    )
    assert error.details.get("reason") == "dependency_inputs_exactly_once"


def test_dependency_inputs_rejects_an_extra_dependency() -> None:
    error = _assert_dependency_inputs_rejected(
        _dependency_inputs_context(
            [
                {"dependency_stage_id": "stage.a", "source": "mock", "mock_digest": "a" * 64},
                {"dependency_stage_id": "stage.z", "source": "mock", "mock_digest": "b" * 64},
            ]
        ),
        _dependency_records(),
    )
    assert error.details.get("reason") == "dependency_inputs_exactly_once"


def test_dependency_inputs_rejects_result_with_a_mock_digest() -> None:
    error = _assert_dependency_inputs_rejected(
        _dependency_inputs_context(
            [
                {
                    "dependency_stage_id": "stage.a",
                    "source": "result",
                    "result_id": "result.stage.a",
                    "mock_digest": "a" * 64,
                }
            ]
        ),
        _dependency_records(),
    )
    assert error.details.get("reason") == "dependency_inputs_source_shape"


def test_dependency_inputs_rejects_mock_without_a_digest() -> None:
    error = _assert_dependency_inputs_rejected(
        _dependency_inputs_context([{"dependency_stage_id": "stage.a", "source": "mock"}]),
        _dependency_records(),
    )
    assert error.details.get("reason") == "dependency_inputs_source_shape"


def test_dependency_inputs_rejects_result_without_a_result_id() -> None:
    error = _assert_dependency_inputs_rejected(
        _dependency_inputs_context([{"dependency_stage_id": "stage.a", "source": "result"}]),
        _dependency_records(),
    )
    assert error.details.get("reason") == "dependency_inputs_source_shape"


def test_dependency_inputs_rejects_a_mixed_task_discriminator() -> None:
    # The task discriminator is not part of this phase's stage shape: any
    # entry carrying dependency_task_id is rejected (the check is written to
    # keep the two-form union pure for the future Task-level slice).
    error = _assert_dependency_inputs_rejected(
        _dependency_inputs_context(
            [
                {
                    "dependency_stage_id": "stage.a",
                    "dependency_task_id": "task.x",
                    "source": "mock",
                    "mock_digest": "a" * 64,
                }
            ]
        ),
        _dependency_records(),
    )
    assert error.details.get("reason") == "dependency_inputs_discriminator"

    error = _assert_dependency_inputs_rejected(
        _dependency_inputs_context(
            [{"dependency_task_id": "task.x", "source": "result", "result_id": "result.task.x"}]
        ),
        _dependency_records(),
    )
    assert error.details.get("reason") == "dependency_inputs_discriminator"


def test_dependency_inputs_rejects_a_malformed_container() -> None:
    error = _assert_dependency_inputs_rejected(
        _dependency_inputs_context("not-a-list"), _dependency_records()
    )
    assert error.details.get("reason") == "dependency_inputs_malformed"


def _completion_contexts_from_final(
    records: RecordSet,
    *,
    result_id: str,
    stage_id: str,
) -> tuple[CoreMutationContext, CoreMutationContext]:
    """The complete_stage contexts whose after data matches the final records."""
    result = records.by_id[result_id]
    stage = records.by_id[stage_id]
    create_context = CoreMutationContext(
        record_id=result_id,
        record_type="StageResult",
        operation="create",
        before_data=None,
        after_data=dict(result.data),
        changed_fields=frozenset(),
        explicit_embedded_removals=frozenset(),
        operation_shapes=(),
        command_name="complete_stage",
    )
    update_context = CoreMutationContext(
        record_id=stage_id,
        record_type="PlanStage",
        operation="update",
        before_data={**dict(stage.data), "status": "active"},
        after_data=dict(stage.data),
        changed_fields=frozenset({"status"}),
        explicit_embedded_removals=frozenset(),
        operation_shapes=(("set", "status"),),
        command_name="complete_stage",
    )
    return create_context, update_context


def test_dependency_inputs_registered_accepts_a_complete_completion_bundle() -> None:
    stage = _loaded_core_record(
        "PlanStage",
        "stage.one",
        _stage_fields(
            "stage.one", "plan.one", depends_on=(), speculative=False, status="completed"
        ),
    )
    result = _stage_result_record("result.stage.one", "stage.one", dependency_inputs=[])
    records = RecordSet(
        {
            record.record_id: record
            for record in (
                _loaded_core_record("Requirement", "requirement.one", _requirement_fields()),
                _loaded_core_record("Plan", "plan.one", _plan_fields()),
                stage,
                _evidence(),
                _test_case(),
                _test_binding(),
                result,
            )
        }
    )
    validate_core_final_record_set(
        records,
        _registry(),
        contexts=_completion_contexts_from_final(
            records, result_id="result.stage.one", stage_id="stage.one"
        ),
    )


def test_dependency_inputs_registered_rejects_through_the_full_chain() -> None:
    stage_a = _loaded_core_record(
        "PlanStage",
        "stage.a",
        _stage_fields("stage.a", "plan.one", depends_on=(), speculative=False),
    )
    stage_b = _loaded_core_record(
        "PlanStage",
        "stage.b",
        _stage_fields(
            "stage.b", "plan.one", depends_on=("stage.a",), speculative=False, status="completed"
        ),
    )
    # stage.b declares one direct dependency but the result carries an empty
    # frozen list: an exactly-once violation only this validator catches (the
    # schema itself accepts the empty list).
    result = _stage_result_record("result.stage.b", "stage.b", dependency_inputs=[])
    records = RecordSet(
        {
            record.record_id: record
            for record in (
                _loaded_core_record("Requirement", "requirement.one", _requirement_fields()),
                _loaded_core_record("Plan", "plan.one", _plan_fields()),
                stage_a,
                stage_b,
                _evidence(),
                _test_case(),
                _test_binding(),
                result,
            )
        }
    )
    with pytest.raises(AsgsError) as caught:
        validate_core_final_record_set(
            records,
            _registry(),
            contexts=_completion_contexts_from_final(
                records, result_id="result.stage.b", stage_id="stage.b"
            ),
        )
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details.get("reason") == "dependency_inputs_exactly_once"
