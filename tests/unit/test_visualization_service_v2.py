"""Unit contracts for the committed-snapshot V2 visualization service."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest

from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectManifest
from asgs.records import RecordSet
from asgs.schema.models import Registry
from asgs.visualization.git_snapshot import CommittedProjectSnapshot, CommittedSnapshotMeta
import asgs.visualization.service_v2 as service_v2_module
from asgs.visualization.service_v2 import VisualizationServiceV2
from asgs.workspaces import Workspace, WorkspaceCatalog

_PROJECT_A = UUID("11111111-1111-1111-1111-111111111111")
_PROJECT_B = UUID("22222222-2222-2222-2222-222222222222")
_WORKSPACE_A1 = UUID("11111111-0000-0000-0000-000000000001")
_WORKSPACE_A2 = UUID("11111111-0000-0000-0000-000000000002")
_WORKSPACE_B = UUID("22222222-0000-0000-0000-000000000001")
_COMMIT_A = "a" * 40
_COMMIT_B = "b" * 40


class FakeLoader:
    def __init__(self, snapshot: CommittedProjectSnapshot) -> None:
        self.snapshot = snapshot
        self.calls: list[Workspace] = []

    def load(self, workspace: Workspace) -> CommittedProjectSnapshot:
        self.calls.append(workspace)
        return self.snapshot


class FailingLoader:
    def load(self, _workspace: Workspace) -> CommittedProjectSnapshot:
        raise AssertionError("snapshot loader must not be called")


def _workspace(
    project_id: UUID,
    workspace_id: UUID,
    project_name: str,
    root: Path,
    *,
    branch: str = "stale-catalog-branch",
    git_connected: bool = False,
) -> Workspace:
    return Workspace(
        project_id, workspace_id, project_name, branch, root, git_connected=git_connected
    )


def _catalog(path: Path, workspaces: tuple[Workspace, ...] = ()) -> WorkspaceCatalog:
    catalog = WorkspaceCatalog(path)
    catalog._write_entries(  # noqa: SLF001 - construct the real catalog read boundary.
        {(workspace.project_id, workspace.workspace_id): workspace for workspace in workspaces}
    )
    return catalog


def _snapshot(
    *,
    asgs_version: str = "0.2.0",
    project_id: UUID = _PROJECT_A,
    workspace_id: UUID = _WORKSPACE_A1,
) -> CommittedProjectSnapshot:
    manifest = ProjectManifest(
        schema="asgs-project/v1",
        project_id=project_id,
        project_name="Alpha",
        state_root=".agent-state",
        engine_version="0.2.0",
        registry_revision=1,
    )
    return CommittedProjectSnapshot(
        meta=CommittedSnapshotMeta(
            asgs_version=asgs_version,
            project_id=project_id,
            workspace_id=workspace_id,
            commit_id=_COMMIT_A,
            commit_short_id=_COMMIT_A[:12],
            commit_subject="Committed snapshot",
            branch="main",
        ),
        project_name="Alpha",
        manifest=manifest,
        registry=Registry({}, {}, {}),
        records=RecordSet({}),
    )


def test_health_resolves_real_runtime_identity_once_and_never_touches_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    version_calls: list[None] = []

    def version() -> str:
        version_calls.append(None)
        return "0.2.0"

    monkeypatch.setattr(service_v2_module, "runtime_version", version)
    service = VisualizationServiceV2(
        _catalog(tmp_path / "catalog.yaml"),
        loader=FailingLoader(),
        probe=lambda _root: (_ for _ in ()).throw(AssertionError("Git probe")),
    )

    first = service.health()
    second = service.health()

    assert version_calls == [None]
    assert first == second
    assert first.model_dump(mode="json") == {
        "meta": {"api_version": "v2", "asgs_version": "0.2.0"},
        "status": "ok",
        "mode": "read_only",
    }


def test_version_unavailable_aborts_service_construction_synchronously(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unavailable = AsgsError(
        ErrorCode.VERSION_UNAVAILABLE,
        "Installed ASGS distribution version is unavailable.",
        details={"distribution": "asgs"},
    )

    def fail() -> str:
        raise unavailable

    monkeypatch.setattr(service_v2_module, "runtime_version", fail)

    with pytest.raises(AsgsError) as raised:
        VisualizationServiceV2(_catalog(tmp_path / "catalog.yaml"))

    assert raised.value is unavailable


def test_repositories_probe_each_worktree_independently_and_never_load_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_v2_module, "runtime_version", lambda: "0.2.0")
    root_a1 = tmp_path / "project-a1"
    root_a2 = tmp_path / "project-a2"
    root_b = tmp_path / "project-b"
    workspaces = (
        _workspace(_PROJECT_B, _WORKSPACE_B, "Beta", root_b),
        _workspace(_PROJECT_A, _WORKSPACE_A2, "Alpha", root_a2),
        _workspace(_PROJECT_A, _WORKSPACE_A1, "Alpha", root_a1),
    )
    calls: list[Path] = []

    def probe(root: Path) -> tuple[str, str]:
        calls.append(root)
        if root == root_a2:
            raise RuntimeError("isolated probe failure")
        if root == root_b:
            return _COMMIT_B, "DETACHED"
        return _COMMIT_A, "main"

    response = VisualizationServiceV2(
        _catalog(tmp_path / "catalog.yaml", workspaces),
        loader=FailingLoader(),
        probe=probe,
    ).repositories()

    assert calls == [root_a1, root_a2, root_b]
    assert [item.project_id for item in response.repositories] == [_PROJECT_A, _PROJECT_B]
    assert [item.workspace_id for item in response.repositories[0].worktrees] == [
        _WORKSPACE_A1,
        _WORKSPACE_A2,
    ]
    assert response.repositories[0].worktrees[0].model_dump(mode="json") == {
        "workspace_id": str(_WORKSPACE_A1),
        "link_state": "connected",
        "available": True,
        "branch": "main",
        "head_commit_id": _COMMIT_A,
    }
    # root_a2 has no live worktree and its root does not exist on disk, so the
    # branch committed tree cannot resolve and the entry is missing.
    assert response.repositories[0].worktrees[1].model_dump(mode="json") == {
        "workspace_id": str(_WORKSPACE_A2),
        "link_state": "missing",
        "available": False,
        "branch": None,
        "head_commit_id": None,
    }
    assert response.repositories[1].worktrees[0].branch == "DETACHED"
    payload = response.model_dump(mode="json")
    assert "root" not in str(payload)
    assert "stale-catalog-branch" not in str(payload)


def test_repositories_projects_the_committed_manifest_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_v2_module, "runtime_version", lambda: "0.2.0")
    root_a1 = tmp_path / "project-a1"
    root_a2 = tmp_path / "project-a2"
    workspaces = (
        _workspace(_PROJECT_A, _WORKSPACE_A1, "Stale catalog name", root_a1),
        _workspace(_PROJECT_A, _WORKSPACE_A2, "Stale catalog name", root_a2),
    )
    manifest = ProjectManifest(
        schema="asgs-project/v1",
        project_id=_PROJECT_A,
        project_name="Committed Alpha",
        state_root=".agent-state",
        engine_version="0.2.0",
        registry_revision=1,
    )
    snapshot = replace(
        _snapshot(),
        project_name="Committed Alpha",
        manifest=manifest,
    )
    observed: list[Workspace] = []

    class ReadManifestLoader:
        def load(self, _workspace: Workspace) -> CommittedProjectSnapshot:
            return snapshot

        def read_manifest(self, workspace: Workspace) -> ProjectManifest:
            observed.append(workspace)
            return manifest

    response = VisualizationServiceV2(
        _catalog(tmp_path / "catalog.yaml", workspaces),
        loader=ReadManifestLoader(),  # type: ignore[arg-type]
        probe=lambda _root: (_COMMIT_A, "main"),
    ).repositories()

    assert observed == [workspaces[0], workspaces[1]]
    assert response.repositories[0].project_name == "Committed Alpha"
    assert response.repositories[0].worktrees[0].model_dump(mode="json") == {
        "workspace_id": str(_WORKSPACE_A1),
        "link_state": "connected",
        "available": True,
        "branch": "main",
        "head_commit_id": _COMMIT_A,
    }


def test_repositories_degrades_to_catalog_name_when_committed_manifest_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_v2_module, "runtime_version", lambda: "0.2.0")
    root = tmp_path / "project"
    workspaces = (_workspace(_PROJECT_A, _WORKSPACE_A1, "Catalog name", root),)

    class BrokenManifestLoader:
        def load(self, _workspace: Workspace) -> CommittedProjectSnapshot:
            raise AssertionError("snapshot loader must not be called")

        def read_manifest(self, _workspace: Workspace) -> ProjectManifest:
            raise AsgsError(ErrorCode.GIT_SNAPSHOT_READ_FAILED, "broken manifest")

    response = VisualizationServiceV2(
        _catalog(tmp_path / "catalog.yaml", workspaces),
        loader=BrokenManifestLoader(),  # type: ignore[arg-type]
        probe=lambda _root: (_COMMIT_A, "main"),
    ).repositories()

    assert response.repositories[0].project_name == "Catalog name"
    assert response.repositories[0].worktrees[0].available is True


def test_repositories_link_state_connected_when_probe_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_v2_module, "runtime_version", lambda: "0.2.0")
    root = tmp_path / "project"
    workspace = _workspace(
        _PROJECT_A, _WORKSPACE_A1, "Alpha", root, branch="main", git_connected=True
    )

    response = VisualizationServiceV2(
        _catalog(tmp_path / "catalog.yaml", (workspace,)),
        loader=FailingLoader(),
        probe=lambda _root: (_COMMIT_A, "main"),
    ).repositories()

    assert response.repositories[0].worktrees[0].model_dump(mode="json") == {
        "workspace_id": str(_WORKSPACE_A1),
        "link_state": "connected",
        "available": True,
        "branch": "main",
        "head_commit_id": _COMMIT_A,
    }


def test_repositories_link_state_missing_when_connected_target_vanishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_v2_module, "runtime_version", lambda: "0.2.0")
    root = tmp_path / "project"
    workspace = _workspace(
        _PROJECT_A, _WORKSPACE_A1, "Alpha", root, branch="main", git_connected=True
    )

    def fail_probe(_root: Path) -> tuple[str, str]:
        raise RuntimeError("worktree directory was moved or deleted")

    response = VisualizationServiceV2(
        _catalog(tmp_path / "catalog.yaml", (workspace,)),
        loader=FailingLoader(),
        probe=fail_probe,
    ).repositories()

    assert response.repositories[0].worktrees[0].model_dump(mode="json") == {
        "workspace_id": str(_WORKSPACE_A1),
        "link_state": "missing",
        "available": False,
        "branch": None,
        "head_commit_id": None,
    }


def test_repositories_link_state_disconnected_when_branch_tree_resolves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_v2_module, "runtime_version", lambda: "0.2.0")
    root = tmp_path / "project"
    workspace = _workspace(
        _PROJECT_A, _WORKSPACE_A1, "Alpha", root, branch="feature/x", git_connected=False
    )
    resolved: list[Workspace] = []

    def fail_probe(_root: Path) -> tuple[str, str]:
        raise RuntimeError("no real worktree")

    def resolvable(candidate: Workspace) -> bool:
        resolved.append(candidate)
        return True

    response = VisualizationServiceV2(
        _catalog(tmp_path / "catalog.yaml", (workspace,)),
        loader=FailingLoader(),
        probe=fail_probe,
        branch_resolvable=resolvable,
    ).repositories()

    assert resolved == [workspace]
    assert response.repositories[0].worktrees[0].model_dump(mode="json") == {
        "workspace_id": str(_WORKSPACE_A1),
        "link_state": "disconnected",
        "available": False,
        "branch": None,
        "head_commit_id": None,
    }


def test_repositories_link_state_missing_when_disconnected_branch_tree_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_v2_module, "runtime_version", lambda: "0.2.0")
    root = tmp_path / "project"
    workspace = _workspace(
        _PROJECT_A, _WORKSPACE_A1, "Alpha", root, branch="feature/removed", git_connected=False
    )

    def fail_probe(_root: Path) -> tuple[str, str]:
        raise RuntimeError("no real worktree")

    response = VisualizationServiceV2(
        _catalog(tmp_path / "catalog.yaml", (workspace,)),
        loader=FailingLoader(),
        probe=fail_probe,
        branch_resolvable=lambda _candidate: False,
    ).repositories()

    assert response.repositories[0].worktrees[0].link_state == "missing"


def test_each_selected_resource_loads_exactly_one_snapshot_and_projects_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_v2_module, "runtime_version", lambda: "0.2.0")
    workspace = _workspace(_PROJECT_A, _WORKSPACE_A1, "Alpha", tmp_path / "project")
    loader = FakeLoader(_snapshot())
    service = VisualizationServiceV2(
        _catalog(tmp_path / "catalog.yaml", (workspace,)),
        loader=loader,
        probe=lambda _root: (_COMMIT_A, "main"),
    )

    responses = (
        service.overview(_PROJECT_A, _WORKSPACE_A1),
        service.project_structure(_PROJECT_A, _WORKSPACE_A1),
        service.plans(_PROJECT_A, _WORKSPACE_A1),
        service.todos(_PROJECT_A, _WORKSPACE_A1),
        service.tasks(_PROJECT_A, _WORKSPACE_A1),
        service.test_cases(_PROJECT_A, _WORKSPACE_A1),
    )

    assert loader.calls == [workspace] * 6
    assert all(response.meta.asgs_version == "0.2.0" for response in responses)
    assert all(response.meta.commit_id == _COMMIT_A for response in responses)


def test_selected_snapshot_version_must_match_frozen_service_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_v2_module, "runtime_version", lambda: "0.2.0")
    workspace = _workspace(_PROJECT_A, _WORKSPACE_A1, "Alpha", tmp_path / "project")
    loader = FakeLoader(_snapshot(asgs_version="0.2.1"))
    service = VisualizationServiceV2(
        _catalog(tmp_path / "catalog.yaml", (workspace,)), loader=loader
    )

    with pytest.raises(AsgsError) as raised:
        service.plans(_PROJECT_A, _WORKSPACE_A1)

    assert loader.calls == [workspace]
    assert raised.value.code is ErrorCode.VERSION_UNAVAILABLE
    assert raised.value.details == {
        "service_asgs_version": "0.2.0",
        "snapshot_asgs_version": "0.2.1",
    }


def test_selected_snapshot_identity_must_match_requested_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_v2_module, "runtime_version", lambda: "0.2.0")
    workspace = _workspace(_PROJECT_A, _WORKSPACE_A1, "Alpha", tmp_path / "project")
    loader = FakeLoader(_snapshot(workspace_id=_WORKSPACE_A2))
    service = VisualizationServiceV2(
        _catalog(tmp_path / "catalog.yaml", (workspace,)), loader=loader
    )

    with pytest.raises(AsgsError) as raised:
        service.overview(_PROJECT_A, _WORKSPACE_A1)

    assert loader.calls == [workspace]
    assert raised.value.code is ErrorCode.INVALID_WORKSPACE
