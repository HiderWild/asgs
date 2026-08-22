"""pwd binding contracts: ASGS_PWD / --pwd declare one working directory (Plan C T3).

A declared working directory is bound at startup only when it is a working
directory of the configured repository: the absolute ``--git-common-dir``
probes of the declared path and the configured project root must agree
(membership), and the declared path's ``--show-toplevel`` must map to one
enumerated worktree whose id becomes the process-level binding.  Everything
else fails fast with ``StartupConfigError``; an absent declaration leaves
the binding empty (existing behavior, zero change).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from asgs.mcp.config import StartupConfigError, parse_config
from asgs.mcp.tools import ToolDependencies
from asgs.worktree.resolver import derive_worktree_id
from asgs.workspaces import WorkspaceCatalog

_BINDING_REJECTED = "ASGS_PWD must be a working directory of the configured repository"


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


def _init_project_repo(root: Path) -> None:
    """Init a repo whose manifest is committed (so linked worktrees see it)."""
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "tests@example.invalid")
    _git(root, "config", "user.name", "ASGS tests")
    (root / ".asgs.yaml").write_text(
        f"""schema: asgs-project/v1
project_id: {uuid4()}
project_name: Fixture Project
state_root: .agent-state
engine_version: 0.1.0
registry_revision: 1
""",
        encoding="utf-8",
    )
    (root / "tracked.txt").write_text("content\n", encoding="utf-8", newline="")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "fixture commit")


def _init_repo(root: Path) -> None:
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "tests@example.invalid")
    _git(root, "config", "user.name", "ASGS tests")
    (root / "tracked.txt").write_text("content\n", encoding="utf-8", newline="")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "fixture commit")


def _add_worktree(root: Path, path: Path, *arguments: str) -> None:
    _git(root, "worktree", "add", "-q", *arguments, str(path))


def test_cli_pwd_binds_linked_worktree_subdirectory(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_project_repo(root)
    linked = tmp_path / "linked"
    _add_worktree(root, linked, "-b", "feature/one")
    subdir = linked / "sub"
    subdir.mkdir()

    config = parse_config(
        [
            "--project-root",
            str(root),
            "--workspace-catalog",
            str(tmp_path / "catalog" / "workspaces.yaml"),
            "--pwd",
            str(subdir),
        ],
        {},
    )

    assert config.bound_workdir == subdir.resolve()
    assert config.bound_worktree_id == derive_worktree_id(linked)
    assert ToolDependencies.from_config(config).bound_worktree_id == derive_worktree_id(linked)


def test_env_pwd_binds_attached_main_worktree_to_catalog_uuid(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_project_repo(root)
    catalog_path = tmp_path / "catalog" / "workspaces.yaml"
    catalog = WorkspaceCatalog(catalog_path)
    attached = catalog.attach(root)

    config = parse_config(
        ["--project-root", str(root), "--workspace-catalog", str(catalog_path)],
        {"ASGS_PWD": str(root)},
    )

    assert config.bound_workdir == root.resolve()
    assert config.bound_worktree_id == str(attached.workspace_id)
    assert ToolDependencies.from_config(config).bound_worktree_id == str(attached.workspace_id)


def test_pwd_binding_rejects_a_different_repository(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_project_repo(root)
    other = tmp_path / "other"
    _init_repo(other)

    with pytest.raises(StartupConfigError, match=_BINDING_REJECTED):
        parse_config(
            [
                "--project-root",
                str(root),
                "--workspace-catalog",
                str(tmp_path / "catalog" / "workspaces.yaml"),
                "--pwd",
                str(other),
            ],
            {},
        )


def test_pwd_binding_rejects_a_directory_outside_any_repository(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_project_repo(root)
    outside = tmp_path / "outside"
    outside.mkdir()

    with pytest.raises(StartupConfigError, match=_BINDING_REJECTED):
        parse_config(
            [
                "--project-root",
                str(root),
                "--workspace-catalog",
                str(tmp_path / "catalog" / "workspaces.yaml"),
                "--pwd",
                str(outside),
            ],
            {},
        )


def test_cli_pwd_wins_over_environment(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_project_repo(root)
    linked = tmp_path / "linked"
    _add_worktree(root, linked, "-b", "feature/one")
    other = tmp_path / "other"
    _init_repo(other)

    config = parse_config(
        [
            "--project-root",
            str(root),
            "--workspace-catalog",
            str(tmp_path / "catalog" / "workspaces.yaml"),
            "--pwd",
            str(linked),
        ],
        {"ASGS_PWD": str(other)},
    )

    assert config.bound_worktree_id == derive_worktree_id(linked)


@pytest.mark.parametrize(
    ("arguments", "environment"),
    [
        (["--pwd", ""], {}),
        ([], {"ASGS_PWD": ""}),
    ],
)
def test_empty_pwd_declaration_is_rejected(
    tmp_path: Path, arguments: list[str], environment: dict[str, str]
) -> None:
    root = tmp_path / "repo"
    _init_project_repo(root)

    with pytest.raises(StartupConfigError, match="ASGS_PWD must not be empty"):
        parse_config(
            [
                "--project-root",
                str(root),
                "--workspace-catalog",
                str(tmp_path / "catalog" / "workspaces.yaml"),
                *arguments,
            ],
            environment,
        )


def test_absent_pwd_leaves_no_binding(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_project_repo(root)

    config = parse_config(
        [
            "--project-root",
            str(root),
            "--workspace-catalog",
            str(tmp_path / "catalog" / "workspaces.yaml"),
        ],
        {},
    )

    assert config.bound_workdir is None
    assert config.bound_worktree_id is None
    assert ToolDependencies.from_config(config).bound_worktree_id is None
