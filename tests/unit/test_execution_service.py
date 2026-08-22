"""execute_test_binding closed execution-evidence service (Task 4).

The service runs one committed TestBinding outside the workspace write lock
(real pytest / script subprocess, artifacts under
``{state_root}/local/test_runs/{run_id}/``), then commits one TestEvidence
under the lock with a stale check: the binding must still exist, still carry
the expected revision, and still hash to the same definition digest it had
before the run.  A manual/hybrid binding, missing paths, an unresolvable
binding, or a binding that changed during the run are refused with a stable
``INVALID_RECORD`` diagnostic and no evidence; a replay of the same request
returns the original transaction without re-running the tests.
"""

from __future__ import annotations

from importlib.resources import files
import os
from pathlib import Path
import subprocess
from uuid import UUID

import pytest

from asgs.application import AsgsApplication
from asgs.commands import (
    CreateRecordCommand,
    RecordBundleCommand,
    SetOperation,
    UpdateRecordCommand,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.execution import service
from asgs.execution.catalog import catalog_digest, resolve_binding
from asgs.project import ProjectContext, load_project_context
from asgs.transactions.bundle_writer import McpBundleCommitResult, commit_mcp_record_bundle
from asgs.transactions.hashing import blob_hash
from asgs.transactions.mcp_models import derive_mcp_transaction_id
from asgs.workspaces import Workspace, WorkspaceCatalog
from tests.conftest import create_git_project

_OBSERVED_AT = "2026-08-14T00:00:00Z"
_TEST_CASE_ID = "moduletestcase.execution"
_BINDING_ID = "testbinding.execution"
_EVIDENCE_ID = "evidence.execution"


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


def _strict_workspace(
    tmp_path: Path,
) -> tuple[Path, ProjectContext, WorkspaceCatalog, Workspace]:
    root = create_git_project(tmp_path, "execution-project", project_name="execution")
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
    for name in ("field-types.yaml", "fields.yaml"):
        (registry_root / name).write_bytes(package.joinpath(name).read_bytes())
    (root / ".gitignore").write_text(".agent-state/local/\n", encoding="utf-8", newline="")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "install strict core registry")
    context = load_project_context(root)
    catalog = WorkspaceCatalog(tmp_path / "catalog" / "workspaces.yaml")
    workspace = catalog.attach(root)
    return root, context, catalog, workspace


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _mini_green(root: Path) -> None:
    _write(root, "src/mini/__init__.py", "")
    _write(root, "src/mini/impl.py", "def double(value: int) -> int:\n    return value * 2\n")
    _write(
        root,
        "tests/unit/test_pass.py",
        "from mini.impl import double\n\ndef test_pass() -> None:\n    assert double(21) == 42\n",
    )


def _mini_red(root: Path) -> None:
    _write(root, "tests/unit/test_fail.py", "def test_fail() -> None:\n    assert 1 == 2\n")


def _write_script(root: Path, rel: str, *, nt: str, sh: str) -> str:
    """Write an executable mini script; return its project-root-relative path."""
    if os.name == "nt":
        ext, body = ".cmd", "@echo off\r\n" + nt
    else:
        ext, body = ".sh", "#!/bin/sh\n" + sh
    path = root / f"{rel}{ext}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o755)
    return f"{rel}{ext}"


def _create_record(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace: Workspace,
    *,
    request_id: str,
    record_type: str,
    record_id: str,
    fields: dict[str, object],
) -> None:
    command = RecordBundleCommand(
        workspace_id=workspace.workspace_id,
        request_id=request_id,
        command_name="bootstrap_execution_fixture",
        commands=(
            CreateRecordCommand(
                workspace_id=workspace.workspace_id,
                request_id=request_id,
                record_type=record_type,
                record_id=record_id,
                expected_revision=0,
                fields=fields,
            ),
        ),
    )
    assert commit_mcp_record_bundle(context, catalog, command).idempotent is False


def _test_case_fields() -> dict[str, object]:
    return {
        "summary": "Execution service test",
        "purpose": "Produce committed evidence for an executed binding.",
        "definition_status": "active",
        "verifies_criterion_ids": ["requirement.execution#criterion.execution"],
        "required_platforms": ["windows"],
        "required_evidence_kinds": ["assertion_report"],
        "target_module_id": "asgs.execution",
        "inputs": ["an executed binding"],
        "expected_outputs": ["committed TestEvidence"],
        "setup": ["write the fixture"],
        "fixtures": ["tests/fixtures/execution.yaml"],
        "assertions": ["the binding run is attested"],
        "cleanup": ["remove artifacts"],
    }


def _seed_requirement(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace: Workspace,
    *,
    record_id: str = "requirement.execution",
    criterion_id: str = "criterion.execution",
) -> None:
    _create_record(
        context,
        catalog,
        workspace,
        request_id=f"seed-requirement-{record_id}",
        record_type="Requirement",
        record_id=record_id,
        fields={
            "summary": "Execution requirement",
            "description": "Execution evidence is committed and stale-checked.",
            "request_type": "new_feature",
            "request_details": {
                "request_type": "new_feature",
                "desired_behavior": "Executed bindings produce committed evidence.",
                "affected_users": ["maintainers"],
            },
            "user_stories": [
                {
                    "story_id": "story.execution",
                    "actor": "maintainer",
                    "situation": "a binding is executed",
                    "action": "commits its evidence",
                    "expected_result": "the TestEvidence is durable",
                }
            ],
            "acceptance_criteria": [
                {
                    "criterion_id": criterion_id,
                    "description": "Executed bindings produce committed evidence.",
                    "verification_method": "module_test",
                    "required_evidence_kinds": ["assertion_report"],
                }
            ],
            "must_not_happen": [],
            "must_not_change": [],
            "lifecycle_status": "active",
        },
    )


def _binding_fields(
    *,
    test_case_id: str = _TEST_CASE_ID,
    test_method: str = "framework_test",
    paths: tuple[str, ...] = ("tests/unit/test_pass.py",),
    **extra: object,
) -> dict[str, object]:
    fields: dict[str, object] = {
        "test_case_id": test_case_id,
        "test_method": test_method,
        "paths": list(paths),
        "supported_platforms": ["windows"],
        "artifact_role": "source_test",
        "covers_step_ids": [],
        "produces_evidence_kinds": ["assertion_report"],
    }
    fields.update(extra)
    return fields


def _seed_binding(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace: Workspace,
    *,
    binding_id: str = _BINDING_ID,
    test_case_id: str = _TEST_CASE_ID,
    test_method: str = "framework_test",
    paths: tuple[str, ...] = ("tests/unit/test_pass.py",),
    **extra: object,
) -> None:
    _seed_requirement(context, catalog, workspace)
    _create_record(
        context,
        catalog,
        workspace,
        request_id=f"seed-case-{test_case_id}",
        record_type="ModuleTestCase",
        record_id=test_case_id,
        fields=_test_case_fields(),
    )
    _create_record(
        context,
        catalog,
        workspace,
        request_id=f"seed-binding-{binding_id}",
        record_type="TestBinding",
        record_id=binding_id,
        fields=_binding_fields(
            test_case_id=test_case_id, test_method=test_method, paths=paths, **extra
        ),
    )


def _update_binding(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace: Workspace,
    *,
    request_id: str,
    binding_id: str,
    expected_revision: int,
    operations: tuple[SetOperation, ...],
) -> None:
    command = RecordBundleCommand(
        workspace_id=workspace.workspace_id,
        request_id=request_id,
        command_name="bootstrap_execution_fixture",
        commands=(
            UpdateRecordCommand(
                workspace_id=workspace.workspace_id,
                request_id=request_id,
                record_type="TestBinding",
                record_id=binding_id,
                expected_revision=expected_revision,
                operations=operations,
            ),
        ),
    )
    assert commit_mcp_record_bundle(context, catalog, command).idempotent is False


def _call(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace: Workspace,
    *,
    request_id: str,
    binding_id: str = _BINDING_ID,
    expected_revision: int = 1,
    evidence_id: str = _EVIDENCE_ID,
    observed_at: str = _OBSERVED_AT,
    timeout_s: float = 120.0,
) -> McpBundleCommitResult:
    return service.execute_test_binding(
        context,
        catalog,
        workspace.workspace_id,
        request_id=request_id,
        binding_id=binding_id,
        expected_revision=expected_revision,
        evidence_id=evidence_id,
        observed_at=observed_at,
        timeout_s=timeout_s,
    )


def _tree_snapshot(root: Path) -> dict[str, bytes]:
    """Snapshot non-Git files except the ignored local area and pytest's cache."""
    snapshot: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if (
            ".git" in relative.parts
            or ".pytest_cache" in relative.parts
            or "__pycache__" in relative.parts
        ):
            continue
        if not path.is_file():
            continue
        if relative.parts[:2] == (".agent-state", "local"):
            continue
        snapshot[relative.as_posix()] = path.read_bytes()
    return snapshot


def _assert_no_evidence_committed(root: Path, request_id: str, workspace_id: UUID) -> None:
    transaction_id = derive_mcp_transaction_id(workspace_id, request_id)
    assert not (
        root / ".agent-state" / "records" / "test_evidence" / f"{_EVIDENCE_ID}.yaml"
    ).exists()
    assert not (root / ".agent-state" / "tmp" / "transactions" / f"{transaction_id}.yaml").exists()
    assert not (
        root / ".agent-state" / "transactions" / "commits" / f"{transaction_id}.yaml"
    ).exists()


class TestCommittedEvidence:
    def test_green_framework_binding_commits_evidence_with_artifacts_and_digests(
        self, tmp_path: Path
    ) -> None:
        root, context, catalog, workspace = _strict_workspace(tmp_path)
        _mini_green(root)
        _seed_binding(context, catalog, workspace, runner_id="pytest")
        request_id = "execute-green"
        result = _call(context, catalog, workspace, request_id=request_id)
        transaction_id = derive_mcp_transaction_id(workspace.workspace_id, request_id)
        assert result.idempotent is False
        assert result.transaction_id == transaction_id
        assert len(result.changes) == 1
        change = result.changes[0]
        assert change.operation == "create"
        assert change.record_id == _EVIDENCE_ID
        assert change.record_type == "TestEvidence"
        assert change.revision == 1

        opened = AsgsApplication.open(root)
        evidence = opened.records.by_id[_EVIDENCE_ID]
        assert evidence.type == "TestEvidence"
        assert evidence.data["test_case_id"] == _TEST_CASE_ID
        assert evidence.data["test_binding_id"] == _BINDING_ID
        assert evidence.data["outcome"] == "passed"
        assert "failure_class" not in evidence.data
        assert evidence.data["evidence_kind"] == "assertion_report"
        assert evidence.data["observed_at"] == _OBSERVED_AT
        assert evidence.data["tested_commit"] == _git(root, "rev-parse", "HEAD")
        assert evidence.data["test_case_definition_digest"].startswith("sha256:")
        assert evidence.data["test_binding_definition_digest"].startswith("sha256:")
        assert evidence.data["tested_tree_digest"]
        binding = opened.records.by_id[_BINDING_ID]
        resolved = resolve_binding(binding, context)
        assert evidence.data["tested_paths_digest"] == catalog_digest(resolved)

        # pytest-family artifact priority: coverage.json before junit.xml.
        expected_location = f".agent-state/local/test_runs/{transaction_id}/coverage.json"
        assert evidence.data["artifact_location"] == expected_location
        artifact_path = root / expected_location
        assert artifact_path.is_file()
        assert evidence.data["artifact_digest"] == blob_hash(artifact_path.read_bytes())

        # Artifacts land in the Git-ignored local run area.
        run_dir = root / ".agent-state" / "local" / "test_runs" / transaction_id
        assert (run_dir / "junit.xml").is_file()
        assert (run_dir / "coverage.json").is_file()
        assert (run_dir / "out.log").is_file()
        assert _git(root, "check-ignore", f".agent-state/local/test_runs/{transaction_id}")
        assert (
            root / ".agent-state" / "records" / "test_evidence" / f"{_EVIDENCE_ID}.yaml"
        ).is_file()

    def test_failing_framework_binding_commits_failed_evidence(self, tmp_path: Path) -> None:
        root, context, catalog, workspace = _strict_workspace(tmp_path)
        _mini_red(root)
        _seed_binding(context, catalog, workspace, paths=("tests/unit/test_fail.py",))
        result = _call(context, catalog, workspace, request_id="execute-red")
        assert result.idempotent is False
        opened = AsgsApplication.open(root)
        evidence = opened.records.by_id[_EVIDENCE_ID]
        assert evidence.data["outcome"] == "failed"
        assert evidence.data["failure_class"] == "assertion_failed"
        assert evidence.data["evidence_kind"] == "assertion_report"
        # No src tree means no coverage artifact: junit.xml is the primary.
        assert evidence.data["artifact_location"].endswith("/junit.xml")
        run_dir = root / ".agent-state" / "local" / "test_runs" / result.transaction_id
        assert (run_dir / "junit.xml").is_file()

    def test_script_binding_commits_build_result_evidence(self, tmp_path: Path) -> None:
        root, context, catalog, workspace = _strict_workspace(tmp_path)
        target = _write_script(
            root,
            "scripts/ok",
            nt="echo hello-from-script\nexit /b 0",
            sh="echo hello-from-script\nexit 0",
        )
        _seed_binding(context, catalog, workspace, test_method="script", paths=(target,))
        result = _call(context, catalog, workspace, request_id="execute-script")
        opened = AsgsApplication.open(root)
        evidence = opened.records.by_id[_EVIDENCE_ID]
        assert evidence.data["outcome"] == "passed"
        assert "failure_class" not in evidence.data
        assert evidence.data["evidence_kind"] == "build_result"
        # Script runs attest the out.log artifact.
        assert evidence.data["artifact_location"].endswith("/out.log")
        run_dir = root / ".agent-state" / "local" / "test_runs" / result.transaction_id
        assert "hello-from-script" in (run_dir / "out.log").read_text(encoding="utf-8")

    def test_framework_binding_without_runner_id_defaults_to_pytest(self, tmp_path: Path) -> None:
        root, context, catalog, workspace = _strict_workspace(tmp_path)
        _mini_green(root)
        _seed_binding(context, catalog, workspace)
        result = _call(context, catalog, workspace, request_id="execute-default-runner")
        assert result.idempotent is False
        opened = AsgsApplication.open(root)
        assert opened.records.by_id[_EVIDENCE_ID].data["outcome"] == "passed"
        assert opened.records.by_id[_EVIDENCE_ID].data["evidence_kind"] == "assertion_report"


class TestPreflightRefusals:
    @pytest.mark.parametrize("method", ["manual", "hybrid"])
    def test_manual_and_hybrid_are_refused_with_manual_only(
        self, tmp_path: Path, method: str
    ) -> None:
        root, context, catalog, workspace = _strict_workspace(tmp_path)
        _mini_green(root)
        _seed_binding(context, catalog, workspace, test_method=method)
        before = _tree_snapshot(root)
        with pytest.raises(AsgsError) as caught:
            _call(context, catalog, workspace, request_id=f"execute-{method}")
        assert caught.value.code is ErrorCode.INVALID_RECORD
        assert caught.value.details["reason"] == "manual_only"
        assert _tree_snapshot(root) == before

    def test_missing_paths_are_refused_with_paths_missing(self, tmp_path: Path) -> None:
        root, context, catalog, workspace = _strict_workspace(tmp_path)
        _seed_binding(context, catalog, workspace, paths=("tests/unit/test_gone.py",))
        before = _tree_snapshot(root)
        with pytest.raises(AsgsError) as caught:
            _call(context, catalog, workspace, request_id="execute-missing-paths")
        assert caught.value.code is ErrorCode.INVALID_RECORD
        assert caught.value.details["reason"] == "paths_missing"
        assert _tree_snapshot(root) == before

    def test_unresolvable_binding_is_refused_with_binding_missing(self, tmp_path: Path) -> None:
        root, context, catalog, workspace = _strict_workspace(tmp_path)
        before = _tree_snapshot(root)
        with pytest.raises(AsgsError) as caught:
            _call(
                context,
                catalog,
                workspace,
                request_id="execute-no-binding",
                binding_id="testbinding.never",
            )
        assert caught.value.code is ErrorCode.INVALID_RECORD
        assert caught.value.details["reason"] == "binding_missing"
        assert _tree_snapshot(root) == before

    def test_non_binding_record_is_refused_with_binding_missing(self, tmp_path: Path) -> None:
        root, context, catalog, workspace = _strict_workspace(tmp_path)
        _seed_requirement(context, catalog, workspace, record_id="requirement.wrongtype")
        with pytest.raises(AsgsError) as caught:
            _call(
                context,
                catalog,
                workspace,
                request_id="execute-wrong-type",
                binding_id="requirement.wrongtype",
            )
        assert caught.value.code is ErrorCode.INVALID_RECORD
        assert caught.value.details["reason"] == "binding_missing"


class TestStaleCheck:
    def test_stale_expected_revision_is_binding_changed(self, tmp_path: Path) -> None:
        root, context, catalog, workspace = _strict_workspace(tmp_path)
        _mini_green(root)
        _seed_binding(context, catalog, workspace, runner_id="pytest")
        request_id = "execute-stale"
        before = _tree_snapshot(root)
        with pytest.raises(AsgsError) as caught:
            _call(context, catalog, workspace, request_id=request_id, expected_revision=2)
        assert caught.value.code is ErrorCode.INVALID_RECORD
        assert caught.value.details["reason"] == "binding_changed"
        assert _tree_snapshot(root) == before
        _assert_no_evidence_committed(root, request_id, workspace.workspace_id)

    def test_definition_changed_binding_is_binding_changed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root, context, catalog, workspace = _strict_workspace(tmp_path)
        _mini_green(root)
        _seed_binding(
            context,
            catalog,
            workspace,
            paths=("tests/unit/test_pass.py",),
            runner_id="pytest",
        )
        real_run = service._run_binding

        def mutate_during_run(
            context_: ProjectContext,
            resolved: object,
            *,
            run_id: str,
            timeout_s: float,
        ) -> object:
            # A concurrent writer changes the binding's definition while the
            # tests are running; the commit-time stale check must refuse it.
            _update_binding(
                context,
                catalog,
                workspace,
                request_id="update-during-run",
                binding_id=_BINDING_ID,
                expected_revision=1,
                operations=(
                    SetOperation(
                        field="paths",
                        value=["tests/unit/test_pass.py", "src/mini/impl.py"],
                    ),
                ),
            )
            return real_run(context_, resolved, run_id=run_id, timeout_s=timeout_s)

        monkeypatch.setattr(service, "_run_binding", mutate_during_run)
        request_id = "execute-changed"
        with pytest.raises(AsgsError) as caught:
            # Revision 2 is the post-update revision: the revision check passes
            # and the definition digest mismatch is what refuses the evidence.
            _call(context, catalog, workspace, request_id=request_id, expected_revision=2)
        assert caught.value.code is ErrorCode.INVALID_RECORD
        assert caught.value.details["reason"] == "binding_changed"
        _assert_no_evidence_committed(root, request_id, workspace.workspace_id)


class TestIdempotentReplay:
    def test_replay_returns_original_transaction_without_rerunning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root, context, catalog, workspace = _strict_workspace(tmp_path)
        _mini_green(root)
        _seed_binding(context, catalog, workspace, runner_id="pytest")
        request_id = "execute-replay"
        first = _call(context, catalog, workspace, request_id=request_id)

        calls: list[str] = []
        real_runner = service.pytest_runner

        def counting(context_: ProjectContext, *, run_id: str, **kwargs: object) -> object:
            calls.append(run_id)
            return real_runner(context_, run_id=run_id, **kwargs)

        monkeypatch.setattr(service, "pytest_runner", counting)

        run_dir = root / ".agent-state" / "local" / "test_runs" / first.transaction_id
        before_bytes = {
            path.relative_to(run_dir).as_posix(): path.read_bytes()
            for path in run_dir.rglob("*")
            if path.is_file()
        }

        replay = _call(context, catalog, workspace, request_id=request_id)
        assert replay.idempotent is True
        assert replay.transaction_id == first.transaction_id
        assert replay.transaction_hash == first.transaction_hash
        assert replay.changes == first.changes
        assert calls == []
        after_bytes = {
            path.relative_to(run_dir).as_posix(): path.read_bytes()
            for path in run_dir.rglob("*")
            if path.is_file()
        }
        assert after_bytes == before_bytes
