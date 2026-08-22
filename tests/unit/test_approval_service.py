"""Approval local objects and state machine (Phase 2 follow-up Task 1).

``src/asgs/approval/`` persists one current ``LocalApproval`` per
``(subject_type, subject_id)`` under ``{state_root}/local/approvals/`` with
its own monotonic revision, digest binding against the committed core
records, and the §8.8 state machine.  These tests drive the service against a
real strict-core project so digest computation, the workspace write lock, and
the local-store CAS all run against on-disk state.
"""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
from importlib.resources import files
from pathlib import Path
import subprocess
from uuid import UUID

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.application import AsgsApplication
from asgs.approval.models import ApprovalError, ApprovalView, LocalApproval
from asgs.commands import DeleteRecordCommand
from asgs.commands.service import plan_record_mutation
from asgs.approval.service import (
    approval_pending_list,
    current_approval,
    resubmit_stale_approval,
    set_approval_pending,
    set_approval_state,
)
from asgs.approval.store import ApprovalStore, CorruptApprovalError
from asgs.audit.inventory import git_head
from asgs.definitions.digest import definition_digest, plan_aggregate_digest
from asgs.errors import AsgsError, ErrorCode
from asgs.local_store.store import LocalStore
from asgs.project import ProjectContext, load_project_context
from tests.conftest import create_git_project


_TXN = "mcp-" + "a" * 64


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
    root = create_git_project(tmp_path, name, project_name="approval")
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


def _requirement_fields(
    *, summary: str = "Make planning strict", lifecycle_status: str = "active"
) -> dict[str, object]:
    return {
        "summary": summary,
        "description": "The project must reject unsafe planning changes.",
        "request_type": "new_feature",
        "request_details": {
            "request_type": "new_feature",
            "desired_behavior": "Validate planning records.",
            "affected_users": ["maintainers"],
        },
        "user_stories": [
            {
                "story_id": "story.one",
                "actor": "maintainer",
                "situation": "planning a change",
                "action": "submits a plan",
                "expected_result": "the plan is validated",
            }
        ],
        "acceptance_criteria": [
            {
                "criterion_id": "criterion.one",
                "description": "Plan records have bounded paths.",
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
        "summary": "Approval Plan",
        "description": "A plan whose aggregate digest binds its approval.",
        "requirement_ids": list(requirement_ids),
        "included_components": [],
        "included_paths": ["src/**"],
        "included_behaviors": [],
        "excluded_components": [],
        "excluded_paths": [],
        "excluded_behaviors": [],
        "execution_status": "not_started",
    }


def _write_record(
    root: Path, record_type: str, record_id: str, fields: dict[str, object], *, revision: int
) -> None:
    directories = {
        "Requirement": "requirements",
        "Plan": "plans",
        "PlanStage": "plan_stages",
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


def _opened(root: Path) -> AsgsApplication:
    return AsgsApplication.open(root)


def _requirement_digest(opened: AsgsApplication, requirement_id: str) -> str:
    record = opened.records.by_id[requirement_id]
    return definition_digest(record, opened.registry)


def _plan_digest(opened: AsgsApplication, plan_id: str) -> str:
    return plan_aggregate_digest(opened.records, plan_id, opened.registry)


def _approval_file(context: ProjectContext, subject_type: str, subject_id: str) -> Path:
    return context.state_root / "local" / "approvals" / subject_type / f"{subject_id}.yaml"


def _stage_fields(plan_id: str, *, ordinal: int) -> dict[str, object]:
    return {
        "plan_id": plan_id,
        "ordinal": ordinal,
        "summary": "Coverage stage",
        "description": "One stage of the coverage plan.",
        "status": "planned",
        "depends_on_stage_ids": [],
        "entry_conditions": [],
        "expected_results": [],
        "completion_conditions": ["The focused tests pass."],
    }


def _task_fields(
    stage_id: str, *, satisfies_criterion_ids: tuple[str, ...] = ()
) -> dict[str, object]:
    fields: dict[str, object] = {
        "stage_id": stage_id,
        "summary": "Coverage task",
        "description": "The task carrying criterion assignment.",
        "status": "planned",
        "completion_requirement": "required",
        "planned_changes": [
            {
                "operation": "modify",
                "target_paths": ["src/coverage.py"],
                "expected_after": "The coverage applies.",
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
        "purpose": "Verify the covered criteria.",
        "definition_status": "active",
        "verifies_criterion_ids": list(verifies_criterion_ids),
        "required_platforms": ["windows"],
        "required_evidence_kinds": ["assertion_report"],
        "target_module_id": "asgs.coverage",
        "inputs": ["a covered criterion"],
        "expected_outputs": ["a passing focused test"],
        "setup": ["seed the fixture"],
        "fixtures": ["tests/fixtures/coverage.yaml"],
        "assertions": ["the focused test passes"],
        "cleanup": ["remove artifacts"],
    }


def _bare_requirement_project(
    tmp_path: Path, *, lifecycle_status: str = "active"
) -> tuple[Path, ProjectContext]:
    """A strict project with one unreferenced Requirement and nothing else."""
    root = _strict_project(tmp_path)
    _write_record(
        root,
        "Requirement",
        "requirement.one",
        _requirement_fields(lifecycle_status=lifecycle_status),
        revision=1,
    )
    context = load_project_context(root)
    return root, context


def _coverage_project(
    tmp_path: Path,
    *,
    task_covers: tuple[str, ...] = (),
    case_covers: tuple[str, ...] = (),
    lifecycle_status: str = "active",
) -> tuple[Path, ProjectContext]:
    """A strict project with one Requirement, one Plan, one Stage, and coverage.

    The Requirement's single criterion is ``requirement.one#criterion.one``;
    ``task_covers`` / ``case_covers`` select which coverage records exist.
    """
    root = _strict_project(tmp_path)
    _write_record(
        root,
        "Requirement",
        "requirement.one",
        _requirement_fields(lifecycle_status=lifecycle_status),
        revision=1,
    )
    _write_record(root, "Plan", "plan.one", _plan_fields(("requirement.one",)), revision=1)
    _write_record(root, "PlanStage", "stage.one", _stage_fields("plan.one", ordinal=1), revision=1)
    if task_covers:
        _write_record(
            root,
            "Task",
            "task.one",
            _task_fields("stage.one", satisfies_criterion_ids=task_covers),
            revision=1,
        )
    if case_covers:
        _write_record(
            root,
            "ModuleTestCase",
            "case.one",
            _module_test_case_fields(verifies_criterion_ids=case_covers),
            revision=1,
        )
    context = load_project_context(root)
    return root, context


# ---------------------------------------------------------------------------


def test_first_pending_creates_pending_with_requirement_digest(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)

    view = set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )

    expected = _requirement_digest(_opened(root), "requirement.one")
    assert view.state == "pending"
    assert view.subject_digest == expected
    assert view.stale is False
    assert view.revision == 0
    assert view.subject_commit is None
    assert view.note is None
    assert view.id == "requirement:requirement.one"
    assert _approval_file(context, "requirement", "requirement.one").is_file()

    # A fresh LocalStore/ApprovalStore rebuild reads the same object back.
    rebuilt = ApprovalStore(LocalStore(context.state_root), context.state_root).get(
        "requirement", "requirement.one"
    )
    assert rebuilt is not None
    assert rebuilt == LocalApproval(
        id="requirement:requirement.one",
        subject_type="requirement",
        subject_id="requirement.one",
        subject_digest=expected,
        subject_commit=None,
        state="pending",
        revision=0,
        created_at=view.created_at,
        updated_at=view.updated_at,
        note=None,
    )


def test_first_pending_binds_plan_aggregate_digest(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    _write_record(root, "Plan", "plan.one", _plan_fields(("requirement.one",)), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)

    view = set_approval_pending(context, local_store, subject_type="plan", subject_id="plan.one")

    expected = _plan_digest(_opened(root), "plan.one")
    assert view.state == "pending"
    assert view.subject_digest == expected
    assert view.stale is False
    assert _approval_file(context, "plan", "plan.one").is_file()


def test_second_pending_updates_digest_binding_without_second_object(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)

    first = set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )
    _write_record(
        root,
        "Requirement",
        "requirement.one",
        _requirement_fields(summary="Revised requirement"),
        revision=2,
    )
    second = set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )

    assert second.revision == first.revision + 1
    assert second.subject_digest == _requirement_digest(_opened(root), "requirement.one")
    assert second.subject_digest != first.subject_digest
    assert second.state == "pending"
    approval_files = list(
        (context.state_root / "local" / "approvals" / "requirement").glob("requirement.one*.yaml")
    )
    assert [path.name for path in approval_files] == ["requirement.one.yaml"]


def test_state_machine_full_chains(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)

    pending = set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )
    assert pending.state == "pending"

    approved = set_approval_state(
        context,
        local_store,
        subject_type="requirement",
        subject_id="requirement.one",
        expected_revision=pending.revision,
        state="approved",
    )
    assert approved.state == "approved"

    withdrawn = set_approval_state(
        context,
        local_store,
        subject_type="requirement",
        subject_id="requirement.one",
        expected_revision=approved.revision,
        state="withdrawn",
    )
    assert withdrawn.state == "withdrawn"

    re_pending = set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )
    assert re_pending.state == "pending"

    requested = set_approval_state(
        context,
        local_store,
        subject_type="requirement",
        subject_id="requirement.one",
        expected_revision=re_pending.revision,
        state="changes_requested",
        note="Please tighten the acceptance criteria.",
    )
    assert requested.state == "changes_requested"
    assert requested.note == "Please tighten the acceptance criteria."

    re_pending_2 = set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )
    assert re_pending_2.state == "pending"
    assert re_pending_2.note is None

    rejected = set_approval_state(
        context,
        local_store,
        subject_type="requirement",
        subject_id="requirement.one",
        expected_revision=re_pending_2.revision,
        state="rejected",
    )
    assert rejected.state == "rejected"

    re_pending_3 = set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )
    assert re_pending_3.state == "pending"


def test_illegal_transitions_rejected(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)
    pending = set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )
    approved = set_approval_state(
        context,
        local_store,
        subject_type="requirement",
        subject_id="requirement.one",
        expected_revision=pending.revision,
        state="approved",
    )

    with pytest.raises(AsgsError) as caught:
        set_approval_state(
            context,
            local_store,
            subject_type="requirement",
            subject_id="requirement.one",
            expected_revision=approved.revision,
            state="rejected",
        )
    assert caught.value.code == ErrorCode.INVALID_STATE_TRANSITION

    with pytest.raises(AsgsError) as caught:
        set_approval_state(
            context,
            local_store,
            subject_type="requirement",
            subject_id="requirement.one",
            expected_revision=approved.revision,
            state="changes_requested",
            note="ignored",
        )
    assert caught.value.code == ErrorCode.INVALID_STATE_TRANSITION


def test_approve_stale_approval_rejected_with_computed_digest(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)
    pending = set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )
    _write_record(
        root,
        "Requirement",
        "requirement.one",
        _requirement_fields(summary="Changed after approval"),
        revision=2,
    )

    with pytest.raises(AsgsError) as caught:
        set_approval_state(
            context,
            local_store,
            subject_type="requirement",
            subject_id="requirement.one",
            expected_revision=pending.revision,
            state="approved",
        )
    assert caught.value.code == ErrorCode.REVISION_CONFLICT
    assert "stale" in str(caught.value)
    details = caught.value.details
    assert isinstance(details, Mapping)
    assert details.get("computed_digest") == _requirement_digest(_opened(root), "requirement.one")
    assert details.get("subject_digest") == pending.subject_digest

    # The object was not written: still pending at the original revision.
    stored = ApprovalStore(LocalStore(context.state_root), context.state_root).get(
        "requirement", "requirement.one"
    )
    assert stored is not None
    assert stored.state == "pending"
    assert stored.revision == pending.revision


def test_changes_requested_requires_note(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)
    pending = set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )

    with pytest.raises(AsgsError) as caught:
        set_approval_state(
            context,
            local_store,
            subject_type="requirement",
            subject_id="requirement.one",
            expected_revision=pending.revision,
            state="changes_requested",
            note=None,
        )
    assert caught.value.code == ErrorCode.INVALID_RECORD
    assert "note" in str(caught.value)

    with pytest.raises(AsgsError) as caught:
        set_approval_state(
            context,
            local_store,
            subject_type="requirement",
            subject_id="requirement.one",
            expected_revision=pending.revision,
            state="changes_requested",
            note="   ",
        )
    assert caught.value.code == ErrorCode.INVALID_RECORD


def test_stale_is_computed_and_not_persisted(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)
    pending = set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )

    current = current_approval(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )
    assert current is not None
    assert current.stale is False

    _write_record(
        root,
        "Requirement",
        "requirement.one",
        _requirement_fields(summary="Tightened wording"),
        revision=2,
    )
    stale = current_approval(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )
    assert stale is not None
    assert stale.stale is True
    assert stale.subject_digest == pending.subject_digest

    # The stored object keeps its original subject_digest: stale never lands.
    raw = yaml.safe_load(
        _approval_file(context, "requirement", "requirement.one").read_text(encoding="utf-8")
    )
    assert isinstance(raw, Mapping)
    assert raw["subject_digest"] == pending.subject_digest
    assert raw["state"] == "pending"


def test_resubmit_stale_approval_refreshes_binding(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)
    pending = set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )
    _write_record(
        root,
        "Requirement",
        "requirement.one",
        _requirement_fields(summary="Revised before resubmission"),
        revision=2,
    )
    stale = current_approval(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )
    assert stale is not None and stale.stale is True

    refreshed = resubmit_stale_approval(
        context,
        local_store,
        subject_type="requirement",
        subject_id="requirement.one",
        expected_revision=pending.revision,
    )

    assert refreshed.state == "pending"
    assert refreshed.stale is False
    assert refreshed.revision == pending.revision + 1
    assert refreshed.subject_digest == _requirement_digest(_opened(root), "requirement.one")
    assert refreshed.subject_digest != pending.subject_digest


def test_resubmit_conflicts_on_concurrent_write(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)
    pending = set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )
    _write_record(
        root,
        "Requirement",
        "requirement.one",
        _requirement_fields(summary="Revised during the check"),
        revision=2,
    )

    # Another writer lands a revision while the resubmission is in flight.
    approval_store = ApprovalStore(local_store, context.state_root)
    concurrent = LocalApproval(
        id=pending.id,
        subject_type="requirement",
        subject_id="requirement.one",
        subject_digest=pending.subject_digest,
        subject_commit=None,
        state="pending",
        revision=pending.revision + 1,
        created_at=pending.created_at,
        updated_at=pending.updated_at,
        note=None,
    )
    approval_store.put(concurrent, expected_revision=pending.revision)

    with pytest.raises(AsgsError) as caught:
        resubmit_stale_approval(
            context,
            local_store,
            subject_type="requirement",
            subject_id="requirement.one",
            expected_revision=pending.revision,
        )
    assert caught.value.code == ErrorCode.REVISION_CONFLICT


def test_stale_expected_revision_conflicts(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)
    set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )

    with pytest.raises(AsgsError) as caught:
        set_approval_state(
            context,
            local_store,
            subject_type="requirement",
            subject_id="requirement.one",
            expected_revision=7,
            state="approved",
        )
    assert caught.value.code == ErrorCode.REVISION_CONFLICT
    details = caught.value.details
    assert isinstance(details, Mapping)
    assert details.get("expected") == 7
    assert details.get("actual") == 0


def test_subject_commit_must_match_current_head(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)
    head = git_head(context)

    view = set_approval_pending(
        context,
        local_store,
        subject_type="requirement",
        subject_id="requirement.one",
        subject_commit=head,
    )
    assert view.subject_commit == head
    stored = ApprovalStore(local_store, context.state_root).get("requirement", "requirement.one")
    assert stored is not None and stored.subject_commit == head

    with pytest.raises(AsgsError) as caught:
        set_approval_pending(
            context,
            local_store,
            subject_type="requirement",
            subject_id="requirement.one",
            subject_commit="0" * 40,
        )
    assert caught.value.code == ErrorCode.INVALID_RECORD
    details = caught.value.details
    assert isinstance(details, Mapping)
    assert details.get("subject_commit") == "0" * 40
    assert details.get("head") == head


def test_public_publish_subject_type_rejected(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)

    with pytest.raises(AsgsError) as caught:
        set_approval_pending(
            context, local_store, subject_type="public_publish", subject_id="requirement.one"
        )
    assert caught.value.code == ErrorCode.INVALID_RECORD
    assert "public_publish" in str(caught.value)


def test_missing_subject_record_rejected(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)

    with pytest.raises(AsgsError) as caught:
        set_approval_pending(
            context, local_store, subject_type="requirement", subject_id="requirement.missing"
        )
    assert caught.value.code == ErrorCode.INVALID_RECORD

    with pytest.raises(AsgsError) as caught:
        set_approval_pending(context, local_store, subject_type="plan", subject_id="plan.missing")
    assert caught.value.code == ErrorCode.INVALID_RECORD


def test_set_approval_state_without_current_approval_rejected(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)

    with pytest.raises(AsgsError) as caught:
        set_approval_state(
            context,
            local_store,
            subject_type="requirement",
            subject_id="requirement.one",
            expected_revision=0,
            state="approved",
        )
    assert caught.value.code == ErrorCode.INVALID_RECORD


def test_subject_id_path_safety(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)

    for evil_id in ("../escape", "a/../b", "C:\\absolute", "con"):
        with pytest.raises(AsgsError) as caught:
            set_approval_pending(
                context, local_store, subject_type="requirement", subject_id=evil_id
            )
        assert caught.value.code == ErrorCode.INVALID_REPO_PATH


def test_approval_pending_list_is_sorted_with_stale_flags(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    _write_record(root, "Requirement", "requirement.two", _requirement_fields(), revision=1)
    _write_record(root, "Plan", "plan.one", _plan_fields(("requirement.one",)), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)
    set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )
    set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.two"
    )
    set_approval_pending(context, local_store, subject_type="plan", subject_id="plan.one")
    _write_record(
        root,
        "Requirement",
        "requirement.two",
        _requirement_fields(summary="Changed requirement"),
        revision=2,
    )

    views = approval_pending_list(context, local_store)

    assert [view.id for view in views] == [
        "plan:plan.one",
        "requirement:requirement.one",
        "requirement:requirement.two",
    ]
    by_id = {view.id: view for view in views}
    assert by_id["plan:plan.one"].stale is False
    assert by_id["requirement:requirement.one"].stale is False
    assert by_id["requirement:requirement.two"].stale is True


def test_corrupt_approval_file_surfaces_stable_error(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)
    set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )
    _approval_file(context, "requirement", "requirement.one").write_text(
        yaml.safe_dump({"schema": "asgs-local-approval/v1", "id": "requirement:requirement.one"}),
        encoding="utf-8",
    )

    with pytest.raises(CorruptApprovalError) as caught:
        current_approval(
            context, local_store, subject_type="requirement", subject_id="requirement.one"
        )
    assert caught.value.code == ErrorCode.INVALID_RECORD


def test_store_put_revision_cas(tmp_path: Path) -> None:
    root = tmp_path / "state"
    local_store = LocalStore(root)
    approval_store = ApprovalStore(local_store, root)

    def approval(revision: int) -> LocalApproval:
        return LocalApproval(
            id="requirement:requirement.one",
            subject_type="requirement",
            subject_id="requirement.one",
            subject_digest=f"digest-{revision}",
            subject_commit=None,
            state="pending",
            revision=revision,
            created_at="2026-08-14T00:00:00Z",
            updated_at="2026-08-14T00:00:00Z",
            note=None,
        )

    approval_store.put(approval(0), expected_revision=0)
    approval_store.put(approval(1), expected_revision=0)

    with pytest.raises(AsgsError) as caught:
        approval_store.put(approval(1), expected_revision=0)
    assert caught.value.code == ErrorCode.REVISION_CONFLICT

    with pytest.raises(AsgsError) as caught:
        approval_store.put(approval(0), expected_revision=0)
    assert caught.value.code == ErrorCode.REVISION_CONFLICT

    final = approval_store.get("requirement", "requirement.one")
    assert final is not None and final.revision == 1


def test_approval_error_is_stable_subclass(tmp_path: Path) -> None:
    root = _strict_project(tmp_path)
    _write_record(root, "Requirement", "requirement.one", _requirement_fields(), revision=1)
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)

    with pytest.raises(ApprovalError):
        set_approval_pending(
            context, local_store, subject_type="public_publish", subject_id="requirement.one"
        )


# -- two-process concurrency (mirrors test_local_lock.py's process mode) -----


def _race_put(root: str, subject_type: str, subject_id: str, marker: str, rounds: int) -> None:
    """CAS-write one subject ``rounds`` times, retrying after conflicts."""
    local_store = LocalStore(Path(root))
    approval_store = ApprovalStore(local_store, Path(root))
    for _ in range(rounds):
        while True:
            current = approval_store.get(subject_type, subject_id)
            expected = 0 if current is None else current.revision
            approval = LocalApproval(
                id=f"{subject_type}:{subject_id}",
                subject_type="requirement",
                subject_id=subject_id,
                subject_digest=marker,
                subject_commit=None,
                state="pending",
                revision=expected + (0 if current is None else 1),
                created_at="2026-08-14T00:00:00Z",
                updated_at="2026-08-14T00:00:00Z",
                note=None,
            )
            try:
                approval_store.put(approval, expected_revision=expected)
                break
            except ApprovalError:
                continue


def test_concurrent_process_writes_are_serialized(tmp_path: Path) -> None:
    """Processes racing one subject CAS each other: no tears, no lost updates."""
    root = tmp_path / "state"
    markers = ("p0", "p1")
    rounds = 5

    with ProcessPoolExecutor(max_workers=len(markers)) as executor:
        futures = [
            executor.submit(_race_put, str(root), "requirement", "requirement.one", marker, rounds)
            for marker in markers
        ]
        for future in futures:
            future.result(timeout=120)

    local_store = LocalStore(root)
    final = ApprovalStore(local_store, root).get("requirement", "requirement.one")
    assert final is not None
    assert final.revision == len(markers) * rounds - 1
    assert final.subject_digest in markers
    assert local_store.revision() == len(markers) * rounds


# -- D7: plan approval criterion coverage (spec §10.3 line 1210) ------------


_CRITERION = "requirement.one#criterion.one"


def _plan_approval(context: ProjectContext, local_store: LocalStore, *, state: str) -> ApprovalView:
    pending = set_approval_pending(context, local_store, subject_type="plan", subject_id="plan.one")
    return set_approval_state(
        context,
        local_store,
        subject_type="plan",
        subject_id="plan.one",
        expected_revision=pending.revision,
        state=state,
    )


def test_plan_approval_rejected_when_criterion_not_covered_by_task(
    tmp_path: Path,
) -> None:
    _root, context = _coverage_project(tmp_path, case_covers=(_CRITERION,))
    local_store = LocalStore(context.state_root)

    with pytest.raises(ApprovalError) as caught:
        _plan_approval(context, local_store, state="approved")
    assert caught.value.code == ErrorCode.INVALID_STATE_TRANSITION
    details = caught.value.details
    assert isinstance(details, Mapping)
    assert details["criterion_not_covered_by_task"] == [_CRITERION]
    assert details["criterion_not_covered_by_active_test_case"] == []
    # The approval stays pending: no state change was written.
    stored = ApprovalStore(local_store, context.state_root).get("plan", "plan.one")
    assert stored is not None
    assert stored.state == "pending"


def test_plan_approval_rejected_when_criterion_not_covered_by_active_test_case(
    tmp_path: Path,
) -> None:
    _root, context = _coverage_project(tmp_path, task_covers=(_CRITERION,))
    local_store = LocalStore(context.state_root)

    with pytest.raises(ApprovalError) as caught:
        _plan_approval(context, local_store, state="approved")
    assert caught.value.code == ErrorCode.INVALID_STATE_TRANSITION
    details = caught.value.details
    assert isinstance(details, Mapping)
    assert details["criterion_not_covered_by_task"] == []
    assert details["criterion_not_covered_by_active_test_case"] == [_CRITERION]


def test_plan_approval_rejected_with_full_missing_list_in_one_call(tmp_path: Path) -> None:
    """Both missing-coverage reasons are reported together, never one at a time."""
    root = _strict_project(tmp_path)
    # Requirement one: criterion.one fully covered; criterion.two uncovered.
    _write_record(
        root,
        "Requirement",
        "requirement.one",
        _requirement_fields()
        | {
            "acceptance_criteria": [
                {
                    "criterion_id": "criterion.one",
                    "description": "Plan records have bounded paths.",
                    "verification_method": "module_test",
                    "required_evidence_kinds": ["assertion_report"],
                },
                {
                    "criterion_id": "criterion.two",
                    "description": "Plan records are bounded.",
                    "verification_method": "module_test",
                    "required_evidence_kinds": ["assertion_report"],
                },
            ]
        },
        revision=1,
    )
    # Requirement two: criterion.three covered by a Task but no active TestCase.
    _write_record(
        root,
        "Requirement",
        "requirement.two",
        _requirement_fields(summary="Second requirement")
        | {
            "acceptance_criteria": [
                {
                    "criterion_id": "criterion.three",
                    "description": "Second criterion.",
                    "verification_method": "module_test",
                    "required_evidence_kinds": ["assertion_report"],
                }
            ]
        },
        revision=1,
    )
    _write_record(
        root,
        "Plan",
        "plan.one",
        _plan_fields(("requirement.one", "requirement.two")),
        revision=1,
    )
    _write_record(root, "PlanStage", "stage.one", _stage_fields("plan.one", ordinal=1), revision=1)
    _write_record(
        root,
        "Task",
        "task.one",
        _task_fields(
            "stage.one",
            satisfies_criterion_ids=(
                "requirement.one#criterion.one",
                "requirement.two#criterion.three",
            ),
        ),
        revision=1,
    )
    _write_record(
        root,
        "ModuleTestCase",
        "case.one",
        _module_test_case_fields(verifies_criterion_ids=("requirement.one#criterion.one",)),
        revision=1,
    )
    context = load_project_context(root)
    local_store = LocalStore(context.state_root)

    with pytest.raises(ApprovalError) as caught:
        _plan_approval(context, local_store, state="approved")
    assert caught.value.code == ErrorCode.INVALID_STATE_TRANSITION
    details = caught.value.details
    assert isinstance(details, Mapping)
    assert details["criterion_not_covered_by_task"] == ["requirement.one#criterion.two"]
    assert details["criterion_not_covered_by_active_test_case"] == [
        "requirement.one#criterion.two",
        "requirement.two#criterion.three",
    ]


def test_plan_approval_passes_when_criteria_fully_covered(tmp_path: Path) -> None:
    _root, context = _coverage_project(
        tmp_path, task_covers=(_CRITERION,), case_covers=(_CRITERION,)
    )
    local_store = LocalStore(context.state_root)

    view = _plan_approval(context, local_store, state="approved")

    assert view.state == "approved"
    assert view.stale is False
    assert view.revision == 1


def test_plan_approval_skips_retired_requirement_criteria(tmp_path: Path) -> None:
    """Coverage is required only for active Requirements of the Plan."""
    _root, context = _coverage_project(tmp_path, lifecycle_status="retired")
    local_store = LocalStore(context.state_root)

    view = _plan_approval(context, local_store, state="approved")

    assert view.state == "approved"


def test_requirement_approval_not_affected_by_coverage_check(tmp_path: Path) -> None:
    """The coverage check applies only to plan subjects, not requirement subjects."""
    _root, context = _coverage_project(tmp_path)
    local_store = LocalStore(context.state_root)
    pending = set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )

    view = set_approval_state(
        context,
        local_store,
        subject_type="requirement",
        subject_id="requirement.one",
        expected_revision=pending.revision,
        state="approved",
    )

    assert view.state == "approved"


def test_plan_non_approved_target_not_affected_by_coverage_check(tmp_path: Path) -> None:
    """The coverage check gates only the ``approved`` target, not other targets."""
    _root, context = _coverage_project(tmp_path)
    local_store = LocalStore(context.state_root)
    pending = set_approval_pending(context, local_store, subject_type="plan", subject_id="plan.one")

    view = set_approval_state(
        context,
        local_store,
        subject_type="plan",
        subject_id="plan.one",
        expected_revision=pending.revision,
        state="changes_requested",
        note="Please assign the criteria.",
    )

    assert view.state == "changes_requested"


# -- Q2: Requirement deletion is guarded by an approved local Approval --------


def _delete_requirement(root: Path, *, expected_revision: int = 1) -> object:
    opened = AsgsApplication.open(root)
    return plan_record_mutation(
        opened,
        DeleteRecordCommand(
            workspace_id=UUID("df7b2dbf-33d4-4f41-996d-0261f5515f5d"),
            request_id="delete-requirement",
            record_type="Requirement",
            record_id="requirement.one",
            expected_revision=expected_revision,
        ),
        "mcp-" + "b" * 64,
    )


def _approved_requirement_approval(context: ProjectContext, local_store: LocalStore) -> None:
    pending = set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )
    set_approval_state(
        context,
        local_store,
        subject_type="requirement",
        subject_id="requirement.one",
        expected_revision=pending.revision,
        state="approved",
    )


def test_requirement_delete_rejected_when_approved_approval_exists(
    tmp_path: Path,
) -> None:
    root, context = _bare_requirement_project(tmp_path)
    _approved_requirement_approval(context, LocalStore(context.state_root))

    with pytest.raises(AsgsError) as caught:
        _delete_requirement(root)
    assert caught.value.code == ErrorCode.REFERENCE_VIOLATION
    assert "retire" in str(caught.value)
    details = caught.value.details
    assert isinstance(details, Mapping)
    assert details["record_id"] == "requirement.one"
    references = details["references"]
    assert isinstance(references, list)
    assert references == [
        {"record_id": "requirement:requirement.one", "reason": "approval_for_requirement"}
    ]
    # The record still exists: the plan was refused, nothing was written.
    opened = AsgsApplication.open(root)
    assert "requirement.one" in opened.records.by_id


def test_requirement_delete_passes_without_any_approval(tmp_path: Path) -> None:
    root, _context = _bare_requirement_project(tmp_path)

    intent = _delete_requirement(root)

    assert intent.operation == "delete"
    assert intent.record_id == "requirement.one"
    assert intent.after_bytes is None
    assert intent.durable_state == "deleted"


def test_requirement_delete_passes_with_non_approved_approval(tmp_path: Path) -> None:
    root, context = _bare_requirement_project(tmp_path)
    local_store = LocalStore(context.state_root)
    set_approval_pending(
        context, local_store, subject_type="requirement", subject_id="requirement.one"
    )

    intent = _delete_requirement(root)

    assert intent.operation == "delete"
    assert intent.after_bytes is None


def test_requirement_delete_after_retire_stays_blocked_by_lifecycle_rule(
    tmp_path: Path,
) -> None:
    """The sanctioned path is retirement, not hard deletion: a retired
    Requirement is terminal and the lifecycle rule keeps rejecting delete."""
    root, context = _bare_requirement_project(tmp_path, lifecycle_status="retired")
    _approved_requirement_approval(context, LocalStore(context.state_root))

    with pytest.raises(AsgsError) as caught:
        _delete_requirement(root, expected_revision=1)
    assert caught.value.code == ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details["required_command"] == "lifecycle_command"
