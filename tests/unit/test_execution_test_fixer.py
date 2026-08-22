"""Eight-step test-fix analysis (Task 2 of the TestFixer full-loop plan).

``analyze_test_binding`` runs the fixed eight checks over every missing path
of a committed TestBinding and reduces the findings to one of the five
classifications (likely_unimplemented / history_incomplete /
repository_incomplete / generated_artifact_unavailable / ambiguous) or None
when the binding is executable or mechanically fixable.  Every fixture is a
real git repository with committed records; the analysis itself must never
write a byte (the read-only test at the bottom proves it).
"""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path
import subprocess

import pytest

from asgs.application import AsgsApplication
from asgs.commands import CreateRecordCommand, RecordBundleCommand
from asgs.errors import AsgsError, ErrorCode
from asgs.execution import test_fixer
from asgs.project import ProjectContext, load_project_context
from asgs.records import with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.path_policy import canonical_record_repo_path
from asgs.schema.registry import load_registry
from asgs.transactions.bundle_writer import commit_mcp_record_bundle
from asgs.workspaces import Workspace, WorkspaceCatalog
from tests.conftest import create_git_project

_TEST_CASE_ID = "moduletestcase.testfixer"
_BINDING_ID = "testbinding.testfixer"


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
    root = create_git_project(tmp_path, "testfixer-project", project_name="testfixer")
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


def _commit_file(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")
    _git(root, "add", "--", rel)
    _git(root, "commit", "-qm", f"add {rel}")


def _index_case_variant(root: Path, rel: str, content: str) -> None:
    """Index a path that differs only in case from a declared one, no worktree file."""
    digest = (
        subprocess.run(
            ["git", "hash-object", "--stdin"],
            cwd=root,
            check=True,
            capture_output=True,
            input=content.encode("utf-8"),
        )
        .stdout.strip()
        .decode("ascii")
    )
    _git(root, "update-index", "--add", "--cacheinfo", f"100644,{digest},{rel}")


def _shallow_clone(tmp_path: Path, source: Path, name: str) -> Path:
    clone = tmp_path / name
    clone.mkdir()
    _git(clone, "init")
    _git(clone, "remote", "add", "origin", str(source))
    _git(clone, "fetch", "--depth", "1", "origin")
    _git(clone, "reset", "--hard", "-q", "FETCH_HEAD")
    return clone


def _sparse_mark(root: Path) -> None:
    sparse_file = root / ".git" / "info" / "sparse-checkout"
    sparse_file.parent.mkdir(parents=True, exist_ok=True)
    sparse_file.write_text("/*\n!/tests/\n", encoding="utf-8")
    _git(root, "config", "core.sparseCheckout", "true")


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
        command_name="bootstrap_testfixer_fixture",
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
        "summary": "Test-fix analysis service test",
        "purpose": "Produce an analysis of a missing test binding.",
        "definition_status": "active",
        "verifies_criterion_ids": ["requirement.testfixer#criterion.testfixer"],
        "required_platforms": ["windows"],
        "required_evidence_kinds": ["assertion_report"],
        "target_module_id": "asgs.execution",
        "inputs": ["a missing test binding"],
        "expected_outputs": ["a deterministic analysis"],
        "setup": ["write the fixture"],
        "fixtures": ["tests/fixtures/testfixer.yaml"],
        "assertions": ["the analysis is read-only"],
        "cleanup": ["remove artifacts"],
    }


def _seed_requirement(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace: Workspace,
    *,
    record_id: str = "requirement.testfixer",
    criterion_id: str = "criterion.testfixer",
) -> None:
    _create_record(
        context,
        catalog,
        workspace,
        request_id=f"seed-requirement-{record_id}",
        record_type="Requirement",
        record_id=record_id,
        fields={
            "summary": "Test-fix requirement",
            "description": "Missing test bindings are analyzed deterministically.",
            "request_type": "new_feature",
            "request_details": {
                "request_type": "new_feature",
                "desired_behavior": "Missing bindings produce a five-class analysis.",
                "affected_users": ["maintainers"],
            },
            "user_stories": [
                {
                    "story_id": "story.testfixer",
                    "actor": "maintainer",
                    "situation": "a binding is missing",
                    "action": "analyzes it",
                    "expected_result": "the analysis is deterministic",
                }
            ],
            "acceptance_criteria": [
                {
                    "criterion_id": criterion_id,
                    "description": "Missing bindings produce a five-class analysis.",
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
    paths: tuple[str, ...] = ("tests/unit/test_a.py",),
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
    paths: tuple[str, ...] = ("tests/unit/test_a.py",),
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


def _commit_records(root: Path) -> None:
    """Commit the record files so a shallow clone carries them along."""
    _git(root, "add", ".agent-state", ".asgs.yaml", ".gitignore")
    _git(root, "commit", "-qm", "seed records")


def _write_raw_binding(root: Path, record_id: str, fields: dict[str, object]) -> None:
    """Write a TestBinding record file directly, bypassing bundle validation.

    The core semantic validator rejects non-canonical path rules (backslash
    separators, parent traversal) at commit time, but a stored record can
    still carry them (older tooling, migrations); analyze must repair them.
    """
    context = load_project_context(root)
    registry = load_registry(context)
    data = with_record_meta(
        {"id": record_id, "type": "TestBinding", **fields},
        1,
        "mcp-" + "b" * 64,
        operation="create",
        new_schema_version="asgs-record/TestBinding/v1",
    )
    repo_path = canonical_record_repo_path(".agent-state", "TestBinding", record_id, data)
    path = root / repo_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_record_bytes("TestBinding", data, registry))


def _analyze(root: Path, binding_id: str = _BINDING_ID) -> test_fixer.TestFixAnalysis:
    context = load_project_context(root)
    return test_fixer.analyze_test_binding(context, AsgsApplication.open(root), binding_id)


def test_path_normalize_is_mechanical(tmp_path: Path) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _commit_file(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _write_raw_binding(
        root,
        _BINDING_ID,
        _binding_fields(paths=(r"tests\unit\a.py",)),
    )
    analysis = _analyze(root)
    assert analysis.resolved is False
    assert analysis.classification is None
    assert len(analysis.modifications) == 1
    modification = analysis.modifications[0]
    assert modification.kind == "path_normalize"
    assert modification.auto_applicable is True
    assert modification.binding_delta == {"paths": ["tests/unit/a.py"]}
    assert analysis.step_findings[0].kind == "mechanical"
    assert analysis.step_findings[0].modification is modification


def test_case_match_unique_is_mechanical(tmp_path: Path) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _seed_binding(context, catalog, workspace, paths=("tests/unit/x.py",))
    _index_case_variant(root, "Tests/unit/x.py", "def test_x():\n    pass\n")
    analysis = _analyze(root)
    assert analysis.classification is None
    modification = analysis.modifications[0]
    assert modification.kind == "case_match"
    assert modification.auto_applicable is True
    assert modification.binding_delta == {"paths": ["Tests/unit/x.py"]}
    assert analysis.step_findings[1].kind == "mechanical"


def test_case_match_dual_variant_is_ambiguous(tmp_path: Path) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _index_case_variant(root, "tests/unit/x.py", "def test_x():\n    pass\n")
    _index_case_variant(root, "Tests/unit/x.py", "def test_x():\n    pass\n")
    _seed_binding(context, catalog, workspace, paths=("TESTS/unit/x.py",))
    analysis = _analyze(root)
    assert analysis.classification == test_fixer.AMBIGUOUS
    assert not any(modification.auto_applicable for modification in analysis.modifications)
    assert analysis.step_findings[1].kind == "candidate"
    assert analysis.step_findings[1].modification is None


def test_relocation_mechanical_for_staged_mv(tmp_path: Path) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _commit_file(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _git(root, "mv", "tests/unit/a.py", "tests/unit/b.py")
    _seed_binding(context, catalog, workspace, paths=("tests/unit/a.py",))
    analysis = _analyze(root)
    assert analysis.resolved is False
    assert analysis.classification is None
    assert len(analysis.modifications) == 1
    modification = analysis.modifications[0]
    assert modification.kind == "relocation"
    assert modification.auto_applicable is True
    assert modification.binding_delta == {"paths": ["tests/unit/b.py"]}
    assert analysis.step_findings[3].kind == "mechanical"


def test_relocation_mechanical_for_committed_mv(tmp_path: Path) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _commit_file(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _git(root, "mv", "tests/unit/a.py", "tests/unit/b.py")
    _git(root, "commit", "-qm", "rename a to b")
    _seed_binding(context, catalog, workspace, paths=("tests/unit/a.py",))
    analysis = _analyze(root)
    assert analysis.classification is None
    modification = analysis.modifications[0]
    assert modification.kind == "relocation"
    assert modification.auto_applicable is True
    assert modification.binding_delta == {"paths": ["tests/unit/b.py"]}
    assert analysis.step_findings[4].kind == "mechanical"


def test_relocation_with_changed_content_is_candidate(tmp_path: Path) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    original = 'def test_a() -> int:\n    """docstring"""\n    value = 1\n    return value\n'
    edited = 'def test_a() -> int:\n    """docstring"""\n    value = 2\n    return value\n'
    _commit_file(root, "tests/unit/a.py", original)
    _git(root, "mv", "tests/unit/a.py", "tests/unit/b.py")
    (root / "tests/unit/b.py").write_text(edited, encoding="utf-8", newline="")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "rename a to b and change its content")
    _seed_binding(context, catalog, workspace, paths=("tests/unit/a.py",))
    analysis = _analyze(root)
    assert analysis.classification == test_fixer.AMBIGUOUS
    relocation = [m for m in analysis.modifications if m.kind == "relocation"]
    assert relocation and relocation[0].auto_applicable is False
    assert analysis.step_findings[4].kind == "candidate"


def test_deleted_without_remainder_is_likely_unimplemented(tmp_path: Path) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _commit_file(root, "tests/unit/f.py", "def test_f():\n    pass\n")
    _git(root, "rm", "-q", "tests/unit/f.py")
    _git(root, "commit", "-qm", "delete f")
    _seed_binding(context, catalog, workspace, paths=("tests/unit/f.py",))
    analysis = _analyze(root)
    assert analysis.classification == test_fixer.LIKELY_UNIMPLEMENTED
    assert len(analysis.modifications) == 1
    modification = analysis.modifications[0]
    assert modification.kind == "creation"
    assert modification.auto_applicable is False
    assert len(analysis.step_findings) == 8
    assert analysis.step_findings[7].kind == "candidate"


def test_shallow_clone_is_history_incomplete(tmp_path: Path) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _commit_file(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _git(root, "rm", "-q", "tests/unit/a.py")
    _git(root, "commit", "-qm", "delete a")
    _seed_binding(context, catalog, workspace, paths=("tests/unit/a.py",))
    _commit_records(root)
    clone = _shallow_clone(tmp_path, root, "shallow")
    analysis = _analyze(clone)
    assert analysis.history_scope.shallow is True
    assert analysis.classification == test_fixer.HISTORY_INCOMPLETE
    assert not any(m.kind == "creation" for m in analysis.modifications)


def test_sparse_checkout_is_repository_incomplete(tmp_path: Path) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _commit_file(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _git(root, "rm", "-q", "tests/unit/a.py")
    _git(root, "commit", "-qm", "delete a")
    _seed_binding(context, catalog, workspace, paths=("tests/unit/a.py",))
    _sparse_mark(root)
    analysis = _analyze(root)
    assert analysis.classification == test_fixer.REPOSITORY_INCOMPLETE
    assert not any(m.kind == "creation" for m in analysis.modifications)


def test_build_command_output_is_generated_artifact(tmp_path: Path) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _seed_binding(
        context,
        catalog,
        workspace,
        paths=("gen/tests/test_a.py",),
        build_command_id="python scripts/build.py",
    )
    analysis = _analyze(root)
    assert analysis.classification == test_fixer.GENERATED_ARTIFACT_UNAVAILABLE
    build_generated = [m for m in analysis.modifications if m.kind == "build_generated"]
    assert build_generated and build_generated[0].auto_applicable is False
    assert analysis.step_findings[5].kind == "candidate"


def test_executable_binding_short_circuits_to_resolved(tmp_path: Path) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _commit_file(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _seed_binding(context, catalog, workspace, paths=("tests/unit/a.py",))
    analysis = _analyze(root)
    assert analysis.resolved is True
    assert analysis.classification is None
    assert analysis.modifications == ()
    assert analysis.step_findings == ()


def test_missing_binding_is_refused(tmp_path: Path) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    with pytest.raises(AsgsError) as caught:
        _analyze(root, binding_id="testbinding.nope")
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "binding_missing"
    assert caught.value.details["binding_id"] == "testbinding.nope"


def test_analysis_is_read_only(tmp_path: Path) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _commit_file(root, "tests/unit/f.py", "def test_f():\n    pass\n")
    _git(root, "rm", "-q", "tests/unit/f.py")
    _git(root, "commit", "-qm", "delete f")
    _seed_binding(context, catalog, workspace, paths=("tests/unit/f.py",))
    _commit_records(root)
    before = _git(root, "status", "--porcelain")
    _analyze(root)
    assert _git(root, "status", "--porcelain") == before
    assert _git(root, "ls-files", "--others", "--exclude-standard") == ""


def test_analysis_is_deterministic(tmp_path: Path) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _commit_file(root, "tests/unit/f.py", "def test_f():\n    pass\n")
    _git(root, "rm", "-q", "tests/unit/f.py")
    _git(root, "commit", "-qm", "delete f")
    _seed_binding(context, catalog, workspace, paths=("tests/unit/f.py",))
    first = _analyze(root)
    second = _analyze(root)
    assert first.resolved == second.resolved
    assert first.classification == second.classification
    assert first.source_commit == second.source_commit
    assert first.index_tree_or_digest == second.index_tree_or_digest
    assert first.worktree_fingerprint == second.worktree_fingerprint
    assert first.catalog_adapter_id == second.catalog_adapter_id
    assert first.catalog_adapter_version == second.catalog_adapter_version
    assert first.catalog_digest == second.catalog_digest
    assert first.history_scope == second.history_scope
    assert first.modifications == second.modifications
    assert first.step_findings == second.step_findings


def _scenario_sparse(tmp_path: Path) -> Path:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _commit_file(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _git(root, "rm", "-q", "tests/unit/a.py")
    _git(root, "commit", "-qm", "delete a")
    _seed_binding(context, catalog, workspace, paths=("tests/unit/a.py",))
    _sparse_mark(root)
    return root


def _scenario_shallow(tmp_path: Path) -> Path:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _commit_file(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _git(root, "rm", "-q", "tests/unit/a.py")
    _git(root, "commit", "-qm", "delete a")
    _seed_binding(context, catalog, workspace, paths=("tests/unit/a.py",))
    _commit_records(root)
    return _shallow_clone(tmp_path, root, "shallow-scenario")


def _scenario_build(tmp_path: Path) -> Path:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _seed_binding(
        context,
        catalog,
        workspace,
        paths=("gen/tests/test_a.py",),
        build_command_id="python scripts/build.py",
    )
    return root


def _scenario_deleted(tmp_path: Path) -> Path:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _commit_file(root, "tests/unit/f.py", "def test_f():\n    pass\n")
    _git(root, "rm", "-q", "tests/unit/f.py")
    _git(root, "commit", "-qm", "delete f")
    _seed_binding(context, catalog, workspace, paths=("tests/unit/f.py",))
    return root


def _scenario_dual_case(tmp_path: Path) -> Path:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _index_case_variant(root, "tests/unit/x.py", "def test_x():\n    pass\n")
    _index_case_variant(root, "Tests/unit/x.py", "def test_x():\n    pass\n")
    _seed_binding(context, catalog, workspace, paths=("TESTS/unit/x.py",))
    return root


@pytest.mark.parametrize(
    "name, scenario",
    [
        ("REPOSITORY_INCOMPLETE", _scenario_sparse),
        ("HISTORY_INCOMPLETE", _scenario_shallow),
        ("GENERATED_ARTIFACT_UNAVAILABLE", _scenario_build),
        ("LIKELY_UNIMPLEMENTED", _scenario_deleted),
        ("AMBIGUOUS", _scenario_dual_case),
    ],
)
def test_five_classification_table(tmp_path: Path, name: str, scenario: object) -> None:
    root = scenario(tmp_path)  # type: ignore[operator]
    analysis = _analyze(root)
    assert analysis.classification == getattr(test_fixer, name)


def test_repository_gate_beats_history_gate(tmp_path: Path) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _commit_file(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _git(root, "rm", "-q", "tests/unit/a.py")
    _git(root, "commit", "-qm", "delete a")
    _seed_binding(context, catalog, workspace, paths=("tests/unit/a.py",))
    _commit_records(root)
    clone = _shallow_clone(tmp_path, root, "sparse-shallow")
    _sparse_mark(clone)
    analysis = _analyze(clone)
    assert analysis.history_scope.shallow is True
    assert analysis.history_scope.sparse is True
    assert analysis.classification == test_fixer.REPOSITORY_INCOMPLETE


def test_history_gate_beats_build_rule(tmp_path: Path) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _seed_binding(
        context,
        catalog,
        workspace,
        paths=("gen/tests/test_a.py",),
        build_command_id="python scripts/build.py",
    )
    _commit_records(root)
    clone = _shallow_clone(tmp_path, root, "shallow-build")
    analysis = _analyze(clone)
    assert analysis.history_scope.shallow is True
    assert analysis.classification == test_fixer.HISTORY_INCOMPLETE
