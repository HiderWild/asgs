"""git snapshot probes (Task 1 of the TestFixer full-loop plan).

``git_probe`` is the read-only git observation layer underneath
``test_fix_analyze``: index entries and digests, worktree fingerprints,
tree-path normalization, unique case matching, staged/worktree rename
detection, bounded history archaeology, history scope (shallow / sparse /
submodules / LFS / remotes) and exact-blob history membership.  Every probe
runs subprocess git against fixture repositories; the probes never write a
byte (the read-only test at the bottom proves it).
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from asgs.errors import AsgsError, ErrorCode
from asgs.execution import git_probe
from asgs.project import ProjectContext, ProjectManifest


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


def _context(root: Path) -> ProjectContext:
    manifest = ProjectManifest(
        schema="asgs-project/v1",
        project_id=uuid4(),
        project_name="git-probe-test-project",
        state_root=".agent-state",
        engine_version="1.0.0",
        registry_revision=1,
    )
    return ProjectContext(
        root=root,
        state_root=root / ".agent-state",
        manifest_path=root / ".asgs.yaml",
        manifest=manifest,
    )


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    _git(root, "init")
    _git(root, "config", "user.email", "tests@example.invalid")
    _git(root, "config", "user.name", "ASGS tests")
    return root


def _commit(root: Path, message: str = "fixture") -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)


def _index_case_variant(root: Path, rel: str, content: str = "x\n") -> None:
    """Index a second path that differs from ``rel`` only in case.

    NTFS cannot hold ``Tests/`` and ``tests/`` side by side, so the extra
    entry is written straight into the index via ``update-index --cacheinfo``
    (the same state a POSIX checkout would produce; the probes only read).
    """
    _write(root, rel, content)
    digest = _git(root, "hash-object", "--", rel).strip()
    _git(root, "update-index", "--add", "--cacheinfo", f"100644,{digest},{rel}")


def test_normalize_to_tree_finds_canonical_forms(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _commit(root)
    context = _context(root)
    assert git_probe.normalize_to_tree(context, r"tests\unit\a.py") == "tests/unit/a.py"
    assert git_probe.normalize_to_tree(context, "./tests/unit/a.py") == "tests/unit/a.py"
    assert git_probe.normalize_to_tree(context, "tests/unit/not_there.py") is None


def test_case_unique_match_returns_unique_variant(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, "Tests/unit/x.py", "def test_x():\n    pass\n")
    _commit(root)
    context = _context(root)
    assert git_probe.case_unique_match(context, "tests/unit/x.py") == ("Tests/unit/x.py",)
    assert git_probe.case_unique_match(context, "TESTS/UNIT/X.PY") == ("Tests/unit/x.py",)


def test_case_unique_match_dual_variant_is_ambiguous(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, "tests/unit/x.py", "def test_x():\n    pass\n")
    _git(root, "add", "-A")
    _index_case_variant(root, "Tests/unit/x.py")
    context = _context(root)
    assert git_probe.case_unique_match(context, "TESTS/unit/x.py") == (
        "Tests/unit/x.py",
        "tests/unit/x.py",
    )


def test_case_unique_match_no_index_match_is_empty(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, "tests/unit/x.py", "def test_x():\n    pass\n")
    _commit(root)
    context = _context(root)
    assert git_probe.case_unique_match(context, "tests/unit/nope.py") == ()


def test_index_digest_is_deterministic_and_changes_on_add(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _commit(root)
    context = _context(root)
    first = git_probe.index_digest(context)
    assert git_probe.index_digest(context) == first
    _write(root, "tests/unit/b.py", "def test_b():\n    pass\n")
    _git(root, "add", "-A")
    assert git_probe.index_digest(context) != first


def test_worktree_fingerprint_is_stable_when_clean(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _commit(root)
    context = _context(root)
    first = git_probe.worktree_fingerprint(context)
    assert git_probe.worktree_fingerprint(context) == first
    assert _git(root, "status", "--porcelain") == ""


def test_worktree_fingerprint_changes_on_untracked_and_edited(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _commit(root)
    context = _context(root)
    baseline = git_probe.worktree_fingerprint(context)
    _write(root, "scratch.txt", "untracked\n")
    assert git_probe.worktree_fingerprint(context) != baseline
    (root / "scratch.txt").unlink()
    _write(root, "tests/unit/a.py", "def test_a():\n    return 1\n")
    assert git_probe.worktree_fingerprint(context) != baseline


def test_staged_rename_hits_git_mv(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _commit(root)
    _git(root, "mv", "tests/unit/a.py", "tests/unit/b.py")
    assert git_probe.staged_rename(_context(root), "tests/unit/a.py") == ("tests/unit/b.py",)


def test_staged_rename_hits_worktree_move_without_add(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _commit(root)
    (root / "tests/unit/a.py").rename(root / "tests/unit/b.py")
    assert git_probe.staged_rename(_context(root), "tests/unit/a.py") == ("tests/unit/b.py",)


def test_staged_rename_ignores_unrelated_and_missing(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _write(root, "tests/unit/z.py", "def test_z():\n    pass\n")
    _commit(root)
    _git(root, "mv", "tests/unit/z.py", "tests/unit/y.py")
    context = _context(root)
    assert git_probe.staged_rename(context, "tests/unit/a.py") == ()
    assert git_probe.staged_rename(context, "tests/unit/nope.py") == ()


def test_history_archaeology_reports_deletion(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, "tests/unit/f.py", "def test_f():\n    pass\n")
    _commit(root, "add f")
    (root / "tests/unit/f.py").unlink()
    _commit(root, "delete f")
    deletion = _git(root, "rev-parse", "HEAD").strip()
    finding = git_probe.history_archaeology(_context(root), "tests/unit/f.py")
    assert finding.found is True
    assert finding.deleted_at == deletion
    assert finding.renamed_to == ()
    assert finding.old_paths == ()
    assert finding.bounded is False


def test_history_archaeology_reports_rename_targets(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, "tests/unit/f.py", "def test_f():\n    pass\n")
    _commit(root, "add f")
    _git(root, "mv", "tests/unit/f.py", "tests/unit/g.py")
    _commit(root, "rename f to g")
    context = _context(root)
    stale = git_probe.history_archaeology(context, "tests/unit/f.py")
    assert stale.found is True
    assert stale.renamed_to == ("tests/unit/g.py",)
    assert stale.deleted_at is None
    assert stale.old_paths == ()
    current = git_probe.history_archaeology(context, "tests/unit/g.py")
    assert current.old_paths == ("tests/unit/f.py",)
    assert current.renamed_to == ()
    assert current.deleted_at is None


def test_history_archaeology_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_probe, "_HISTORY_LIMIT", 2)
    root = _project(tmp_path)
    _write(root, "tests/unit/f.py", "def test_f():\n    pass\n")
    _commit(root, "c1")
    _write(root, "tests/unit/f.py", "def test_f():\n    return 1\n")
    _commit(root, "c2")
    _write(root, "tests/unit/f.py", "def test_f():\n    return 2\n")
    _commit(root, "c3")
    finding = git_probe.history_archaeology(_context(root), "tests/unit/f.py")
    assert finding.bounded is True
    assert finding.found is True


def test_history_scope_normal_repo_is_all_false(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _commit(root)
    scope = git_probe.history_scope(_context(root))
    assert scope.shallow is False
    assert scope.sparse is False
    assert scope.submodules_uninitialized is False
    assert scope.lfs_objects_missing is False
    assert scope.remote_refs_present is False


def test_history_scope_shallow_repo(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _commit(root)
    clone = tmp_path / "shallow"
    clone.mkdir()
    _git(clone, "init")
    _git(clone, "remote", "add", "origin", str(root))
    _git(clone, "fetch", "--depth", "1", "origin")
    scope = git_probe.history_scope(_context(clone))
    assert scope.shallow is True
    assert scope.remote_refs_present is True


def test_history_scope_sparse_checkout(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _commit(root)
    sparse_file = root / ".git" / "info" / "sparse-checkout"
    sparse_file.parent.mkdir(parents=True, exist_ok=True)
    sparse_file.write_text("/*\n!/tests/\n", encoding="utf-8")
    _git(root, "config", "core.sparseCheckout", "true")
    scope = git_probe.history_scope(_context(root))
    assert scope.sparse is True


def test_history_scope_uninitialized_submodule(tmp_path: Path) -> None:
    subrepo = tmp_path / "subrepo"
    subrepo.mkdir()
    _git(subrepo, "init")
    _git(subrepo, "config", "user.email", "tests@example.invalid")
    _git(subrepo, "config", "user.name", "ASGS tests")
    _write(subrepo, "s.txt", "sub\n")
    _commit(subrepo, "sub content")
    root = _project(tmp_path)
    _git(root, "-c", "protocol.file.allow=always", "submodule", "add", "-q", "../subrepo", "sub")
    shutil.rmtree(root / "sub")
    scope = git_probe.history_scope(_context(root))
    assert scope.submodules_uninitialized is True


def test_history_scope_lfs_pointer_objects_missing(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, ".gitattributes", "*.bin filter=lfs\n")
    _write(root, "data.bin", "version https://git-lfs.github.com/spec/v1\noid sha256:abc\ndef\n")
    _commit(root)
    scope = git_probe.history_scope(_context(root))
    assert scope.lfs_objects_missing is True


def test_blob_exists_in_history(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _commit(root, "add a")
    _write(root, "tests/unit/a.py", "def test_a():\n    return 2\n")
    _commit(root, "modify a")
    context = _context(root)
    original = _git(root, "rev-parse", "HEAD~1:tests/unit/a.py").strip()
    current = _git(root, "rev-parse", "HEAD:tests/unit/a.py").strip()
    assert git_probe.blob_exists_in_history(context, "tests/unit/a.py", original) is True
    assert git_probe.blob_exists_in_history(context, "tests/unit/a.py", current) is True
    _write(root, "other.txt", "unrelated\n")
    other = _git(root, "hash-object", "--", "other.txt").strip()
    assert git_probe.blob_exists_in_history(context, "tests/unit/a.py", other) is False


def test_probes_are_read_only(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _write(root, "tests/unit/a.py", "def test_a():\n    pass\n")
    _commit(root)
    _git(root, "mv", "tests/unit/a.py", "tests/unit/b.py")
    _commit(root, "rename a to b")
    assert _git(root, "status", "--porcelain") == ""
    context = _context(root)
    git_probe.index_entries(context)
    git_probe.index_digest(context)
    git_probe.worktree_fingerprint(context)
    git_probe.normalize_to_tree(context, "tests/unit/b.py")
    git_probe.case_unique_match(context, "TESTS/UNIT/B.PY")
    git_probe.staged_rename(context, "tests/unit/a.py")
    git_probe.history_archaeology(context, "tests/unit/a.py")
    git_probe.history_scope(context)
    git_probe.blob_exists_in_history(
        context,
        "tests/unit/a.py",
        _git(root, "rev-parse", "HEAD:tests/unit/b.py").strip(),
    )
    assert _git(root, "status", "--porcelain") == ""
    assert _git(root, "ls-files", "--others", "--exclude-standard") == ""


def test_probe_failure_is_loud_on_non_repo(tmp_path: Path) -> None:
    root = tmp_path / "not-a-repo"
    root.mkdir()
    with pytest.raises(AsgsError) as captured:
        git_probe.index_digest(_context(root))
    assert captured.value.code == ErrorCode.INVALID_REPO_PATH
    assert "operation" in captured.value.details
