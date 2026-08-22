"""Worktree id resolution and catalog enrichment contracts (Plan C T2).

``project_entries`` turns enumerator probes into ``WorktreeEntry`` values:
an attached worktree keeps its catalog ``workspace_id`` (UUID text), an
unattached one gets the deterministic zero-write ``wt-<sha256[:16]>``
derived id, ``controlled`` is the working-tree ``.asgs.yaml`` existence,
and every failure (malformed manifest, failed probe, cross-drive relative
path) is isolated into the entry instead of failing the list.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from asgs.errors import AsgsError, ErrorCode
from asgs.worktree.enumeration import WorktreeEnumerator, WorktreeProbe
from asgs.worktree.resolver import WorktreeEntry, derive_worktree_id, project_entries, resolve_id
from asgs.workspaces import Workspace, WorkspaceCatalog

_DERIVED_ID = re.compile(r"wt-[0-9a-f]{16}")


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


def _init_repo(root: Path) -> None:
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "tests@example.invalid")
    _git(root, "config", "user.name", "ASGS tests")
    (root / "tracked.txt").write_text("content\n", encoding="utf-8", newline="")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "fixture commit")


def _write_manifest(root: Path, *, project_id: UUID | None = None) -> UUID:
    identifier = project_id if project_id is not None else uuid4()
    (root / ".asgs.yaml").write_text(
        f"""schema: asgs-project/v1
project_id: {identifier}
project_name: Fixture Project
state_root: .agent-state
engine_version: 0.1.0
registry_revision: 1
""",
        encoding="utf-8",
    )
    return identifier


def _init_project_repo(root: Path) -> UUID:
    """Init a repo whose manifest is committed (so linked worktrees see it)."""
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "tests@example.invalid")
    _git(root, "config", "user.name", "ASGS tests")
    identifier = _write_manifest(root)
    (root / "tracked.txt").write_text("content\n", encoding="utf-8", newline="")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "fixture commit")
    return identifier


def _add_worktree(root: Path, path: Path, *arguments: str) -> None:
    _git(root, "worktree", "add", "-q", *arguments, str(path))


def _entry_for(entries: tuple[WorktreeEntry, ...], path: Path) -> WorktreeEntry:
    resolved = path.resolve()
    for entry in entries:
        if entry.probe.path == resolved:
            return entry
    raise AssertionError(f"no entry for {resolved}: {entries}")


def test_attached_worktree_uses_catalog_uuid(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    project_id = _init_project_repo(root)
    linked = tmp_path / "linked"
    _add_worktree(root, linked, "-b", "feature/one")

    catalog = WorkspaceCatalog(tmp_path / "catalog" / "workspaces.yaml")
    attached = catalog.attach(root)
    probes = WorktreeEnumerator().enumerate(root)
    entries = project_entries(
        probes,
        {workspace.root.resolve(): workspace for workspace in catalog.list_all()},
        main_root=root,
    )

    main = _entry_for(entries, root)
    branch = _entry_for(entries, linked)
    assert main.id == str(attached.workspace_id)
    assert main.catalog is not None
    assert main.catalog.project_id == project_id
    assert main.catalog.project_name == "Fixture Project"
    assert main.controlled is True
    assert main.manifest_summary is not None
    assert main.manifest_summary.project_id == project_id
    assert main.manifest_summary.project_name == "Fixture Project"
    assert main.manifest_summary.state_root == ".agent-state"
    assert main.manifest_summary.engine_version == "0.1.0"
    assert main.error is None
    assert branch.id == derive_worktree_id(linked)
    assert branch.catalog is None


def test_unattached_worktree_derived_id_is_deterministic(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_repo(root)
    linked = tmp_path / "linked"
    _add_worktree(root, linked, "-b", "feature/one")

    entries = project_entries(WorktreeEnumerator().enumerate(root), {}, main_root=root)
    again = project_entries(WorktreeEnumerator().enumerate(root), {}, main_root=root)

    branch = _entry_for(entries, linked)
    branch_again = _entry_for(again, linked)
    expected = "wt-" + hashlib.sha256(str(linked.resolve()).encode("utf-8")).hexdigest()[:16]
    assert branch.id == expected
    assert _DERIVED_ID.fullmatch(branch.id) is not None
    assert branch.catalog is None
    assert branch_again.id == branch.id  # same path, same id, across enumerations


def test_stale_catalog_entry_never_matches(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_repo(root)
    linked = tmp_path / "linked"
    _add_worktree(root, linked, "-b", "feature/one")
    ghost_root = tmp_path / "ghost"
    ghost = Workspace(
        project_id=uuid4(),
        workspace_id=uuid4(),
        project_name="Ghost Project",
        branch="main",
        root=ghost_root,
    )

    entries = project_entries(
        WorktreeEnumerator().enumerate(root),
        {ghost.root.resolve(): ghost},
        main_root=root,
    )

    assert len(entries) == 2
    assert ghost.workspace_id not in [entry.id for entry in entries]
    for entry in entries:
        assert entry.catalog is None
        assert entry.error is None


def test_controlled_flag_from_manifest_existence(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_repo(root)
    linked = tmp_path / "linked"
    _add_worktree(root, linked, "-b", "feature/one")
    controlled_root = tmp_path / "controlled"
    _init_project_repo(controlled_root)

    entries = project_entries(WorktreeEnumerator().enumerate(root), {}, main_root=root)
    controlled_entries = project_entries(
        WorktreeEnumerator().enumerate(controlled_root), {}, main_root=controlled_root
    )

    for entry in entries:
        assert entry.controlled is False
        assert entry.manifest_summary is None
    for entry in controlled_entries:
        assert entry.controlled is True
        assert entry.manifest_summary is not None


def test_malformed_manifest_stays_controlled_with_error(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_repo(root)
    (root / ".asgs.yaml").write_text("garbage: [unbalanced\n", encoding="utf-8")

    entry = project_entries(WorktreeEnumerator().enumerate(root), {}, main_root=root)[0]

    assert entry.controlled is True  # the manifest file exists: never downgraded
    assert entry.manifest_summary is None
    assert entry.error == "manifest_unreadable"
    assert entry.id == derive_worktree_id(root)
    assert entry.catalog is None


def test_relative_path_uses_main_root_and_cross_drive_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    _init_repo(root)
    linked = tmp_path / "linked"
    _add_worktree(root, linked, "-b", "feature/one")
    probes = WorktreeEnumerator().enumerate(root)

    entries = project_entries(probes, {}, main_root=root)
    assert _entry_for(entries, root).path_rel == "."
    assert _entry_for(entries, linked).path_rel == os.path.relpath(linked, root)

    def _cross_drive_value_error(_path: object, _start: object) -> str:
        raise ValueError("path is on mount 'D:', start on mount 'C:'")

    monkeypatch.setattr(os.path, "relpath", _cross_drive_value_error)
    entries = project_entries(probes, {}, main_root=root)
    assert _entry_for(entries, linked).path_rel is None
    assert _entry_for(entries, linked).path_abs == str(linked.resolve())


def test_failed_probe_becomes_error_entry(tmp_path: Path) -> None:
    probe = WorktreeProbe(error="block does not start with a worktree path line")

    entries = project_entries((probe,), {}, main_root=tmp_path)

    assert len(entries) == 1
    assert entries[0].id is None
    assert entries[0].path_abs == ""
    assert entries[0].path_rel is None
    assert entries[0].catalog is None
    assert entries[0].controlled is False
    assert entries[0].manifest_summary is None
    assert entries[0].error == probe.error


def test_resolve_id_prefers_explicit_then_bound_then_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_project_repo(root)
    linked = tmp_path / "linked"
    _add_worktree(root, linked, "-b", "feature/one")
    catalog = WorkspaceCatalog(tmp_path / "catalog" / "workspaces.yaml")
    catalog.attach(root)
    entries = project_entries(
        WorktreeEnumerator().enumerate(root),
        {workspace.root.resolve(): workspace for workspace in catalog.list_all()},
        main_root=root,
    )
    main_entry = _entry_for(entries, root)
    linked_entry = _entry_for(entries, linked)

    assert resolve_id(linked_entry.id, entries, bound_id=main_entry.id) is linked_entry
    assert resolve_id(main_entry.id, entries, bound_id=linked_entry.id) is main_entry
    assert resolve_id(None, entries, bound_id=main_entry.id) is main_entry

    with pytest.raises(AsgsError) as captured:
        resolve_id("wt-0000000000000000", entries, bound_id=None)
    assert captured.value.code == ErrorCode.WORKTREE_NOT_FOUND
    assert captured.value.details == {"worktree_id": "wt-0000000000000000"}

    with pytest.raises(AsgsError) as captured:
        resolve_id(None, entries, bound_id=None)
    assert captured.value.code == ErrorCode.WORKTREE_NOT_FOUND
    assert captured.value.details == {"worktree_id": None}


# --- branch_mode: read from the worktree-local runtime manifest (write-addressing T2) ---


def test_branch_mode_read_from_workspace_runtime_yaml(tmp_path: Path) -> None:
    """An uncontrolled worktree reads the canonical ``.asgs/runtime.yaml``."""
    root = tmp_path / "repo"
    _init_repo(root)
    runtime_dir = root / ".asgs"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    (runtime_dir / "runtime.yaml").write_text(
        "runtime_schema: asgs-runtime/v2\nbranch_mode: plan\n", encoding="utf-8"
    )

    entry = project_entries(WorktreeEnumerator().enumerate(root), {}, main_root=root)[0]

    assert entry.branch_mode == "plan"
    assert entry.error is None


def test_branch_mode_reads_manifest_state_root(tmp_path: Path) -> None:
    """A controlled worktree reads ``{state_root}/runtime.yaml`` (here the
    manifest's ``.agent-state``)."""
    root = tmp_path / "repo"
    _init_project_repo(root)
    runtime_dir = root / ".agent-state"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    (runtime_dir / "runtime.yaml").write_text(
        "runtime_schema: asgs-runtime/v2\nbranch_mode: plan\n", encoding="utf-8"
    )

    entry = project_entries(WorktreeEnumerator().enumerate(root), {}, main_root=root)[0]

    assert entry.controlled is True
    assert entry.branch_mode == "plan"
    assert entry.error is None


def test_branch_mode_falls_back_to_legacy_root_runtime_yaml(tmp_path: Path) -> None:
    """A worktree created before the relocation keeps its root ``.runtime.yaml``
    readable through the transition period (dual-read, layout PRD §8.3)."""
    root = tmp_path / "repo"
    _init_repo(root)
    (root / ".runtime.yaml").write_text(
        "runtime_schema: asgs-runtime/v1\nbranch_mode: execute\n", encoding="utf-8"
    )

    entry = project_entries(WorktreeEnumerator().enumerate(root), {}, main_root=root)[0]

    assert entry.branch_mode == "execute"
    assert entry.error is None


def test_branch_mode_defaults_none_when_runtime_yaml_missing(tmp_path: Path) -> None:
    """No runtime policy declared: ``branch_mode`` is None and nothing is
    flagged — the fail-closed default is the write filter's job, not the
    enumerator's."""
    root = tmp_path / "repo"
    _init_repo(root)

    entry = project_entries(WorktreeEnumerator().enumerate(root), {}, main_root=root)[0]

    assert entry.branch_mode is None
    assert entry.error is None


def test_malformed_runtime_yaml_sets_runtime_unreadable_and_keeps_manifest_summary(
    tmp_path: Path,
) -> None:
    """A broken runtime manifest does not break the governance-domain
    attribution: the manifest stays valid, ``manifest_summary`` survives, and
    the isolated per-entry error is ``runtime_unreadable``."""
    root = tmp_path / "repo"
    project_id = _init_project_repo(root)
    runtime_dir = root / ".agent-state"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    (runtime_dir / "runtime.yaml").write_text("runtime_schema: [unbalanced\n", encoding="utf-8")

    entry = project_entries(WorktreeEnumerator().enumerate(root), {}, main_root=root)[0]

    assert entry.controlled is True
    assert entry.manifest_summary is not None
    assert entry.manifest_summary.project_id == project_id  # manifest stays valid
    assert entry.branch_mode is None
    assert entry.error == "runtime_unreadable"


def test_branch_mode_is_independent_of_controlled(tmp_path: Path) -> None:
    """``branch_mode`` comes from the worktree-local runtime manifest, not
    from the committed manifest: an uncontrolled worktree can still
    declare a runtime policy (revision 10 — controlled is information only)."""
    root = tmp_path / "repo"
    _init_repo(root)
    linked = tmp_path / "linked"
    _add_worktree(root, linked, "-b", "feature/one")
    runtime_dir = linked / ".asgs"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    (runtime_dir / "runtime.yaml").write_text(
        "runtime_schema: asgs-runtime/v2\nbranch_mode: execute\n", encoding="utf-8"
    )

    entries = project_entries(WorktreeEnumerator().enumerate(root), {}, main_root=root)
    branch = _entry_for(entries, linked)

    assert branch.controlled is False  # no manifest in the linked worktree
    assert branch.branch_mode == "execute"  # runtime policy read regardless


def test_failed_probe_branch_mode_stays_none(tmp_path: Path) -> None:
    probe = WorktreeProbe(error="block does not start with a worktree path line")

    entries = project_entries((probe,), {}, main_root=tmp_path)

    assert entries[0].branch_mode is None
