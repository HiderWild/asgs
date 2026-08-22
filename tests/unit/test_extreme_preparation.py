"""ExtremePreparation local store, prepare/add_mock/inspect (Phase 6B Task B2).

``src/asgs/extreme/`` persists one preparation per Plan under
``{state_root}/local/extreme/`` — never in the core Registry, never in Git —
and computes the mock gaps of every direct dependency edge under the B1
per-node rules (§2.3 ④): a non-forbidden Stage may start on a preparation
mock; a ``speculative_start_forbidden=true`` Stage without a real result is
reported as "等待直接依赖" (repairable, never ``not_supported``).  These
tests drive the service against a real strict-core project, so the snapshot
read, the workspace write lock, and the local-store CAS run against on-disk
state, and assert that the preparation view projects the B1 extreme frontier
correctly (``compute_ready_frontier(mode="extreme")``).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from importlib.resources import files
from pathlib import Path
import hashlib
import subprocess

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.application import AsgsApplication
from asgs.errors import AsgsError, ErrorCode
from asgs.extreme.models import (
    CorruptExtremePreparationError,
    ExtremePreparationError,
    InspectionView,
    MockBindingInfo,
    PreparationIssue,
    PreparationView,
)
from asgs.extreme.service import extreme_add_mock, extreme_inspect, extreme_prepare
from asgs.extreme.store import ExtremePreparationStore
from asgs.local_store.store import CorruptLocalDataError, LocalStore
from asgs.plans.frontier import compute_ready_frontier
from asgs.project import ProjectContext, load_project_context
from asgs.records import LoadedRecord, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.path_policy import canonical_record_repo_path
from asgs.schema.models import Registry
from asgs.schema.registry import load_registry_bytes
from tests.conftest import create_git_project

_TXN = "mcp-" + "a" * 64

#: The design §7 linear example A→B→C(禁止)→D→E, matching B1's frontier tests.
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
        "summary": "Extreme parallelism",
        "description": "Validate extreme preparation analysis.",
        "request_type": "new_feature",
        "request_details": {
            "request_type": "new_feature",
            "desired_behavior": "Mock-bound stages start before their upstreams finish.",
            "affected_users": ["maintainers"],
        },
        "user_stories": [
            {
                "story_id": "story.extreme",
                "actor": "coordinator",
                "situation": "a stage depends on unfinished work",
                "action": "prepares a mock and starts early",
                "expected_result": "the stage runs on the frozen mock input",
            }
        ],
        "acceptance_criteria": [
            {
                "criterion_id": "criterion.extreme",
                "description": "Preparations expose gaps and mock bindings.",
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
        "description": "The plan whose stages prepare and mock.",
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
) -> dict[str, object]:
    fields: dict[str, object] = {
        "plan_id": plan_id,
        "ordinal": 1,
        "summary": f"Stage {stage_id}",
        "description": "The stage that prepares.",
        "status": "planned",
        "depends_on_stage_ids": list(depends_on),
        "entry_conditions": [],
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


def _linear_records() -> tuple[LoadedRecord, ...]:
    return (
        _loaded_core_record("Requirement", "requirement.one", _requirement_fields()),
        _loaded_core_record("Plan", "plan.one", _plan_fields()),
        *(
            _loaded_core_record(
                "PlanStage",
                stage_id,
                _stage_fields(stage_id, "plan.one", depends_on=depends_on, speculative=speculative),
            )
            for stage_id, depends_on, speculative in _LINEAR_STAGES
        ),
        _loaded_core_record("Task", "task.b", _task_fields("task.b", "stage.b")),
        _loaded_core_record("Task", "task.c", _task_fields("task.c", "stage.c")),
        _loaded_core_record("Task", "task.d", _task_fields("task.d", "stage.d")),
    )


def _extreme_project(
    tmp_path: Path, *, extreme_parallel: bool = True
) -> tuple[Path, ProjectContext, LocalStore]:
    """A committed strict-core project with the extreme capability opt-in."""
    root = create_git_project(tmp_path, "extreme-project", project_name="extreme-project")
    manifest_path = root / ".asgs.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert isinstance(manifest, Mapping)
    manifest["extreme_parallel"] = extreme_parallel
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=True), encoding="utf-8")
    _install_core_registry(root)
    _write_records(root, _linear_records())
    _git(root, "add", ".")
    _git(root, "commit", "-m", "install extreme fixture records")
    context = load_project_context(root)
    return root, context, LocalStore(context.state_root)


def _fork_join_project(tmp_path: Path) -> tuple[Path, ProjectContext, LocalStore]:
    """A fork/join project without any forbidden stage (design §8 base)."""
    root = create_git_project(tmp_path, "fork-join-project", project_name="fork-join-project")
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
                _stage_fields("stage.a", "plan.one", depends_on=(), speculative=False),
            ),
            _loaded_core_record(
                "PlanStage",
                "stage.b",
                _stage_fields("stage.b", "plan.one", depends_on=("stage.a",), speculative=False),
            ),
            _loaded_core_record(
                "PlanStage",
                "stage.c",
                _stage_fields("stage.c", "plan.one", depends_on=("stage.a",), speculative=False),
            ),
            _loaded_core_record(
                "PlanStage",
                "stage.d",
                _stage_fields(
                    "stage.d", "plan.one", depends_on=("stage.b", "stage.c"), speculative=False
                ),
            ),
            _loaded_core_record("Task", "task.a", _task_fields("task.a", "stage.a")),
            _loaded_core_record("Task", "task.b", _task_fields("task.b", "stage.b")),
            _loaded_core_record("Task", "task.c", _task_fields("task.c", "stage.c")),
            _loaded_core_record("Task", "task.d", _task_fields("task.d", "stage.d")),
        ),
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "install fork-join fixture records")
    context = load_project_context(root)
    return root, context, LocalStore(context.state_root)


def _preparation_file(context: ProjectContext) -> Path:
    return context.state_root / "local" / "extreme" / "preparations" / "plan.one.yaml"


def _mock_file(context: ProjectContext, digest: str) -> Path:
    return context.state_root / "local" / "extreme" / "mocks" / f"{digest}.yaml"


def _canonical_payload_bytes(payload: Mapping[str, object]) -> bytes:
    return yaml.safe_dump(payload, allow_unicode=True, sort_keys=True).encode("utf-8")


def _expected_digest(payload: Mapping[str, object]) -> str:
    return hashlib.sha256(_canonical_payload_bytes(payload)).hexdigest()


def _tracked_git_status(root: Path) -> list[str]:
    """The porcelain lines that are not the ignored scratch areas.

    The workspace write lock lives in ``{state_root}/tmp/locks/`` and the
    local objects in ``{state_root}/local/``; both are scratch areas that
    never enter the v3 record set, so they are filtered from the
    "no Git changes" assertion.
    """
    return [
        line
        for line in _git(root, "status", "--porcelain").splitlines()
        if ".agent-state/tmp/" not in line
        and ".agent-state/local/" not in line
        and ".agent-state/.lock" not in line
    ]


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


# -- extreme_prepare ----------------------------------------------------------


def test_prepare_reports_the_linear_example_gaps_and_status(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)

    view = extreme_prepare(context, local_store, plan_id="plan.one")

    assert view.preparation_id == "plan.one"
    assert view.plan_id == "plan.one"
    assert view.revision == 0
    assert view.status == "repair_needed"
    assert view.max_concurrent_agents == 4
    assert view.issues == (
        PreparationIssue("stage.b", "stage.a", "mock_needed"),
        PreparationIssue("stage.c", "stage.b", "waiting_for_dependency"),
        PreparationIssue("stage.d", "stage.c", "mock_needed"),
        PreparationIssue("stage.e", "stage.d", "mock_needed"),
    )
    # A forbidden Stage never gets a mock proposal (design §11).
    assert all(
        issue.kind != "mock_needed" for issue in view.issues if issue.consumer_stage_id == "stage.c"
    )
    assert _preparation_file(context).is_file()
    assert _tracked_git_status(root) == []
    assert not (context.state_root / "tmp" / "transactions").exists()


def test_prepare_allowed_task_ids_exclude_forbidden_blocked_stages(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)

    view = extreme_prepare(context, local_store, plan_id="plan.one")

    # stage.c is forbidden and waits for B's real result, so task.c is out;
    # the other execution tasks stay allowed (design §11).
    assert view.allowed_task_ids == ("task.b", "task.d")


def test_prepare_allows_every_task_when_no_stage_is_forbidden(tmp_path: Path) -> None:
    root, context, local_store = _fork_join_project(tmp_path)

    view = extreme_prepare(context, local_store, plan_id="plan.one")

    assert view.allowed_task_ids == ("task.a", "task.b", "task.c", "task.d")
    assert view.issues == (
        PreparationIssue("stage.b", "stage.a", "mock_needed"),
        PreparationIssue("stage.c", "stage.a", "mock_needed"),
        PreparationIssue("stage.d", "stage.b", "mock_needed"),
        PreparationIssue("stage.d", "stage.c", "mock_needed"),
    )
    assert view.status == "repair_needed"


def test_prepare_without_gaps_is_ready(tmp_path: Path) -> None:
    # An isolated stage has no direct dependencies: the preparation is ready
    # from the start (no mock gaps, nothing to repair).
    root2 = create_git_project(tmp_path, "isolated-project", project_name="isolated-project")
    manifest_path = root2 / ".asgs.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert isinstance(manifest, Mapping)
    manifest["extreme_parallel"] = True
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=True), encoding="utf-8")
    _install_core_registry(root2)
    _write_records(
        root2,
        (
            _loaded_core_record("Requirement", "requirement.one", _requirement_fields()),
            _loaded_core_record("Plan", "plan.one", _plan_fields()),
            _loaded_core_record(
                "PlanStage",
                "stage.a",
                _stage_fields("stage.a", "plan.one", depends_on=(), speculative=False),
            ),
        ),
    )
    _git(root2, "add", ".")
    _git(root2, "commit", "-m", "install isolated fixture records")
    context = load_project_context(root2)
    local_store = LocalStore(context.state_root)

    view = extreme_prepare(context, local_store, plan_id="plan.one")

    assert view.status == "ready"
    assert view.issues == ()
    assert view.allowed_task_ids == ()


def test_prepare_is_idempotent_for_an_open_preparation(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)

    first = extreme_prepare(context, local_store, plan_id="plan.one")
    before = local_store.revision()
    second = extreme_prepare(context, local_store, plan_id="plan.one")

    assert second == first
    assert second.revision == 0
    assert local_store.revision() == before


def test_prepare_rejects_a_missing_or_wrong_type_plan(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)

    with pytest.raises(ExtremePreparationError) as caught:
        extreme_prepare(context, local_store, plan_id="plan.missing")
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details.get("plan_id") == "plan.missing"

    with pytest.raises(ExtremePreparationError) as caught:
        extreme_prepare(context, local_store, plan_id="requirement.one")
    assert caught.value.code is ErrorCode.INVALID_RECORD


def test_prepare_rejects_an_invalid_dependency_graph(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    cycle = _loaded_core_record(
        "PlanStage",
        "stage.cycle",
        _stage_fields("stage.cycle", "plan.one", depends_on=(), speculative=False),
    )
    # Overwrite stage.e with a self-reference so the plan graph is invalid.
    _write_records(
        root,
        (
            _loaded_core_record(
                "PlanStage",
                "stage.e",
                _stage_fields("stage.e", "plan.one", depends_on=("stage.e",), speculative=False),
            ),
            cycle,
        ),
    )

    with pytest.raises(ExtremePreparationError) as caught:
        extreme_prepare(context, local_store, plan_id="plan.one")
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert "graph" in str(caught.value)
    assert caught.value.details.get("reason") == "preparation_graph_invalid"


def test_prepare_rejects_an_unsafe_plan_id(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)

    with pytest.raises(AsgsError) as caught:
        extreme_prepare(context, local_store, plan_id="../escape")
    assert caught.value.code is ErrorCode.INVALID_REPO_PATH


def test_prepare_rejects_when_extreme_parallel_is_not_enabled(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path, extreme_parallel=False)

    with pytest.raises(ExtremePreparationError) as caught:
        extreme_prepare(context, local_store, plan_id="plan.one")
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details.get("reason") == "extreme_parallel_not_enabled"
    assert not _preparation_file(context).exists()


# -- extreme_add_mock ---------------------------------------------------------


def test_add_mock_digest_is_stable_and_persisted(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    extreme_prepare(context, local_store, plan_id="plan.one")
    digest = _expected_digest(_MOCK_PAYLOAD)

    view = extreme_add_mock(
        context,
        local_store,
        preparation_id="plan.one",
        consumer_stage_id="stage.b",
        dependency_stage_id="stage.a",
        payload=_MOCK_PAYLOAD,
    )

    assert view.mock_digests == (digest,)
    binding = view.mock_bindings[("stage.b", "stage.a")]
    assert isinstance(binding, MockBindingInfo)
    assert (binding.dependency_stage_id, binding.mock_digest, binding.contract_digest) == (
        "stage.a",
        digest,
        None,
    )
    assert _mock_file(context, digest).is_file()
    raw = yaml.safe_load(_mock_file(context, digest).read_text(encoding="utf-8"))
    assert isinstance(raw, Mapping)
    assert raw["schema"] == "asgs-local-extreme-mock/v1"
    assert raw["digest"] == digest
    assert raw["consumer_stage_id"] == "stage.b"
    assert raw["dependency_stage_id"] == "stage.a"
    # The same payload in a rebuilt store hashes to the same digest.
    rebuilt = ExtremePreparationStore(LocalStore(context.state_root), context.state_root)
    artifact = rebuilt.get_mock(digest)
    assert artifact is not None
    assert artifact.digest == digest
    assert artifact.consumer_stage_id == "stage.b"
    assert artifact.dependency_stage_id == "stage.a"
    assert artifact.contract_digest is None
    assert artifact.payload == _MOCK_PAYLOAD


def test_add_mock_fills_every_gap_and_becomes_ready(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    extreme_prepare(context, local_store, plan_id="plan.one")

    view = extreme_add_mock(
        context,
        local_store,
        preparation_id="plan.one",
        consumer_stage_id="stage.b",
        dependency_stage_id="stage.a",
        payload=_MOCK_PAYLOAD,
        contract_digest="contract.a",
    )
    assert view.status == "repair_needed"
    assert view.issues == (
        PreparationIssue("stage.c", "stage.b", "waiting_for_dependency"),
        PreparationIssue("stage.d", "stage.c", "mock_needed"),
        PreparationIssue("stage.e", "stage.d", "mock_needed"),
    )
    assert view.contract_digests == ("contract.a",)
    assert view.revision == 1

    extreme_add_mock(
        context,
        local_store,
        preparation_id="plan.one",
        consumer_stage_id="stage.d",
        dependency_stage_id="stage.c",
        payload=_MOCK_PAYLOAD_C,
    )
    view = extreme_add_mock(
        context,
        local_store,
        preparation_id="plan.one",
        consumer_stage_id="stage.e",
        dependency_stage_id="stage.d",
        payload=_MOCK_PAYLOAD_E,
    )

    assert view.status == "ready"
    assert view.issues == (PreparationIssue("stage.c", "stage.b", "waiting_for_dependency"),)
    assert view.revision == 3
    assert len(view.mock_digests) == 3
    # Only the explicit contract digest is recorded.
    assert view.contract_digests == ("contract.a",)


def test_add_mock_is_idempotent_for_the_same_binding(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    extreme_prepare(context, local_store, plan_id="plan.one")
    first = extreme_add_mock(
        context,
        local_store,
        preparation_id="plan.one",
        consumer_stage_id="stage.b",
        dependency_stage_id="stage.a",
        payload=_MOCK_PAYLOAD,
    )
    before = local_store.revision()

    second = extreme_add_mock(
        context,
        local_store,
        preparation_id="plan.one",
        consumer_stage_id="stage.b",
        dependency_stage_id="stage.a",
        payload=_MOCK_PAYLOAD,
    )

    assert second == first
    assert local_store.revision() == before


def test_add_mock_rejects_a_non_gap_consumer(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    extreme_prepare(context, local_store, plan_id="plan.one")

    # stage.a has no dependency gap.
    with pytest.raises(ExtremePreparationError) as caught:
        extreme_add_mock(
            context,
            local_store,
            preparation_id="plan.one",
            consumer_stage_id="stage.a",
            dependency_stage_id="stage.b",
            payload=_MOCK_PAYLOAD,
        )
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details.get("reason") == "mock_not_needed"

    # The forbidden stage's gap is waiting_for_dependency, never mockable.
    with pytest.raises(ExtremePreparationError) as caught:
        extreme_add_mock(
            context,
            local_store,
            preparation_id="plan.one",
            consumer_stage_id="stage.c",
            dependency_stage_id="stage.b",
            payload=_MOCK_PAYLOAD,
        )
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details.get("reason") == "mock_not_needed"


def test_add_mock_rejects_a_different_payload_for_a_bound_edge(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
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


def test_add_mock_rejects_a_missing_preparation(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)

    with pytest.raises(ExtremePreparationError) as caught:
        extreme_add_mock(
            context,
            local_store,
            preparation_id="plan.one",
            consumer_stage_id="stage.b",
            dependency_stage_id="stage.a",
            payload=_MOCK_PAYLOAD,
        )
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details.get("reason") == "preparation_not_found"


def test_add_mock_rejects_an_oversized_payload(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    extreme_prepare(context, local_store, plan_id="plan.one")
    oversized: dict[str, object] = {"blob": "x" * 70_000}

    with pytest.raises(ExtremePreparationError) as caught:
        extreme_add_mock(
            context,
            local_store,
            preparation_id="plan.one",
            consumer_stage_id="stage.b",
            dependency_stage_id="stage.a",
            payload=oversized,
        )
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert "64" in str(caught.value)


def test_add_mock_rejects_a_non_mapping_payload(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    extreme_prepare(context, local_store, plan_id="plan.one")

    with pytest.raises(ExtremePreparationError) as caught:
        extreme_add_mock(
            context,
            local_store,
            preparation_id="plan.one",
            consumer_stage_id="stage.b",
            dependency_stage_id="stage.a",
            payload=["not", "a", "mapping"],
        )
    assert caught.value.code is ErrorCode.INVALID_RECORD


def test_add_mock_rejects_unsafe_stage_ids(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    extreme_prepare(context, local_store, plan_id="plan.one")

    with pytest.raises(AsgsError) as caught:
        extreme_add_mock(
            context,
            local_store,
            preparation_id="plan.one",
            consumer_stage_id="../escape",
            dependency_stage_id="stage.a",
            payload=_MOCK_PAYLOAD,
        )
    assert caught.value.code is ErrorCode.INVALID_REPO_PATH


# -- extreme_inspect ----------------------------------------------------------


def test_inspect_classifies_every_stage_gap(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    extreme_prepare(context, local_store, plan_id="plan.one")

    view = extreme_inspect(context, local_store, plan_id="plan.one")

    assert view is not None
    assert view.status == "repair_needed"
    by_stage = {row.consumer_stage_id: row for row in view.issues}
    assert by_stage["stage.a"].classification == "ready"
    assert by_stage["stage.a"].note == "无缺口"
    assert by_stage["stage.b"].classification == "repairable"
    assert by_stage["stage.b"].kind == "mock_needed"
    assert by_stage["stage.b"].dependency_stage_id == "stage.a"
    assert "add_mock" in by_stage["stage.b"].note
    assert by_stage["stage.c"].classification == "repairable"
    assert by_stage["stage.c"].kind == "waiting_for_dependency"
    assert by_stage["stage.c"].note == "等待直接依赖"
    assert by_stage["stage.d"].classification == "repairable"
    assert by_stage["stage.e"].classification == "repairable"
    # not_supported is reserved for real resource problems and never appears.
    assert all(row.classification != "not_supported" for row in view.issues)


def test_inspect_after_mocks_marks_bound_stages_ready(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    extreme_prepare(context, local_store, plan_id="plan.one")
    for consumer, dependency in (
        ("stage.b", "stage.a"),
        ("stage.d", "stage.c"),
        ("stage.e", "stage.d"),
    ):
        extreme_add_mock(
            context,
            local_store,
            preparation_id="plan.one",
            consumer_stage_id=consumer,
            dependency_stage_id=dependency,
            payload=_MOCK_PAYLOAD,
        )

    view = extreme_inspect(context, local_store, plan_id="plan.one")

    assert view is not None
    assert view.status == "ready"
    by_stage = {row.consumer_stage_id: row for row in view.issues}
    assert by_stage["stage.b"].classification == "ready"
    assert by_stage["stage.d"].classification == "ready"
    assert by_stage["stage.e"].classification == "ready"
    # The forbidden stage still waits for B's real result.
    assert by_stage["stage.c"].classification == "repairable"
    assert by_stage["stage.c"].note == "等待直接依赖"
    assert view.mock_bindings[("stage.b", "stage.a")].mock_digest == _expected_digest(_MOCK_PAYLOAD)


def test_inspect_is_read_only(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    extreme_prepare(context, local_store, plan_id="plan.one")
    before = local_store.revision()
    journals = context.state_root / "tmp" / "transactions"

    view = extreme_inspect(context, local_store, plan_id="plan.one")

    assert view is not None
    assert local_store.revision() == before
    assert not journals.exists() or not list(journals.iterdir())
    assert _tracked_git_status(root) == []


def test_inspect_missing_preparation_returns_none(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)

    assert extreme_inspect(context, local_store, plan_id="plan.one") is None


def test_inspect_rejects_when_extreme_parallel_is_not_enabled(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path, extreme_parallel=False)

    with pytest.raises(ExtremePreparationError) as caught:
        extreme_inspect(context, local_store, plan_id="plan.one")
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details.get("reason") == "extreme_parallel_not_enabled"


# -- ExtremePreparationStore: CAS, self-checks, corruption ---------------------


def test_store_preparation_revision_cas(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    store = ExtremePreparationStore(local_store, context.state_root)
    preparation = extreme_prepare(context, local_store, plan_id="plan.one")

    # A stale expected revision conflicts and writes nothing.
    with pytest.raises(ExtremePreparationError) as caught:
        store.put_preparation(preparation, expected_revision=1)
    assert caught.value.code is ErrorCode.REVISION_CONFLICT
    assert local_store.revision() == 1

    # The current revision passes and the object round-trips.
    updated = PreparationView(
        preparation_id=preparation.preparation_id,
        plan_id=preparation.plan_id,
        plan_digest=preparation.plan_digest,
        source_commit=preparation.source_commit,
        revision=1,
        status="ready",
        issues=(),
        assumptions=preparation.assumptions,
        contract_digests=preparation.contract_digests,
        mock_digests=preparation.mock_digests,
        allowed_task_ids=preparation.allowed_task_ids,
        max_concurrent_agents=preparation.max_concurrent_agents,
        created_at=preparation.created_at,
        updated_at=preparation.updated_at,
        expires_at=preparation.expires_at,
    )
    store.put_preparation(updated, expected_revision=0)
    assert store.get_preparation("plan.one") == updated
    assert local_store.revision() == 2


def test_store_rejects_a_corrupt_mock_file(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    extreme_prepare(context, local_store, plan_id="plan.one")
    digest = _expected_digest(_MOCK_PAYLOAD)
    extreme_add_mock(
        context,
        local_store,
        preparation_id="plan.one",
        consumer_stage_id="stage.b",
        dependency_stage_id="stage.a",
        payload=_MOCK_PAYLOAD,
    )
    _mock_file(context, digest).write_text("not: [valid\n yaml", encoding="utf-8")

    with pytest.raises(CorruptLocalDataError):
        ExtremePreparationStore(LocalStore(context.state_root), context.state_root).get_mock(digest)


def test_store_rejects_a_mock_digest_mismatching_its_filename(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    store = ExtremePreparationStore(local_store, context.state_root)
    digest = _expected_digest(_MOCK_PAYLOAD)
    other = "0" * 64
    # A well-formed mock document stored under the wrong filename.
    target = _mock_file(context, other)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        yaml.safe_dump(
            {
                "schema": "asgs-local-extreme-mock/v1",
                "digest": digest,
                "consumer_stage_id": "stage.b",
                "dependency_stage_id": "stage.a",
                "contract_digest": None,
                "payload": dict(_MOCK_PAYLOAD),
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )

    with pytest.raises(CorruptExtremePreparationError):
        store.get_mock(other)


def test_store_rejects_a_malformed_mock_digest(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    store = ExtremePreparationStore(local_store, context.state_root)

    with pytest.raises(ExtremePreparationError) as caught:
        store.get_mock("sha256:not-a-hex-digest")
    assert caught.value.code is ErrorCode.INVALID_RECORD


def test_add_mock_self_check_fails_when_a_mock_reference_is_missing(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    extreme_prepare(context, local_store, plan_id="plan.one")
    extreme_add_mock(
        context,
        local_store,
        preparation_id="plan.one",
        consumer_stage_id="stage.b",
        dependency_stage_id="stage.a",
        payload=_MOCK_PAYLOAD,
    )
    # Removing the mock file breaks the preparation's mock_digests[] reference;
    # the preparation write must not proceed with an incomplete reference.
    digest = _expected_digest(_MOCK_PAYLOAD)
    _mock_file(context, digest).unlink()

    with pytest.raises(ExtremePreparationError) as caught:
        extreme_add_mock(
            context,
            local_store,
            preparation_id="plan.one",
            consumer_stage_id="stage.d",
            dependency_stage_id="stage.c",
            payload=_MOCK_PAYLOAD_C,
        )
    assert caught.value.code is ErrorCode.INVALID_RECORD


# -- frontier linkage (B1's compute_ready_frontier reads the preparation view) -


def test_preparation_view_projects_the_extreme_frontier(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    extreme_prepare(context, local_store, plan_id="plan.one")
    digest = _expected_digest(_MOCK_PAYLOAD)
    for consumer, dependency, contract in (
        ("stage.b", "stage.a", "contract.a"),
        ("stage.d", "stage.c", None),
        ("stage.e", "stage.d", None),
    ):
        extreme_add_mock(
            context,
            local_store,
            preparation_id="plan.one",
            consumer_stage_id=consumer,
            dependency_stage_id=dependency,
            payload=_MOCK_PAYLOAD,
            contract_digest=contract,
        )
    view = extreme_prepare(context, local_store, plan_id="plan.one")
    assert view.status == "ready"

    opened = AsgsApplication.open(root)
    frontier = compute_ready_frontier(
        opened.records,
        "plan.one",
        mode="extreme",
        preparation=view,
        extreme_parallel_enabled=True,
    )

    # The forbidden Stage is never extreme-eligible without a real result.
    assert frontier.extreme_dependency_ready_stage_ids == (
        "stage.a",
        "stage.b",
        "stage.d",
        "stage.e",
    )
    assert frontier.extreme_ready_stage_ids == ("stage.a", "stage.b", "stage.d", "stage.e")
    # Per-stage mock bindings project the (dependency, digest, contract) edges.
    b_stage = next(stage for stage in frontier.stages if stage.stage_id == "stage.b")
    assert b_stage.mock_bindings == (("stage.a", digest, "contract.a"),)
    c_stage = next(stage for stage in frontier.stages if stage.stage_id == "stage.c")
    assert c_stage.mock_bindings == ()
    d_stage = next(stage for stage in frontier.stages if stage.stage_id == "stage.d")
    assert d_stage.mock_bindings == (("stage.c", digest, None),)
    # The ordinary lists are untouched: only A is ordinarily ready.
    assert frontier.dependency_ready_stage_ids == ("stage.a",)
    assert frontier.ready_stage_ids == ("stage.a",)


def test_inspection_view_shapes_are_stable(tmp_path: Path) -> None:
    root, context, local_store = _extreme_project(tmp_path)
    extreme_prepare(context, local_store, plan_id="plan.one")
    view = extreme_inspect(context, local_store, plan_id="plan.one")
    assert isinstance(view, InspectionView)
    assert view.preparation_id == "plan.one"
    assert view.plan_id == "plan.one"
