"""Start a disposable local ASGS visualization demo without changing the fixture."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

import yaml  # type: ignore[import-untyped]

from asgs.application import workspace_catalog_path
from asgs.visualization.instance import main as workspace_main
from asgs.visualization.service import VisualizationService
from asgs.workspaces import WorkspaceCatalog


_ROOT = Path(__file__).resolve().parents[1]
_FIXTURE_ROOT = _ROOT / "examples" / "mcp-demo"
_TIMEOUT_SECONDS = 20


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer between 1 and 65535") from error
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("must be between 1 and 65535")
    return port


def _arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the isolated ASGS visualization observatory demo."
    )
    parser.add_argument(
        "--prepare-only",
        action="store_true",
        help="prepare catalogued Git worktrees and print JSON",
    )
    parser.add_argument(
        "--parent", type=Path, help="empty or nonexistent parent directory for --prepare-only"
    )
    parser.add_argument(
        "--api-port", default=9125, type=_port, help="loopback visualization API port"
    )
    parser.add_argument("--ui-port", default=8125, type=_port, help="loopback static UI port")
    arguments = parser.parse_args(argv)
    if arguments.prepare_only and arguments.parent is None:
        parser.error("--prepare-only requires --parent")
    if not arguments.prepare_only and arguments.parent is not None:
        parser.error("--parent is supported only with --prepare-only")
    return arguments


def _run_git(project: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", *arguments],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        timeout=_TIMEOUT_SECONDS,
    )


def _write_project_identity(project: Path, project_id: str, project_name: str) -> None:
    manifest_path = project / ".asgs" / "config.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise RuntimeError("fixture manifest must be a mapping")
    manifest["project_id"] = project_id
    manifest["project_name"] = project_name
    manifest_path.write_text(
        yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


def _initialize_git(project: Path) -> None:
    _run_git(project, "init")
    _run_git(project, "config", "user.name", "ASGS visualization demo")
    _run_git(project, "config", "user.email", "demo@example.invalid")
    _run_git(project, "add", ".")
    _run_git(project, "commit", "-m", "visualization demo fixture")


def _change_linked_task_summary(project: Path) -> None:
    task_path = project / ".asgs" / "records" / "tasks" / "task.visualization.yaml"
    source = task_path.read_text(encoding="utf-8")
    previous = "summary: 汇聚模块语义并生成只读系统观测概览"
    replacement = "summary: 链接工作树：验证模块观测快照差异"
    if source.count(previous) != 1:
        raise RuntimeError("fixture task.visualization summary is unexpectedly shaped")
    task_path.write_text(source.replace(previous, replacement), encoding="utf-8")
    _run_git(project, "add", task_path.relative_to(project).as_posix())
    _run_git(project, "commit", "-m", "vary visualization task for linked worktree")


def _prepare_parent(
    parent: Path,
    api_port: int,
    ui_port: int,
    *,
    catalog_path: Path | None = None,
) -> dict[str, Any]:
    parent = parent.resolve()
    if parent.exists():
        if not parent.is_dir():
            raise RuntimeError(f"demo parent is not a directory: {parent}")
        if any(parent.iterdir()):
            raise RuntimeError(f"refusing to overwrite non-empty demo parent: {parent}")
    else:
        parent.mkdir(parents=True)
    primary = parent / "primary-project"
    secondary = parent / "secondary-project"
    linked = parent / "primary-linked-worktree"
    catalog_path = (
        parent / "catalog" / "workspaces.yaml" if catalog_path is None else Path(catalog_path)
    )
    shutil.copytree(_FIXTURE_ROOT, primary)
    shutil.copytree(_FIXTURE_ROOT, secondary)
    _write_project_identity(secondary, str(uuid4()), "mcp-demo-secondary")
    _initialize_git(primary)
    _initialize_git(secondary)
    catalog = WorkspaceCatalog(catalog_path)
    primary_workspace = catalog.attach(primary)
    _run_git(primary, "worktree", "add", "-b", "observatory-variant", str(linked))
    _change_linked_task_summary(linked)
    linked_workspace = catalog.attach(linked)
    secondary_workspace = catalog.attach(secondary)
    repositories = VisualizationService(catalog).repositories()
    if len(repositories) != 2 or sum(len(repository.worktrees) for repository in repositories) != 3:
        raise RuntimeError("visualization demo did not prepare the expected catalog topology")
    api_url = f"http://127.0.0.1:{api_port}"
    ui_url = f"http://127.0.0.1:{ui_port}/?{urlencode({'api': api_url})}"
    return {
        "parent": str(parent),
        "catalog": str(catalog_path),
        "primary_project_root": str(primary),
        "linked_project_root": str(linked),
        "secondary_project_root": str(secondary),
        "ui_url": ui_url,
        "repositories": len(repositories),
        "worktrees": sum(len(repository.worktrees) for repository in repositories),
        "primary_project_id": str(primary_workspace.project_id),
        "primary_workspace_ids": [
            str(primary_workspace.workspace_id),
            str(linked_workspace.workspace_id),
        ],
        "secondary_workspace_id": str(secondary_workspace.workspace_id),
    }


def main(argv: list[str] | None = None) -> int:
    arguments = _arguments(argv)
    if arguments.prepare_only:
        prepared = _prepare_parent(arguments.parent, arguments.api_port, arguments.ui_port)
        print(
            json.dumps(
                prepared, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
            )
        )
        return 0
    parent = Path(tempfile.mkdtemp(prefix="asgs-visualization-demo-"))
    prepared = _prepare_parent(
        parent,
        arguments.api_port,
        arguments.ui_port,
        catalog_path=workspace_catalog_path(),
    )
    workspace_main(
        [
            "start",
            "--project-root",
            str(prepared["primary_project_root"]),
            "--api-port",
            str(arguments.api_port),
            "--ui-port",
            str(arguments.ui_port),
        ]
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
