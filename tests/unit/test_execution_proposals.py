"""Proposal records (Task 3 of the TestFixer full-loop plan).

``proposals`` persists an analysis result as one ``asgs-test-fix-proposal/v1``
document under ``{state_root}/local/test_fix/proposals/`` — the Git-ignored
local area, never the core Registry or the evidence chain.  The document
binds the eight ``test_fix_apply`` bound values plus ``binding_revision``,
the classification, the modifications, and the step findings, and is
protected by ``proposal_digest`` (semantic hash of the document excluding
its own digest field).  Recording is idempotent per proposal_id: identical
content is returned without a rewrite; different content for the same id is
a stable ``REQUEST_ID_REUSED`` error.  Writes are atomic (temp file plus
``os.replace``) so a failed write leaves no partial document.

The analysis objects here are local stubs mirroring the §4/§5 schema
contract: Task 3 runs in parallel with Task 2 (plan §9) and depends only on
that fixed contract, not on ``test_fixer.py``'s implementation.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.errors import ErrorCode
from asgs.execution import proposals
from asgs.local_store import CorruptLocalDataError
from asgs.transactions.hashing import semantic_hash

_PROPOSAL_SCHEMA = "asgs-test-fix-proposal/v1"
_SHA = "a" * 40


# -- analysis stubs (mirror the §4/§5 contract) ------------------------------


@dataclass(frozen=True)
class _StubModification:
    kind: str
    auto_applicable: bool
    binding_delta: Mapping[str, object]
    detail: str


@dataclass(frozen=True)
class _StubStepFinding:
    step: int
    kind: str
    modification: _StubModification | None
    detail: str


@dataclass(frozen=True)
class _StubHistoryScope:
    shallow: bool
    sparse: bool
    submodules_uninitialized: bool
    lfs_objects_missing: bool
    remote_refs_present: bool


@dataclass(frozen=True)
class _StubAnalysis:
    binding_id: str
    binding_revision: int
    resolved: bool
    classification: str | None
    modifications: tuple[_StubModification, ...]
    step_findings: tuple[_StubStepFinding, ...]
    source_commit: str
    index_tree_or_digest: str
    worktree_fingerprint: str
    catalog_adapter_id: str | None
    catalog_adapter_version: str | None
    catalog_digest: str
    history_scope: _StubHistoryScope


def _stub_analysis(**overrides: object) -> _StubAnalysis:
    """A full fixable analysis (mechanical path_normalize hit)."""
    analysis = _StubAnalysis(
        binding_id="binding.unit.test",
        binding_revision=3,
        resolved=False,
        classification=None,
        modifications=(
            _StubModification(
                kind="path_normalize",
                auto_applicable=True,
                binding_delta={"paths": ["tests/unit/a.py"]},
                detail="tree form exists as tests/unit/a.py",
            ),
        ),
        step_findings=(
            _StubStepFinding(
                step=1,
                kind="mechanical",
                modification=_StubModification(
                    kind="path_normalize",
                    auto_applicable=True,
                    binding_delta={"paths": ["tests/unit/a.py"]},
                    detail="tree form exists as tests/unit/a.py",
                ),
                detail=r"tests\unit\a.py normalizes to tests/unit/a.py",
            ),
            _StubStepFinding(step=2, kind="miss", modification=None, detail="no case variants"),
        ),
        source_commit=_SHA,
        index_tree_or_digest="sha256:" + "b" * 64,
        worktree_fingerprint="sha256:" + "c" * 64,
        catalog_adapter_id=None,
        catalog_adapter_version=None,
        catalog_digest="sha256:" + "d" * 64,
        history_scope=_StubHistoryScope(
            shallow=False,
            sparse=False,
            submodules_uninitialized=False,
            lfs_objects_missing=False,
            remote_refs_present=True,
        ),
    )
    if overrides:
        return replace(analysis, **overrides)
    return analysis


# -- fixtures ----------------------------------------------------------------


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


def _git_project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    _git(root, "init")
    _git(root, "config", "user.email", "tests@example.invalid")
    _git(root, "config", "user.name", "ASGS tests")
    return root


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _state_root(tmp_path: Path) -> Path:
    return tmp_path / ".agent-state"


# -- fixed schema document ---------------------------------------------------


def test_record_proposal_writes_fixed_schema_document(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    analysis = _stub_analysis()
    proposals.record_proposal(state_root, analysis, proposal_id="mcp-" + "1" * 64)
    target = proposals.proposal_path(state_root, "mcp-" + "1" * 64)
    assert target.is_file()
    assert target.relative_to(state_root).as_posix() == (
        "local/test_fix/proposals/mcp-" + "1" * 64 + ".yaml"
    )
    data = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert isinstance(data, Mapping)
    assert data["schema"] == _PROPOSAL_SCHEMA
    assert data["proposal_id"] == "mcp-" + "1" * 64
    assert data["binding_id"] == "binding.unit.test"
    assert data["binding_revision"] == 3
    assert data["classification"] is None
    assert data["resolved"] is False
    assert data["source_commit"] == _SHA
    assert data["index_tree_or_digest"] == "sha256:" + "b" * 64
    assert data["worktree_fingerprint"] == "sha256:" + "c" * 64
    assert data["catalog_adapter_id"] is None
    assert data["catalog_adapter_version"] is None
    assert data["catalog_digest"] == "sha256:" + "d" * 64
    scope = data["history_scope"]
    assert isinstance(scope, Mapping)
    assert scope["shallow"] is False
    assert scope["sparse"] is False
    assert scope["submodules_uninitialized"] is False
    assert scope["lfs_objects_missing"] is False
    assert scope["remote_refs_present"] is True
    modifications = data["modifications"]
    assert isinstance(modifications, list)
    assert len(modifications) == 1
    modification = modifications[0]
    assert isinstance(modification, Mapping)
    assert modification["kind"] == "path_normalize"
    assert modification["auto_applicable"] is True
    assert modification["binding_delta"] == {"paths": ["tests/unit/a.py"]}
    assert modification["detail"] == "tree form exists as tests/unit/a.py"
    findings = data["step_findings"]
    assert isinstance(findings, list)
    assert len(findings) == 2
    assert findings[0]["step"] == 1
    assert findings[0]["kind"] == "mechanical"
    assert findings[0]["modification"]["kind"] == "path_normalize"
    assert findings[0]["detail"] == r"tests\unit\a.py normalizes to tests/unit/a.py"
    assert findings[1]["step"] == 2
    assert findings[1]["kind"] == "miss"
    assert findings[1]["modification"] is None
    digest = data["proposal_digest"]
    assert isinstance(digest, str)
    assert digest == semantic_hash(
        {key: value for key, value in data.items() if key != "proposal_digest"}
    )


def test_record_proposal_round_trips_identical_document(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    proposal_id = "mcp-" + "2" * 64
    analysis = _stub_analysis()
    document = proposals.record_proposal(state_root, analysis, proposal_id=proposal_id)
    reread = proposals.read_proposal(state_root, proposal_id)
    assert reread.to_data() == document.to_data()
    assert reread.proposal_id == proposal_id
    assert reread.binding_id == analysis.binding_id
    assert reread.binding_revision == 3
    assert reread.resolved is False
    assert reread.classification is None
    assert reread.modifications[0].kind == "path_normalize"
    assert reread.modifications[0].auto_applicable is True
    assert reread.modifications[0].binding_delta == {"paths": ["tests/unit/a.py"]}
    assert reread.modifications[0].detail == "tree form exists as tests/unit/a.py"
    assert reread.step_findings[0].step == 1
    assert reread.step_findings[0].kind == "mechanical"
    assert reread.step_findings[1].modification is None
    assert reread.history_scope.remote_refs_present is True
    assert reread.source_commit == _SHA
    assert reread.index_tree_or_digest == "sha256:" + "b" * 64
    assert reread.worktree_fingerprint == "sha256:" + "c" * 64
    assert reread.catalog_adapter_id is None
    assert reread.catalog_adapter_version is None
    assert reread.catalog_digest == "sha256:" + "d" * 64
    assert reread.proposal_digest == document.proposal_digest


def test_binding_revision_is_carried_from_analysis(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    proposal_id = "mcp-" + "3" * 64
    analysis = _stub_analysis(binding_revision=7)
    document = proposals.record_proposal(state_root, analysis, proposal_id=proposal_id)
    assert document.binding_revision == 7
    reread = proposals.read_proposal(state_root, proposal_id)
    assert reread.binding_revision == 7


def test_proposal_digest_is_scoped_to_proposal_id(tmp_path: Path) -> None:
    """The digest binds the whole document, proposal_id included."""
    state_root = _state_root(tmp_path)
    analysis = _stub_analysis()
    first = proposals.record_proposal(state_root, analysis, proposal_id="mcp-" + "4" * 64)
    second = proposals.record_proposal(state_root, analysis, proposal_id="mcp-" + "5" * 64)
    assert second.proposal_digest != first.proposal_digest
    third = proposals.record_proposal(state_root, analysis, proposal_id="mcp-" + "4" * 64)
    assert third.proposal_digest == first.proposal_digest


def test_resolved_analysis_still_records_proposal(tmp_path: Path) -> None:
    """U6: a resolved analysis is a record too — idempotent replay depends on it."""
    state_root = _state_root(tmp_path)
    proposal_id = "mcp-" + "6" * 64
    analysis = _stub_analysis(resolved=True, modifications=(), step_findings=())
    document = proposals.record_proposal(state_root, analysis, proposal_id=proposal_id)
    assert document.resolved is True
    assert document.classification is None
    assert document.modifications == ()
    reread = proposals.read_proposal(state_root, proposal_id)
    assert reread.resolved is True
    assert reread.classification is None


# -- digest protection -------------------------------------------------------


def test_proposal_digest_is_semantic_hash_of_document(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    proposal_id = "mcp-" + "7" * 64
    document = proposals.record_proposal(state_root, _stub_analysis(), proposal_id=proposal_id)
    data = yaml.safe_load(
        proposals.proposal_path(state_root, proposal_id).read_text(encoding="utf-8")
    )
    assert isinstance(data, Mapping)
    recomputed = semantic_hash(
        {key: value for key, value in data.items() if key != "proposal_digest"}
    )
    assert document.proposal_digest == recomputed


def test_read_proposal_rejects_tampered_classification(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    proposal_id = "mcp-" + "8" * 64
    proposals.record_proposal(state_root, _stub_analysis(), proposal_id=proposal_id)
    target = proposals.proposal_path(state_root, proposal_id)
    tampered = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert isinstance(tampered, Mapping)
    tampered["classification"] = "ambiguous"
    target.write_text(
        yaml.safe_dump(tampered, allow_unicode=True, sort_keys=True), encoding="utf-8"
    )
    with pytest.raises(CorruptLocalDataError) as captured:
        proposals.read_proposal(state_root, proposal_id)
    assert captured.value.code == ErrorCode.INVALID_RECORD
    assert "rel" in captured.value.details


def test_read_proposal_rejects_malformed_yaml(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    proposal_id = "mcp-" + "9" * 64
    proposals.record_proposal(state_root, _stub_analysis(), proposal_id=proposal_id)
    target = proposals.proposal_path(state_root, proposal_id)
    target.write_bytes(b"{not: [valid yaml")
    with pytest.raises(CorruptLocalDataError):
        proposals.read_proposal(state_root, proposal_id)


def test_read_proposal_rejects_duplicate_yaml_keys(tmp_path: Path) -> None:
    """A proposal with a repeated key is corrupt, never silent last-wins."""
    state_root = _state_root(tmp_path)
    proposal_id = "mcp-" + "9" * 64
    target = proposals.proposal_path(state_root, proposal_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "schema: asgs-test-fix-proposal/v1\n"
        "schema: asgs-test-fix-proposal/v1\n"
        f"proposal_id: {proposal_id}\n",
        encoding="utf-8",
    )

    with pytest.raises(CorruptLocalDataError) as caught:
        proposals.read_proposal(state_root, proposal_id)

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details["rel"] == target.as_posix()


def test_read_proposal_rejects_wrong_schema(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    proposal_id = "mcp-" + "a" * 64
    proposals.record_proposal(state_root, _stub_analysis(), proposal_id=proposal_id)
    target = proposals.proposal_path(state_root, proposal_id)
    data = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert isinstance(data, Mapping)
    data["schema"] = "asgs-test-fix-proposal/v999"
    target.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=True), encoding="utf-8")
    with pytest.raises(CorruptLocalDataError):
        proposals.read_proposal(state_root, proposal_id)


def test_read_proposal_missing_is_stable_error(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    with pytest.raises(proposals.ProposalError) as captured:
        proposals.read_proposal(state_root, "mcp-" + "b" * 64)
    assert captured.value.code == ErrorCode.INVALID_RECORD
    assert captured.value.details["proposal_id"] == "mcp-" + "b" * 64


# -- idempotency -------------------------------------------------------------


def test_record_proposal_same_id_same_content_is_idempotent(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    proposal_id = "mcp-" + "c" * 64
    first = proposals.record_proposal(state_root, _stub_analysis(), proposal_id=proposal_id)
    target = proposals.proposal_path(state_root, proposal_id)
    original_mtime = target.stat().st_mtime_ns
    original_bytes = target.read_bytes()
    second = proposals.record_proposal(state_root, _stub_analysis(), proposal_id=proposal_id)
    assert second == first
    assert second.proposal_digest == first.proposal_digest
    assert target.stat().st_mtime_ns == original_mtime
    assert target.read_bytes() == original_bytes


def test_record_proposal_same_id_different_content_errors(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    proposal_id = "mcp-" + "d" * 64
    first = proposals.record_proposal(
        state_root,
        _stub_analysis(classification="ambiguous"),
        proposal_id=proposal_id,
    )
    with pytest.raises(proposals.ProposalError) as captured:
        proposals.record_proposal(
            state_root,
            _stub_analysis(classification="likely_unimplemented"),
            proposal_id=proposal_id,
        )
    assert captured.value.code == ErrorCode.REQUEST_ID_REUSED
    assert captured.value.details["proposal_id"] == proposal_id
    reread = proposals.read_proposal(state_root, proposal_id)
    assert reread.classification == "ambiguous"
    assert reread.proposal_digest == first.proposal_digest


# -- write failure and atomicity ---------------------------------------------


def test_write_failure_leaves_no_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = _state_root(tmp_path)
    proposal_id = "mcp-" + "e" * 64
    target = proposals.proposal_path(state_root, proposal_id)

    def _fail_replace(_source: object, _destination: object) -> None:
        raise OSError("simulated write failure")

    # The failure lands on the final ``os.replace``, after the temp file was
    # already written — the atomic-write cleanup must remove the temp and
    # leave no partial document behind.
    monkeypatch.setattr(os, "replace", _fail_replace)
    with pytest.raises(proposals.ProposalError) as captured:
        proposals.record_proposal(state_root, _stub_analysis(), proposal_id=proposal_id)
    assert captured.value.code == ErrorCode.INVALID_RECORD
    assert not target.exists()
    assert not any(target.parent.glob("*.tmp"))
    assert not any(target.parent.iterdir())


# -- git-ignored local area --------------------------------------------------


def test_proposal_is_git_ignored(tmp_path: Path) -> None:
    root = _git_project(tmp_path)
    _write(root, ".gitignore", ".agent-state/local/\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "fixture")
    state_root = root / ".agent-state"
    proposals.record_proposal(state_root, _stub_analysis(), proposal_id="mcp-" + "f" * 64)
    target = proposals.proposal_path(state_root, "mcp-" + "f" * 64)
    assert target.is_file()
    assert _git(root, "status", "--porcelain") == ""
    checked = subprocess.run(
        ["git", "check-ignore", target.relative_to(root).as_posix()],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert checked.returncode == 0


# -- validation --------------------------------------------------------------


@pytest.mark.parametrize("proposal_id", ["../escape", "a/b", "a\\b", "", "..", ".hidden"])
def test_proposal_path_rejects_path_escape(tmp_path: Path, proposal_id: str) -> None:
    state_root = _state_root(tmp_path)
    with pytest.raises(ValueError):
        proposals.proposal_path(state_root, proposal_id)
    with pytest.raises(ValueError):
        proposals.record_proposal(state_root, _stub_analysis(), proposal_id=proposal_id)


def test_record_proposal_rejects_malformed_analysis(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)

    class _MissingField:
        pass

    with pytest.raises(proposals.ProposalError) as captured:
        proposals.record_proposal(state_root, _MissingField(), proposal_id="mcp-" + "1" * 64)
    assert captured.value.code == ErrorCode.INVALID_RECORD
    assert captured.value.details["field"] == "binding_id"
    assert not proposals.proposal_path(state_root, "mcp-" + "1" * 64).exists()


def test_record_proposal_rejects_unknown_modification_kind(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    analysis = _stub_analysis(
        modifications=(
            _StubModification(
                kind="not_a_kind",
                auto_applicable=True,
                binding_delta={"paths": ["x.py"]},
                detail="x",
            ),
        )
    )
    with pytest.raises(proposals.ProposalError) as captured:
        proposals.record_proposal(state_root, analysis, proposal_id="mcp-" + "2" * 64)
    assert captured.value.code == ErrorCode.INVALID_RECORD
    assert captured.value.details["kind"] == "not_a_kind"
    assert not proposals.proposal_path(state_root, "mcp-" + "2" * 64).exists()
