"""test_fix_apply and its stale / head_changed concurrency checks (Task 4).

``test_fix_apply`` consumes one recorded proposal (located by the
workspace/request-derived proposal_id and the ``proposal_digest``) and
applies exactly one mechanical modification to the TestBinding record under
the fixed order of plan §6: HEAD precheck (``head_changed``), bound-value
fast path (``test_fix_stale``), durable replay, authoritative recheck,
mechanical judgment (``test_fix_ambiguous``), binding rewrite, pre-commit
resolution proof (``fix_not_resolvable``), and the durable commit.  Every
refusal is zero-write; a replay returns the original transaction unchanged.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from asgs.application import AsgsApplication
from asgs.errors import AsgsError, ErrorCode
from asgs.execution import apply
from asgs.execution import proposals
from asgs.execution import test_fixer
from asgs.execution.catalog import resolve_binding
from asgs.project import ProjectContext, load_project_context
from asgs.records import LoadedRecord
from asgs.transactions.locking import record_revision
from asgs.transactions.mcp_models import derive_mcp_transaction_id
from asgs.workspaces import Workspace, WorkspaceCatalog
from tests.unit.test_execution_test_fixer import (
    _BINDING_ID,
    _binding_fields,
    _commit_file,
    _git,
    _index_case_variant,
    _seed_binding,
    _strict_workspace,
    _write_raw_binding,
)


def _fixture(tmp_path: Path) -> tuple[Path, ProjectContext, WorkspaceCatalog, Workspace]:
    """Relocation fixture: ``tests/unit/a.py`` was moved to ``tests/unit/b.py``."""
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _commit_file(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _git(root, "mv", "tests/unit/a.py", "tests/unit/b.py")
    _seed_binding(context, catalog, workspace, paths=("tests/unit/a.py",))
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed apply fixture")
    assert _git(root, "status", "--porcelain") == ""
    return root, context, catalog, workspace


def _analyze(root: Path, binding_id: str = _BINDING_ID) -> test_fixer.TestFixAnalysis:
    context = load_project_context(root)
    return test_fixer.analyze_test_binding(context, AsgsApplication.open(root), binding_id)


def _record(
    root: Path,
    workspace: Workspace,
    analysis: test_fixer.TestFixAnalysis,
    request_id: str,
) -> proposals.ProposalDocument:
    proposal_id = derive_mcp_transaction_id(workspace.workspace_id, request_id)
    return proposals.record_proposal(root / ".agent-state", analysis, proposal_id=proposal_id)


def _apply_call(
    root: Path,
    catalog: WorkspaceCatalog,
    workspace: Workspace,
    *,
    request_id: str,
    proposal_digest: str,
    expected_checkpoint: str,
):
    return apply.test_fix_apply(
        load_project_context(root),
        catalog,
        workspace.workspace_id,
        request_id=request_id,
        proposal_digest=proposal_digest,
        expected_checkpoint=expected_checkpoint,
    )


def _zero_writes(root: Path, before_status: str) -> None:
    """A refusal commits no record change and no transaction.

    The write lock file under ``.agent-state/tmp/`` is the only permitted
    side effect (it appears in the status when the refusal happens under the
    lock); the transaction journal must stay empty.
    """
    status = _git(root, "status", "--porcelain")
    assert [line for line in status.splitlines() if ".agent-state/tmp/" not in line] == [
        line for line in before_status.splitlines() if ".agent-state/tmp/" not in line
    ]
    transactions = root / ".agent-state" / "tmp" / "transactions"
    assert not transactions.exists() or list(transactions.iterdir()) == []


def _binding(root: Path) -> LoadedRecord:
    return AsgsApplication.open(root).records.by_id[_BINDING_ID]


# -- error code registration -------------------------------------------------


def test_new_error_codes_are_registered() -> None:
    assert ErrorCode.TEST_FIX_STALE.value == "test_fix_stale"
    assert ErrorCode.TEST_FIX_AMBIGUOUS.value == "test_fix_ambiguous"


# -- head_changed ------------------------------------------------------------


def test_head_changed_after_commit_is_refused(tmp_path: Path) -> None:
    root, context, catalog, workspace = _fixture(tmp_path)
    request_id = "apply-head-changed"
    analysis = _analyze(root)
    document = _record(root, workspace, analysis, request_id)
    _commit_file(root, "tests/unit/extra.py", "def test_extra():\n    pass\n")
    before_status = _git(root, "status", "--porcelain")
    with pytest.raises(AsgsError) as caught:
        _apply_call(
            root,
            catalog,
            workspace,
            request_id=request_id,
            proposal_digest=document.proposal_digest,
            expected_checkpoint=analysis.source_commit,
        )
    assert caught.value.code is ErrorCode.GIT_HEAD_CHANGED
    assert caught.value.details["reason"] == "head_changed"
    assert caught.value.details["head"] != analysis.source_commit
    _zero_writes(root, before_status)


def test_wrong_expected_checkpoint_is_head_changed(tmp_path: Path) -> None:
    root, _context, catalog, workspace = _fixture(tmp_path)
    request_id = "apply-wrong-checkpoint"
    analysis = _analyze(root)
    document = _record(root, workspace, analysis, request_id)
    before_status = _git(root, "status", "--porcelain")
    with pytest.raises(AsgsError) as caught:
        _apply_call(
            root,
            catalog,
            workspace,
            request_id=request_id,
            proposal_digest=document.proposal_digest,
            expected_checkpoint="a" * 40,
        )
    assert caught.value.code is ErrorCode.GIT_HEAD_CHANGED
    assert caught.value.details["reason"] == "head_changed"
    _zero_writes(root, before_status)


# -- test_fix_stale ----------------------------------------------------------


def test_index_change_is_stale(tmp_path: Path) -> None:
    root, _context, catalog, workspace = _fixture(tmp_path)
    request_id = "apply-stale-index"
    analysis = _analyze(root)
    document = _record(root, workspace, analysis, request_id)
    path = root / "extra.py"
    path.write_text("def test_extra():\n    pass\n", encoding="utf-8", newline="")
    _git(root, "add", "--", "extra.py")
    before_status = _git(root, "status", "--porcelain")
    with pytest.raises(AsgsError) as caught:
        _apply_call(
            root,
            catalog,
            workspace,
            request_id=request_id,
            proposal_digest=document.proposal_digest,
            expected_checkpoint=analysis.source_commit,
        )
    assert caught.value.code is ErrorCode.TEST_FIX_STALE
    assert caught.value.details["field"] == "index_tree_or_digest"
    _zero_writes(root, before_status)


def test_untracked_file_is_stale(tmp_path: Path) -> None:
    root, _context, catalog, workspace = _fixture(tmp_path)
    request_id = "apply-stale-fingerprint"
    analysis = _analyze(root)
    document = _record(root, workspace, analysis, request_id)
    (root / "scratch.txt").write_text("scratch\n", encoding="utf-8", newline="")
    before_status = _git(root, "status", "--porcelain")
    with pytest.raises(AsgsError) as caught:
        _apply_call(
            root,
            catalog,
            workspace,
            request_id=request_id,
            proposal_digest=document.proposal_digest,
            expected_checkpoint=analysis.source_commit,
        )
    assert caught.value.code is ErrorCode.TEST_FIX_STALE
    assert caught.value.details["field"] == "worktree_fingerprint"
    _zero_writes(root, before_status)


def test_binding_change_is_stale_catalog_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _context, catalog, workspace = _fixture(tmp_path)
    request_id = "apply-stale-catalog"
    analysis = _analyze(root)
    document = _record(root, workspace, analysis, request_id)
    # Rewrite the binding record (selector change) without touching the
    # index: the catalog digest branch fires only when the git-visible state
    # is unchanged, so the fingerprint probe is pinned to the analysis value.
    _write_raw_binding(
        root,
        _BINDING_ID,
        _binding_fields(paths=("tests/unit/a.py",), selector="changed-selector"),
    )
    monkeypatch.setattr(
        apply, "worktree_fingerprint", lambda context: analysis.worktree_fingerprint
    )
    before_status = _git(root, "status", "--porcelain")
    with pytest.raises(AsgsError) as caught:
        _apply_call(
            root,
            catalog,
            workspace,
            request_id=request_id,
            proposal_digest=document.proposal_digest,
            expected_checkpoint=analysis.source_commit,
        )
    assert caught.value.code is ErrorCode.TEST_FIX_STALE
    assert caught.value.details["field"] == "catalog_digest"
    _zero_writes(root, before_status)


# -- mechanical application --------------------------------------------------


def test_mechanical_relocation_applies(tmp_path: Path) -> None:
    root, _context, catalog, workspace = _fixture(tmp_path)
    request_id = "apply-relocation"
    analysis = _analyze(root)
    assert analysis.classification is None
    assert analysis.binding_revision == 1
    assert analysis.modifications[0].kind == "relocation"
    assert analysis.modifications[0].auto_applicable is True
    document = _record(root, workspace, analysis, request_id)

    result = _apply_call(
        root,
        catalog,
        workspace,
        request_id=request_id,
        proposal_digest=document.proposal_digest,
        expected_checkpoint=analysis.source_commit,
    )
    assert result.idempotent is False
    assert result.transaction_id == derive_mcp_transaction_id(workspace.workspace_id, request_id)
    assert tuple(change.operation for change in result.changes) == ("update",)
    assert tuple(change.record_id for change in result.changes) == (_BINDING_ID,)
    assert tuple(change.record_type for change in result.changes) == ("TestBinding",)
    assert tuple(change.revision for change in result.changes) == (2,)

    binding = _binding(root)
    assert binding.data["paths"] == ("tests/unit/b.py",)  # frozen record data
    assert record_revision(binding.data) == 2
    resolved = resolve_binding(binding, load_project_context(root))
    assert resolved.executable is True
    assert resolved.paths == ("tests/unit/b.py",)


def test_replay_returns_original_transaction(tmp_path: Path) -> None:
    root, _context, catalog, workspace = _fixture(tmp_path)
    request_id = "apply-replay"
    analysis = _analyze(root)
    document = _record(root, workspace, analysis, request_id)

    first = _apply_call(
        root,
        catalog,
        workspace,
        request_id=request_id,
        proposal_digest=document.proposal_digest,
        expected_checkpoint=analysis.source_commit,
    )
    binding_path = root / ".agent-state" / "records" / "test_bindings" / f"{_BINDING_ID}.yaml"
    recorded_bytes = binding_path.read_bytes()

    second = _apply_call(
        root,
        catalog,
        workspace,
        request_id=request_id,
        proposal_digest=document.proposal_digest,
        expected_checkpoint=analysis.source_commit,
    )
    assert second.idempotent is True
    assert second.transaction_id == first.transaction_id
    assert second.changes == first.changes
    assert binding_path.read_bytes() == recorded_bytes
    assert _binding(root).data["paths"] == ("tests/unit/b.py",)


# -- test_fix_ambiguous ------------------------------------------------------


@pytest.mark.parametrize(
    ("fixture", "expected_kind"),
    (
        pytest.param("creation", "creation", id="creation"),
        pytest.param("build", "build_generated", id="build_generated"),
        pytest.param("catalog", "catalog_relocation", id="catalog_relocation"),
        pytest.param("related", "related_candidate", id="related_candidate"),
    ),
)
def test_candidate_proposal_is_ambiguous(tmp_path: Path, fixture: str, expected_kind: str) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    if fixture == "creation":
        _commit_file(root, "tests/unit/f.py", "def test_f():\n    pass\n")
        _git(root, "rm", "-q", "tests/unit/f.py")
        _git(root, "commit", "-qm", "delete f")
        _seed_binding(context, catalog, workspace, paths=("tests/unit/f.py",))
    elif fixture == "build":
        _seed_binding(
            context,
            catalog,
            workspace,
            paths=("gen/tests/test_a.py",),
            build_command_id="python scripts/build.py",
        )
    elif fixture == "catalog":
        _commit_file(root, "tests/other/a.py", "def test_a():\n    pass\n")
        _seed_binding(context, catalog, workspace, paths=("tests/unit/a.py",))
    elif fixture == "related":
        _commit_file(root, "tests/unit/b.py", "def test_b():\n    pass\n")
        _seed_binding(context, catalog, workspace, paths=("tests/unit/a.py",))
    else:  # pragma: no cover - parametrization closes the fixture set.
        raise AssertionError(f"unknown fixture: {fixture!r}")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed candidate fixture")

    request_id = f"apply-ambiguous-{fixture}"
    analysis = _analyze(root)
    assert not any(item.auto_applicable for item in analysis.modifications)
    assert expected_kind in {item.kind for item in analysis.modifications}
    document = _record(root, workspace, analysis, request_id)
    before_status = _git(root, "status", "--porcelain")

    with pytest.raises(AsgsError) as caught:
        _apply_call(
            root,
            catalog,
            workspace,
            request_id=request_id,
            proposal_digest=document.proposal_digest,
            expected_checkpoint=analysis.source_commit,
        )
    assert caught.value.code is ErrorCode.TEST_FIX_AMBIGUOUS
    assert caught.value.details["candidates"]
    assert all(
        candidate["auto_applicable"] is False for candidate in caught.value.details["candidates"]
    )
    _zero_writes(root, before_status)


def test_resolved_proposal_is_ambiguous(tmp_path: Path) -> None:
    root, context, catalog, workspace = _strict_workspace(tmp_path)
    _commit_file(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _seed_binding(context, catalog, workspace, paths=("tests/unit/a.py",))
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed resolved fixture")

    request_id = "apply-resolved"
    analysis = _analyze(root)
    assert analysis.resolved is True
    document = _record(root, workspace, analysis, request_id)
    before_status = _git(root, "status", "--porcelain")

    with pytest.raises(AsgsError) as caught:
        _apply_call(
            root,
            catalog,
            workspace,
            request_id=request_id,
            proposal_digest=document.proposal_digest,
            expected_checkpoint=analysis.source_commit,
        )
    assert caught.value.code is ErrorCode.TEST_FIX_AMBIGUOUS
    assert caught.value.details["reason"] == "no_applicable_modification"
    _zero_writes(root, before_status)


# -- pre-commit validation ---------------------------------------------------


def test_fix_not_resolvable_is_refused(tmp_path: Path) -> None:
    root, _context, catalog, workspace = _strict_workspace(tmp_path)
    _seed_binding(load_project_context(root), catalog, workspace, paths=("tests/unit/x.py",))
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed case fixture")
    # The case variant exists in the index only, never in the worktree (and
    # only after the commit — ``git add -A`` would prune a cacheinfo entry
    # whose worktree file is absent): the repair points the binding at a
    # path no file system entry satisfies.
    _index_case_variant(root, "Tests/unit/x.py", "def test_x():\n    pass\n")

    request_id = "apply-not-resolvable"
    analysis = _analyze(root)
    assert analysis.modifications[0].kind == "case_match"
    document = _record(root, workspace, analysis, request_id)
    before_status = _git(root, "status", "--porcelain")

    with pytest.raises(AsgsError) as caught:
        _apply_call(
            root,
            catalog,
            workspace,
            request_id=request_id,
            proposal_digest=document.proposal_digest,
            expected_checkpoint=analysis.source_commit,
        )
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "fix_not_resolvable"
    _zero_writes(root, before_status)


def test_forbidden_binding_state_field_is_refused(tmp_path: Path) -> None:
    root, _context, catalog, workspace = _fixture(tmp_path)
    request_id = "apply-forbidden-field"
    analysis = _analyze(root)
    modification = analysis.modifications[0]
    tampered = replace(
        analysis,
        modifications=(
            replace(
                modification,
                binding_delta={**modification.binding_delta, "binding_state": "pending"},
            ),
        ),
    )
    document = _record(root, workspace, tampered, request_id)
    before_status = _git(root, "status", "--porcelain")

    with pytest.raises(AsgsError) as caught:
        _apply_call(
            root,
            catalog,
            workspace,
            request_id=request_id,
            proposal_digest=document.proposal_digest,
            expected_checkpoint=analysis.source_commit,
        )
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "forbidden_update_field"
    assert caught.value.details["field"] == "binding_state"
    _zero_writes(root, before_status)


# -- proposal lookup ---------------------------------------------------------


def test_fabricated_proposal_digest_is_not_found(tmp_path: Path) -> None:
    root, _context, catalog, workspace = _fixture(tmp_path)
    request_id = "apply-fabricated-digest"
    analysis = _analyze(root)
    _record(root, workspace, analysis, request_id)
    before_status = _git(root, "status", "--porcelain")

    with pytest.raises(AsgsError) as caught:
        _apply_call(
            root,
            catalog,
            workspace,
            request_id=request_id,
            proposal_digest="sha256:" + "0" * 64,
            expected_checkpoint=analysis.source_commit,
        )
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "proposal_not_found"
    assert caught.value.details["detail"] == "proposal_digest_mismatch"
    _zero_writes(root, before_status)


def test_missing_proposal_is_not_found(tmp_path: Path) -> None:
    root, _context, catalog, workspace = _fixture(tmp_path)
    request_id = "apply-no-proposal"
    analysis = _analyze(root)
    before_status = _git(root, "status", "--porcelain")

    with pytest.raises(AsgsError) as caught:
        _apply_call(
            root,
            catalog,
            workspace,
            request_id=request_id,
            proposal_digest="sha256:" + "1" * 64,
            expected_checkpoint=analysis.source_commit,
        )
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["reason"] == "proposal_not_found"
    _zero_writes(root, before_status)
