"""Steer decision records and the deterministic classifier (plan Task 1).

``src/asgs/steer/`` appends one ``LocalSteer`` decision event per
``(subject_type, subject_id)`` under ``{state_root}/local/steers/`` with a
per-subject monotonic sequence CAS, and ``classify_steer`` implements the
§2.2 rule table as a pure function.  These tests drive the service against a
real strict-core project so the subject-record check, the workspace write
lock, and the local-store CAS run against on-disk state, and reuse
``test_local_lock.py``'s process mode for torn-free concurrent appends.
"""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
from importlib.resources import files
from pathlib import Path
import subprocess

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.local_store.store import LocalStore
from asgs.project import ProjectContext, load_project_context
from asgs.records import LoadedRecord, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.path_policy import canonical_record_repo_path
from asgs.schema.models import Registry
from asgs.schema.registry import load_registry_bytes
from asgs.steer.models import SteerError, SteerSuggestion
from asgs.steer.service import classify_steer, latest_steer, record_steer, steer_list
from asgs.steer.store import SteerStore
from tests.conftest import create_git_project

_TXN = "mcp-" + "a" * 64


# -- project fixtures --------------------------------------------------------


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
        "summary": "Steer decisions",
        "description": "Validate steer classification and recording.",
        "request_type": "new_feature",
        "request_details": {
            "request_type": "new_feature",
            "desired_behavior": "Stuck members get recorded direction decisions.",
            "affected_users": ["maintainers"],
        },
        "user_stories": [
            {
                "story_id": "story.steer",
                "actor": "coordinator",
                "situation": "a stage is blocked",
                "action": "records a steer decision",
                "expected_result": "the decision is appended to the history",
            }
        ],
        "acceptance_criteria": [
            {
                "criterion_id": "criterion.steer",
                "description": "Steer decisions are deterministic and recorded.",
                "verification_method": "module_test",
                "required_evidence_kinds": ["assertion_report"],
            }
        ],
        "must_not_happen": [],
        "must_not_change": [],
        "lifecycle_status": "active",
    }


def _plan_fields() -> dict[str, object]:
    return {
        "summary": "Steer plan",
        "description": "The plan whose members get steered.",
        "requirement_ids": ["requirement.one"],
        "included_components": [],
        "included_paths": ["src/**"],
        "included_behaviors": [],
        "excluded_components": [],
        "excluded_paths": [],
        "excluded_behaviors": [],
        "execution_status": "not_started",
    }


def _stage_fields() -> dict[str, object]:
    return {
        "plan_id": "plan.one",
        "ordinal": 1,
        "summary": "Steer stage",
        "description": "The stage that gets steered.",
        "status": "blocked",
        "depends_on_stage_ids": [],
        "entry_conditions": [],
        "expected_results": [],
        "completion_conditions": ["The focused verification passes."],
    }


def _task_fields(task_id: str, *, completion_requirement: str) -> dict[str, object]:
    return {
        "stage_id": "stage.one",
        "summary": f"Task {task_id}",
        "description": f"The implementation for {task_id}.",
        "status": "blocked",
        "completion_requirement": completion_requirement,
        "planned_changes": [
            {
                "operation": "modify",
                "target_paths": ["src/implementation.py"],
                "expected_after": "The implementation changes.",
            }
        ],
        "completion_conditions": ["The focused tests pass."],
    }


def _steer_project(tmp_path: Path) -> tuple[Path, ProjectContext, LocalStore]:
    """A committed strict-core project with plan/stage/task subjects."""
    root = create_git_project(tmp_path, "steer-project", project_name="steer-project")
    _install_core_registry(root)
    _write_records(
        root,
        (
            _loaded_core_record("Requirement", "requirement.one", _requirement_fields()),
            _loaded_core_record("Plan", "plan.one", _plan_fields()),
            _loaded_core_record("PlanStage", "stage.one", _stage_fields()),
            _loaded_core_record(
                "Task",
                "task.required",
                _task_fields("task.required", completion_requirement="required"),
            ),
            _loaded_core_record(
                "Task",
                "task.optional",
                _task_fields("task.optional", completion_requirement="optional"),
            ),
        ),
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "install steer fixture records")
    context = load_project_context(root)
    return root, context, LocalStore(context.state_root)


def _steer_file(context: ProjectContext, subject_type: str, subject_id: str, sequence: int) -> Path:
    return context.state_root / "local" / "steers" / subject_type / subject_id / f"{sequence}.yaml"


# -- classify_steer: the §2.2 rule table -------------------------------------


@pytest.mark.parametrize(
    (
        "subject_type",
        "current_state",
        "completion_requirement",
        "reason_present",
        "retry_count",
        "expected_available",
        "expected_suggested",
        "expected_basis",
    ),
    [
        # rule 1: no recorded reason → escalate only, no automatic suggestion.
        (
            "task",
            "blocked",
            "required",
            False,
            0,
            ("escalate",),
            None,
            ("rule:1", "reason_present:false"),
        ),
        (
            "stage",
            "rework_required",
            None,
            False,
            0,
            ("escalate",),
            None,
            ("rule:1", "reason_present:false"),
        ),
        (
            "plan",
            "blocked",
            None,
            False,
            3,
            ("escalate",),
            None,
            ("rule:1", "reason_present:false"),
        ),
        # rule 2: two or more prior retries → escalate only.
        ("stage", "blocked", None, True, 2, ("escalate",), None, ("rule:2", "retry_count:2")),
        (
            "task",
            "rework_required",
            "optional",
            True,
            3,
            ("escalate",),
            None,
            ("rule:2", "retry_count:3"),
        ),
        # rule 3: rework_required → retry/replan/escalate; skip never suggested.
        (
            "stage",
            "rework_required",
            None,
            True,
            0,
            ("retry", "replan", "escalate"),
            "retry",
            ("rule:3", "state:rework_required"),
        ),
        (
            "task",
            "rework_required",
            "required",
            True,
            0,
            ("retry", "replan", "escalate"),
            "retry",
            ("rule:3", "state:rework_required"),
        ),
        (
            "task",
            "rework_required",
            "optional",
            True,
            1,
            ("retry", "replan", "escalate"),
            "retry",
            ("rule:3", "state:rework_required"),
        ),
        # rule 3 (plan): the compatibility table drops retry for plan subjects.
        (
            "plan",
            "rework_required",
            None,
            True,
            0,
            ("replan", "escalate"),
            "replan",
            ("rule:3", "state:rework_required"),
        ),
        # rule 4 (blocked, stage).
        (
            "stage",
            "blocked",
            None,
            True,
            0,
            ("retry", "replan", "escalate"),
            "retry",
            ("rule:4", "state:blocked", "subject_type:stage"),
        ),
        # rule 4 (blocked, task optional → skip available).
        (
            "task",
            "blocked",
            "optional",
            True,
            0,
            ("retry", "skip", "escalate"),
            "retry",
            ("rule:4", "state:blocked", "subject_type:task", "completion_requirement:optional"),
        ),
        (
            "task",
            "blocked",
            "optional",
            True,
            1,
            ("retry", "skip", "escalate"),
            "retry",
            ("rule:4", "state:blocked", "subject_type:task", "completion_requirement:optional"),
        ),
        # rule 4 (blocked, task required → no skip).
        (
            "task",
            "blocked",
            "required",
            True,
            0,
            ("retry", "escalate"),
            "retry",
            ("rule:4", "state:blocked", "subject_type:task", "completion_requirement:required"),
        ),
        # rule 4 (blocked, plan → no retry).
        (
            "plan",
            "blocked",
            None,
            True,
            0,
            ("replan", "escalate"),
            "replan",
            ("rule:4", "state:blocked", "subject_type:plan"),
        ),
        (
            "plan",
            "blocked",
            None,
            True,
            1,
            ("replan", "escalate"),
            "replan",
            ("rule:4", "state:blocked", "subject_type:plan"),
        ),
    ],
)
def test_classify_steer_rule_table(
    subject_type: str,
    current_state: str,
    completion_requirement: str | None,
    reason_present: bool,
    retry_count: int,
    expected_available: tuple[str, ...],
    expected_suggested: str | None,
    expected_basis: tuple[str, ...],
) -> None:
    suggestion = classify_steer(
        subject_type,
        current_state,
        completion_requirement=completion_requirement,
        reason_present=reason_present,
        retry_count=retry_count,
    )
    assert isinstance(suggestion, SteerSuggestion)
    assert suggestion.subject_type == subject_type
    assert suggestion.current_state == current_state
    assert suggestion.reason_present is reason_present
    assert suggestion.retry_count == retry_count
    assert suggestion.available_decisions == expected_available
    assert suggestion.suggested_decision == expected_suggested
    assert suggestion.basis == expected_basis


def test_classify_steer_is_deterministic_and_pure() -> None:
    first = classify_steer(
        "task", "blocked", completion_requirement="optional", reason_present=True, retry_count=0
    )
    second = classify_steer(
        "task", "blocked", completion_requirement="optional", reason_present=True, retry_count=0
    )
    assert first == second
    # The pure function knows no subject id; the read projection fills it in.
    assert first.subject_id == ""


def test_classify_steer_rejects_invalid_inputs() -> None:
    cases: tuple[dict[str, object], ...] = (
        {
            "subject_type": "public_publish",
            "current_state": "blocked",
            "reason_present": True,
            "retry_count": 0,
        },
        {
            "subject_type": "task",
            "current_state": "paused",
            "reason_present": True,
            "retry_count": 0,
        },
        {
            "subject_type": "task",
            "current_state": "blocked",
            "completion_requirement": "sometimes",
            "reason_present": True,
            "retry_count": 0,
        },
        {
            "subject_type": "task",
            "current_state": "blocked",
            "reason_present": "yes",
            "retry_count": 0,
        },
        {
            "subject_type": "task",
            "current_state": "blocked",
            "reason_present": True,
            "retry_count": -1,
        },
    )
    for kwargs in cases:
        with pytest.raises((TypeError, ValueError)):
            classify_steer(**kwargs)


# -- record_steer: sequence CAS, validation, and the compatibility table -----


def test_record_steer_appends_monotonic_sequences(tmp_path: Path) -> None:
    root, context, local_store = _steer_project(tmp_path)
    first = record_steer(
        context,
        local_store,
        subject_type="plan",
        subject_id="plan.one",
        prior_state="blocked",
        decision="escalate",
        reason="External dependency missing; escalate to the coordinator.",
    )
    second = record_steer(
        context,
        local_store,
        subject_type="plan",
        subject_id="plan.one",
        prior_state="blocked",
        decision="replan",
        reason="The plan structure needs adjusting before it can continue.",
    )

    assert first.sequence == 1
    assert second.sequence == 2
    assert first.id == "plan:plan.one:1"
    assert second.id == "plan:plan.one:2"
    assert first.subject_type == "plan"
    assert first.prior_state == "blocked"
    assert first.decision == "escalate"
    assert first.reason == "External dependency missing; escalate to the coordinator."
    assert second.decision == "replan"
    assert _steer_file(context, "plan", "plan.one", 1).is_file()
    assert _steer_file(context, "plan", "plan.one", 2).is_file()
    assert not _steer_file(context, "plan", "plan.one", 3).exists()

    # A rebuilt LocalStore/SteerStore reads the same events back.
    rebuilt = SteerStore(LocalStore(context.state_root), context.state_root).list(
        subject_type="plan", subject_id="plan.one"
    )
    assert [event.sequence for event in rebuilt] == [1, 2]
    assert rebuilt[0] == first
    assert rebuilt[1] == second


def test_record_steer_disk_layout_round_trips(tmp_path: Path) -> None:
    root, context, local_store = _steer_project(tmp_path)
    recorded = record_steer(
        context,
        local_store,
        subject_type="task",
        subject_id="task.optional",
        prior_state="blocked",
        decision="skip",
        reason="No longer needed.",
    )

    raw = yaml.safe_load(
        _steer_file(context, "task", "task.optional", 1).read_text(encoding="utf-8")
    )
    assert isinstance(raw, Mapping)
    assert raw["schema"] == "asgs-local-steer/v1"
    assert raw["id"] == "task:task.optional:1"
    assert raw["sequence"] == 1
    assert raw["decision"] == "skip"
    assert raw["prior_state"] == "blocked"

    rebuilt = SteerStore(LocalStore(context.state_root), context.state_root).get_latest(
        "task", "task.optional"
    )
    assert rebuilt == recorded


@pytest.mark.parametrize("reason", ["", "   ", "\t\n"])
def test_record_steer_rejects_blank_reason(tmp_path: Path, reason: str) -> None:
    root, context, local_store = _steer_project(tmp_path)
    with pytest.raises(AsgsError) as caught:
        record_steer(
            context,
            local_store,
            subject_type="stage",
            subject_id="stage.one",
            prior_state="blocked",
            decision="escalate",
            reason=reason,
        )
    assert caught.value.code == ErrorCode.INVALID_RECORD
    assert "reason" in str(caught.value)


@pytest.mark.parametrize(
    ("subject_type", "subject_id"),
    [
        ("plan", "plan.missing"),
        ("stage", "stage.missing"),
        ("task", "task.missing"),
        # A record that exists with the wrong type is equally not a subject.
        ("plan", "requirement.one"),
    ],
)
def test_record_steer_rejects_missing_or_wrong_type_subject(
    tmp_path: Path, subject_type: str, subject_id: str
) -> None:
    root, context, local_store = _steer_project(tmp_path)
    with pytest.raises(AsgsError) as caught:
        record_steer(
            context,
            local_store,
            subject_type=subject_type,
            subject_id=subject_id,
            prior_state="blocked",
            decision="escalate",
            reason="investigate",
        )
    assert caught.value.code == ErrorCode.INVALID_RECORD
    assert caught.value.details.get("subject_type") == subject_type


@pytest.mark.parametrize("evil_id", ["../escape", "a/../b", "C:\\absolute", "con"])
def test_record_steer_subject_id_path_safety(tmp_path: Path, evil_id: str) -> None:
    root, context, local_store = _steer_project(tmp_path)
    with pytest.raises(AsgsError) as caught:
        record_steer(
            context,
            local_store,
            subject_type="task",
            subject_id=evil_id,
            prior_state="blocked",
            decision="escalate",
            reason="investigate",
        )
    assert caught.value.code == ErrorCode.INVALID_REPO_PATH


def test_record_steer_rejects_unsupported_subject_type(tmp_path: Path) -> None:
    root, context, local_store = _steer_project(tmp_path)
    with pytest.raises(AsgsError) as caught:
        record_steer(
            context,
            local_store,
            subject_type="public_publish",
            subject_id="plan.one",
            prior_state="blocked",
            decision="escalate",
            reason="investigate",
        )
    assert caught.value.code == ErrorCode.INVALID_RECORD
    assert caught.value.details.get("subject_type") == "public_publish"


@pytest.mark.parametrize(
    ("subject_type", "subject_id", "prior_state", "decision"),
    [
        # retry × plan has no transition this phase (D3).
        ("plan", "plan.one", "blocked", "retry"),
        ("plan", "plan.one", "rework_required", "retry"),
        # skip × stage would leave its tasks dangling.
        ("stage", "stage.one", "blocked", "skip"),
        ("stage", "stage.one", "rework_required", "skip"),
        # skip × task(required) and skip × task(rework_required) are rejected.
        ("task", "task.required", "blocked", "skip"),
        ("task", "task.optional", "rework_required", "skip"),
    ],
)
def test_record_steer_rejects_not_applicable_decisions(
    tmp_path: Path, subject_type: str, subject_id: str, prior_state: str, decision: str
) -> None:
    root, context, local_store = _steer_project(tmp_path)
    with pytest.raises(AsgsError) as caught:
        record_steer(
            context,
            local_store,
            subject_type=subject_type,
            subject_id=subject_id,
            prior_state=prior_state,
            decision=decision,
            reason="coordinator decision",
        )
    assert caught.value.code == ErrorCode.INVALID_STATE_TRANSITION
    assert "not applicable" in str(caught.value)
    details = caught.value.details
    assert isinstance(details, Mapping)
    assert details.get("decision") == decision
    # The rejected decision writes nothing.
    assert SteerStore(LocalStore(context.state_root), context.state_root).list() == ()


@pytest.mark.parametrize(
    ("subject_type", "subject_id", "prior_state", "decision"),
    [
        ("plan", "plan.one", "blocked", "replan"),
        ("plan", "plan.one", "rework_required", "escalate"),
        ("stage", "stage.one", "blocked", "retry"),
        ("stage", "stage.one", "blocked", "replan"),
        ("stage", "stage.one", "rework_required", "escalate"),
        ("task", "task.required", "blocked", "retry"),
        ("task", "task.required", "rework_required", "replan"),
        ("task", "task.optional", "blocked", "skip"),
        ("task", "task.optional", "blocked", "escalate"),
    ],
)
def test_record_steer_accepts_compatible_decisions(
    tmp_path: Path, subject_type: str, subject_id: str, prior_state: str, decision: str
) -> None:
    root, context, local_store = _steer_project(tmp_path)
    recorded = record_steer(
        context,
        local_store,
        subject_type=subject_type,
        subject_id=subject_id,
        prior_state=prior_state,
        decision=decision,
        reason="coordinator decision",
    )
    assert recorded.sequence == 1
    assert recorded.decision == decision
    assert recorded.prior_state == prior_state


# -- SteerStore: the sequence CAS --------------------------------------------


def test_store_put_sequence_cas(tmp_path: Path) -> None:
    root = tmp_path / "state"
    local_store = LocalStore(root)
    store = SteerStore(local_store, root)

    first = store.put(
        "stage",
        "stage.one",
        prior_state="blocked",
        decision="retry",
        reason="Dependency installed; retry.",
        expected_sequence=0,
    )
    assert first.sequence == 1

    # A stale expected sequence conflicts and writes nothing.
    with pytest.raises(AsgsError) as caught:
        store.put(
            "stage",
            "stage.one",
            prior_state="blocked",
            decision="retry",
            reason="Stale append.",
            expected_sequence=0,
        )
    assert caught.value.code == ErrorCode.REVISION_CONFLICT
    details = caught.value.details
    assert isinstance(details, Mapping)
    assert details.get("expected") == 0
    assert details.get("actual") == 1

    second = store.put(
        "stage",
        "stage.one",
        prior_state="blocked",
        decision="escalate",
        reason="Still stuck; escalate.",
        expected_sequence=1,
    )
    assert second.sequence == 2

    # A far-future expected sequence conflicts too.
    with pytest.raises(AsgsError) as caught:
        store.put(
            "stage",
            "stage.one",
            prior_state="blocked",
            decision="escalate",
            reason="Optimistic append.",
            expected_sequence=9,
        )
    assert caught.value.code == ErrorCode.REVISION_CONFLICT

    assert store.get_latest("stage", "stage.one") == second
    # Every append advances the local state revision exactly once.
    assert local_store.revision() == 2


def test_store_rejects_invalid_arguments(tmp_path: Path) -> None:
    root = tmp_path / "state"
    store = SteerStore(LocalStore(root), root)
    with pytest.raises(AsgsError) as caught:
        store.put(
            "public_publish",
            "plan.one",
            prior_state="blocked",
            decision="escalate",
            reason="x",
            expected_sequence=0,
        )
    assert caught.value.code == ErrorCode.INVALID_RECORD
    with pytest.raises(AsgsError) as caught:
        store.put(
            "task",
            "task.one",
            prior_state="paused",
            decision="escalate",
            reason="x",
            expected_sequence=0,
        )
    assert caught.value.code == ErrorCode.INVALID_RECORD
    with pytest.raises(AsgsError) as caught:
        store.put(
            "task",
            "task.one",
            prior_state="blocked",
            decision="defer",
            reason="x",
            expected_sequence=0,
        )
    assert caught.value.code == ErrorCode.INVALID_RECORD
    with pytest.raises(AsgsError) as caught:
        store.put(
            "task",
            "task.one",
            prior_state="blocked",
            decision="escalate",
            reason="   ",
            expected_sequence=0,
        )
    assert caught.value.code == ErrorCode.INVALID_RECORD
    with pytest.raises(ValueError):
        store.put(
            "task",
            "task.one",
            prior_state="blocked",
            decision="escalate",
            reason="x",
            expected_sequence=-1,
        )
    with pytest.raises(AsgsError) as caught:
        store.get_latest("task", "../escape")
    assert caught.value.code == ErrorCode.INVALID_REPO_PATH


# -- latest_steer / steer_list -----------------------------------------------


def test_latest_steer_and_steer_list_ordering_and_filters(tmp_path: Path) -> None:
    root, context, local_store = _steer_project(tmp_path)
    record_steer(
        context,
        local_store,
        subject_type="task",
        subject_id="task.required",
        prior_state="blocked",
        decision="retry",
        reason="First attempt failed; retry.",
    )
    record_steer(
        context,
        local_store,
        subject_type="task",
        subject_id="task.required",
        prior_state="blocked",
        decision="escalate",
        reason="Still failing; escalate.",
    )
    record_steer(
        context,
        local_store,
        subject_type="stage",
        subject_id="stage.one",
        prior_state="blocked",
        decision="retry",
        reason="Stage retry.",
    )
    record_steer(
        context,
        local_store,
        subject_type="plan",
        subject_id="plan.one",
        prior_state="blocked",
        decision="escalate",
        reason="Plan escalate.",
    )

    latest = latest_steer(context, local_store, subject_type="task", subject_id="task.required")
    assert latest is not None
    assert latest.sequence == 2
    assert latest.decision == "escalate"
    assert (
        latest_steer(context, local_store, subject_type="task", subject_id="task.missing") is None
    )

    all_events = steer_list(context, local_store)
    assert [(event.subject_type, event.subject_id, event.sequence) for event in all_events] == [
        ("plan", "plan.one", 1),
        ("stage", "stage.one", 1),
        ("task", "task.required", 1),
        ("task", "task.required", 2),
    ]
    tasks = steer_list(context, local_store, subject_type="task")
    assert [(event.subject_id, event.sequence) for event in tasks] == [
        ("task.required", 1),
        ("task.required", 2),
    ]
    subject_events = steer_list(
        context, local_store, subject_type="task", subject_id="task.required"
    )
    assert [(event.sequence, event.decision) for event in subject_events] == [
        (1, "retry"),
        (2, "escalate"),
    ]
    assert steer_list(context, local_store, subject_type="plan", subject_id="plan.missing") == ()


def test_corrupt_steer_file_surfaces_stable_error(tmp_path: Path) -> None:
    root, context, local_store = _steer_project(tmp_path)
    record_steer(
        context,
        local_store,
        subject_type="task",
        subject_id="task.required",
        prior_state="blocked",
        decision="escalate",
        reason="investigate",
    )
    _steer_file(context, "task", "task.required", 1).write_text(
        "schema: asgs-local-steer/v1\nid: task:task.required:1\n", encoding="utf-8"
    )

    with pytest.raises(SteerError) as caught:
        latest_steer(context, local_store, subject_type="task", subject_id="task.required")
    assert caught.value.code == ErrorCode.INVALID_RECORD


# -- two-process concurrency (mirrors test_local_lock.py's process mode) -----


def _race_put(root: str, subject_type: str, subject_id: str, marker: str, rounds: int) -> None:
    """CAS-append one subject ``rounds`` times, retrying after conflicts."""
    local_store = LocalStore(Path(root))
    store = SteerStore(local_store, Path(root))
    for _ in range(rounds):
        while True:
            current = store.get_latest(subject_type, subject_id)
            expected = 0 if current is None else current.sequence
            try:
                store.put(
                    subject_type,
                    subject_id,
                    prior_state="blocked",
                    decision="escalate",
                    reason=marker,
                    expected_sequence=expected,
                )
                break
            except SteerError:
                continue


def test_concurrent_process_appends_are_serialized_without_tears(tmp_path: Path) -> None:
    """Processes racing one subject's appends: no tears, no lost events."""
    root = tmp_path / "state"
    markers = ("p0", "p1")
    rounds = 5

    with ProcessPoolExecutor(max_workers=len(markers)) as executor:
        futures = [
            executor.submit(_race_put, str(root), "task", "task.one", marker, rounds)
            for marker in markers
        ]
        for future in futures:
            future.result(timeout=120)

    local_store = LocalStore(root)
    store = SteerStore(local_store, root)
    events = store.list(subject_type="task", subject_id="task.one")
    assert [event.sequence for event in events] == list(range(1, len(markers) * rounds + 1))
    assert {event.reason for event in events} == set(markers)
    assert local_store.revision() == len(markers) * rounds
    # Every event round-trips through a rebuilt store.
    rebuilt = SteerStore(LocalStore(root), root).list(subject_type="task", subject_id="task.one")
    assert rebuilt == events


def _race_record_steer(root: str, subject_type: str, subject_id: str, rounds: int) -> None:
    """Record ``rounds`` steer events for one subject through the service."""
    context = load_project_context(Path(root))
    local_store = LocalStore(context.state_root)
    for _ in range(rounds):
        while True:
            try:
                record_steer(
                    context,
                    local_store,
                    subject_type=subject_type,
                    subject_id=subject_id,
                    prior_state="blocked",
                    decision="escalate",
                    reason="concurrent coordinator",
                )
                break
            except SteerError:
                continue


def test_concurrent_process_record_steer_serializes_on_the_workspace_lock(
    tmp_path: Path,
) -> None:
    """Two processes recording through the service land contiguous sequences."""
    root, context, local_store = _steer_project(tmp_path)

    with ProcessPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(_race_record_steer, str(root), "task", "task.required", 3)
            for _ in range(2)
        ]
        for future in futures:
            future.result(timeout=120)

    events = steer_list(context, local_store, subject_type="task", subject_id="task.required")
    assert [event.sequence for event in events] == [1, 2, 3, 4, 5, 6]
    assert all(event.decision == "escalate" for event in events)
