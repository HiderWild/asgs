"""Write-target addressing resolution (plan T1 mechanism layer).

``open_write_context`` resolves the target worktree for a ``write_context``
operation with explicit id > bound id > fixed-root fallback.  The explicit-id
override is a mechanism-layer capability only this round: no MCP tool passes a
``worktree_id`` yet (L2b wires the first tool consumer).  Resolution reuses the
enumerator and ``resolve_id`` (unknown ids fail closed with
``worktree_not_found``), requires the target to be an ASGS project
(``project_not_found``), and double-checks that the target belongs to the same
repository as the fixed root (``invalid_workspace``).
"""

from __future__ import annotations

from pathlib import Path
import subprocess
from uuid import UUID

import pytest

from asgs.errors import AsgsError, ErrorCode
from asgs.mcp.config import ExactRoot
from asgs.mcp.tools import ToolDependencies
from asgs.worktree.resolver import derive_worktree_id
from asgs.worktree.write_target import open_write_context

ACTOR = "agent:write-target-unit"

_FIXED_PROJECT_ID = UUID("7a1f99a2-0f3b-4c6e-9d5a-2f8b3c1e4a05")
_OTHER_PROJECT_ID = UUID("c4d6e8f0-1a2b-3c4d-5e6f-7a8b9c0d1e2f")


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


def _committed_project_repo(tmp_path: Path, name: str, project_id: UUID) -> Path:
    """A committed ASGS project whose manifest a linked worktree will share."""
    from tests.conftest import create_git_project

    return create_git_project(tmp_path, name, project_id=project_id, project_name=name)


def _dependencies(
    root: Path,
    tmp_path: Path,
    *,
    bound_worktree_id: str | None = None,
) -> ToolDependencies:
    return ToolDependencies(
        exact_root=ExactRoot(root),
        catalog_path=tmp_path / "catalog" / "workspaces.yaml",
        actor=ACTOR,
        bound_worktree_id=bound_worktree_id,
    )


def _dual_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """Main worktree plus a detached linked worktree of one committed project."""
    main = _committed_project_repo(tmp_path, "wa-unit-main", _FIXED_PROJECT_ID)
    linked = tmp_path / "wa-unit-linked"
    _git(main, "worktree", "add", "--detach", str(linked))
    return main, linked


def test_no_binding_falls_back_to_fixed_root(tmp_path: Path) -> None:
    main, _linked = _dual_worktree(tmp_path)
    dependencies = _dependencies(main, tmp_path)

    context = open_write_context(dependencies)

    assert context.root.resolve() == main.resolve()
    assert context.manifest.project_id == _FIXED_PROJECT_ID


def test_bound_id_resolves_to_bound_worktree(tmp_path: Path) -> None:
    main, linked = _dual_worktree(tmp_path)
    linked_id = derive_worktree_id(linked)
    dependencies = _dependencies(main, tmp_path, bound_worktree_id=linked_id)

    context = open_write_context(dependencies)

    assert context.root.resolve() == linked.resolve()
    assert context.manifest.project_id == _FIXED_PROJECT_ID


def test_explicit_id_overrides_bound_id(tmp_path: Path) -> None:
    main, linked = _dual_worktree(tmp_path)
    main_id = derive_worktree_id(main)
    linked_id = derive_worktree_id(linked)
    dependencies = _dependencies(main, tmp_path, bound_worktree_id=linked_id)

    context = open_write_context(dependencies, worktree_id=main_id)

    assert context.root.resolve() == main.resolve()


def test_unknown_explicit_id_fails_closed(tmp_path: Path) -> None:
    main, _linked = _dual_worktree(tmp_path)
    dependencies = _dependencies(main, tmp_path)
    unknown_id = "wt-" + "e" * 16

    with pytest.raises(AsgsError) as caught:
        open_write_context(dependencies, worktree_id=unknown_id)

    assert caught.value.code is ErrorCode.WORKTREE_NOT_FOUND
    assert caught.value.details == {"worktree_id": unknown_id}


def test_unknown_bound_id_fails_closed(tmp_path: Path) -> None:
    main, _linked = _dual_worktree(tmp_path)
    missing_id = "wt-" + "d" * 16
    dependencies = _dependencies(main, tmp_path, bound_worktree_id=missing_id)

    with pytest.raises(AsgsError) as caught:
        open_write_context(dependencies)

    assert caught.value.code is ErrorCode.WORKTREE_NOT_FOUND
    assert caught.value.details == {"worktree_id": missing_id}


def test_non_project_target_fails_closed(tmp_path: Path) -> None:
    main, linked = _dual_worktree(tmp_path)
    linked_id = derive_worktree_id(linked)
    (linked / ".asgs.yaml").unlink()
    dependencies = _dependencies(main, tmp_path, bound_worktree_id=linked_id)

    with pytest.raises(AsgsError) as caught:
        open_write_context(dependencies)

    assert caught.value.code is ErrorCode.PROJECT_NOT_FOUND


def test_cross_repository_project_id_rejected(tmp_path: Path) -> None:
    main, linked = _dual_worktree(tmp_path)
    linked_id = derive_worktree_id(linked)
    # Working-tree manifest of the linked worktree names a different project.
    manifest_path = linked / ".asgs.yaml"
    manifest_path.write_text(
        manifest_path.read_text(encoding="utf-8").replace(
            str(_FIXED_PROJECT_ID), str(_OTHER_PROJECT_ID)
        ),
        encoding="utf-8",
        newline="",
    )
    dependencies = _dependencies(main, tmp_path, bound_worktree_id=linked_id)

    with pytest.raises(AsgsError) as caught:
        open_write_context(dependencies)

    assert caught.value.code is ErrorCode.INVALID_WORKSPACE
