"""Committed architecture asset loader contracts."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess

import pytest

from asgs.architecture.codec import (
    ArchitectureAssetError,
    dump_architecture_guide,
    dump_architecture_links,
)
from asgs.architecture.git_snapshot import (
    ArchitectureAssetLoadError,
    CommittedArchitectureAssetLoader,
)
from asgs.architecture.models import (
    GUIDE_SCHEMA,
    LINKS_SCHEMA,
    ArchitectureCodeLocation,
    ArchitectureGuide,
    ArchitectureLinkSet,
    ArchitectureMaterial,
    ArchitectureRelation,
    ArchitectureSection,
    ArchitectureSubject,
)

_ASSETS_ROOT = ".agent-state/assets"
_COMMIT_ID = "a" * 40
_SOURCE_COMMIT = "c" * 40


@dataclass(frozen=True)
class GitCall:
    """One Git command captured by the in-memory repository double."""

    arguments: tuple[str, ...]

    @property
    def commit_id(self) -> str:
        if self.arguments[0] == "show":
            return self.arguments[1].split(":", maxsplit=1)[0]
        return self.arguments[self.arguments.index("-z") + 1]


class FakeGit:
    """A fixed Git tree that makes every committed-asset command observable."""

    def __init__(self, *, assets_root: str = _ASSETS_ROOT) -> None:
        self.commit_id = _COMMIT_ID
        self.branch = "main"
        self.calls: list[GitCall] = []
        self.entries: dict[str, tuple[str, str]] = {}
        self.unfiltered_entries: dict[str, tuple[str, str]] = {}
        self._change: str | None = None
        self._changed = False
        self._assets_root = assets_root
        self.blobs: dict[str, bytes] = {
            f"{assets_root}/architecture/architecture.main.yaml": dump_architecture_guide(
                _sample_guide()
            ),
            f"{assets_root}/architecture-links/Plan/plan.example.yaml": dump_architecture_links(
                _sample_links()
            ),
        }

    @property
    def blob_calls(self) -> list[GitCall]:
        return [
            call
            for call in self.calls
            if call.arguments[0] == "ls-tree"
            or (call.arguments[0] == "show" and ":" in call.arguments[1])
        ]

    def change_after_blob_reads(self, change: str) -> None:
        if change not in {"new_commit", "detach", "switch_branch"}:
            raise ValueError(f"unsupported Git fact change: {change}")
        self._change = change

    def __call__(self, _root: Path, *arguments: str) -> bytes:
        call = GitCall(arguments)
        self.calls.append(call)
        if arguments == ("rev-parse", "--verify", "HEAD^{commit}"):
            self._apply_requested_change()
            return f"{self.commit_id}\n".encode("ascii")
        if arguments == ("branch", "--show-current"):
            return f"{self.branch}\n".encode("utf-8")
        if arguments[0] == "ls-tree":
            return self._tree(arguments)
        if arguments[0] == "show":
            commit_id, repo_path = arguments[1].split(":", maxsplit=1)
            if commit_id != self.commit_id:
                raise AssertionError("blob read did not use the captured commit")
            if repo_path not in self.blobs:
                raise AssertionError(f"unexpected blob path: {repo_path}")
            return self.blobs[repo_path]
        raise AssertionError(f"unexpected Git command: {arguments!r}")

    def _apply_requested_change(self) -> None:
        if self._change is None or self._changed or not self.blob_calls:
            return
        self._changed = True
        if self._change == "new_commit":
            self.commit_id = "d" * 40
        elif self._change == "detach":
            self.branch = ""
        else:
            self.branch = "other"

    def _tree(self, arguments: tuple[str, ...]) -> bytes:
        commit_id = arguments[arguments.index("-z") + 1]
        if commit_id != self.commit_id:
            raise AssertionError("tree read did not use the captured commit")
        repo_path = arguments[-1]
        if "-r" not in arguments:
            paths = [repo_path] if repo_path in self.blobs else []
        else:
            under_prefix = {path for path in self.blobs if path.startswith(f"{repo_path}/")}
            paths = sorted({*under_prefix, *self.entries, *self.unfiltered_entries})
        rendered = bytearray()
        for path in paths:
            mode, object_type = self.entries.get(path, ("100644", "blob"))
            rendered += f"{mode} {object_type} {'b' * 40}\t{path}\0".encode("utf-8")
        return bytes(rendered)


def _sample_guide(*, source_commit: str = _SOURCE_COMMIT) -> ArchitectureGuide:
    return ArchitectureGuide(
        guide_schema=GUIDE_SCHEMA,
        id="architecture.main",
        asset_revision=1,
        source_commit=source_commit,
        title="ASGS 架构说明",
        summary="业务含义与代码位置的快速参考",
        sections=(
            ArchitectureSection(
                id="module.planning",
                kind="module",
                title="规划核心",
                summary="管理 Requirement、Plan、Stage 与 Task",
                responsibilities=("检查计划结构",),
                code_locations=(
                    ArchitectureCodeLocation(kind="directory", path="src/asgs/plans/"),
                    ArchitectureCodeLocation(
                        kind="symbol_hint",
                        path="src/asgs/plans/dependency_graph.py",
                        symbol="build_plan_stage_dependency_graph",
                    ),
                ),
                relations=(
                    ArchitectureRelation(
                        target_section_id="module.transactions",
                        kind="uses",
                        summary="写入",
                    ),
                ),
            ),
        ),
    )


def _sample_links() -> ArchitectureLinkSet:
    return ArchitectureLinkSet(
        link_schema=LINKS_SCHEMA,
        asset_revision=1,
        subject=ArchitectureSubject(kind="Plan", id="plan.example"),
        materials=(
            ArchitectureMaterial(
                kind="architecture_guide",
                guide_id="architecture.main",
                section_ids=("module.planning",),
                note="实施前快速了解规划模块",
            ),
        ),
    )


def test_loader_reads_every_guide_and_link_from_the_captured_commit(tmp_path: Path) -> None:
    fake_git = FakeGit()

    snapshot = CommittedArchitectureAssetLoader(run_git=fake_git).load_assets(tmp_path)

    assert snapshot.present is True
    assert snapshot.snapshot_commit == _COMMIT_ID
    assert len(snapshot.guides) == 1
    assert snapshot.guides[0].repo_path == (f"{_ASSETS_ROOT}/architecture/architecture.main.yaml")
    assert snapshot.guides[0].guide == _sample_guide()
    assert len(snapshot.git_links) == 1
    assert snapshot.git_links[0].repo_path == (
        f"{_ASSETS_ROOT}/architecture-links/Plan/plan.example.yaml"
    )
    assert snapshot.git_links[0].links == _sample_links()
    assert snapshot.errors == ()
    assert fake_git.blob_calls
    assert all(call.commit_id == snapshot.snapshot_commit for call in fake_git.blob_calls)


@pytest.mark.parametrize("change", ["new_commit", "detach", "switch_branch"])
def test_loader_rejects_head_or_branch_change_after_blob_reads(change: str, tmp_path: Path) -> None:
    fake_git = FakeGit()
    fake_git.change_after_blob_reads(change)

    with pytest.raises(ArchitectureAssetLoadError) as captured:
        CommittedArchitectureAssetLoader(run_git=fake_git).load_assets(tmp_path)

    assert captured.value.reason == "head_changed"
    assert sum(call.arguments[0] == "rev-parse" for call in fake_git.calls) == 2


def test_loader_reports_present_false_without_any_committed_assets(tmp_path: Path) -> None:
    fake_git = FakeGit()
    fake_git.blobs.clear()

    snapshot = CommittedArchitectureAssetLoader(run_git=fake_git).load_assets(tmp_path)

    assert snapshot.present is False
    assert snapshot.snapshot_commit == _COMMIT_ID
    assert snapshot.guides == ()
    assert snapshot.git_links == ()
    assert snapshot.errors == ()


def test_loader_collects_corrupted_guides_as_asset_errors(tmp_path: Path) -> None:
    fake_git = FakeGit()
    fake_git.blobs[f"{_ASSETS_ROOT}/architecture/architecture.broken.yaml"] = (
        b"schema: asgs-architecture-guide/v1\nid: [\n"
    )

    snapshot = CommittedArchitectureAssetLoader(run_git=fake_git).load_assets(tmp_path)

    assert [item.repo_path for item in snapshot.guides] == [
        f"{_ASSETS_ROOT}/architecture/architecture.main.yaml"
    ]
    assert len(snapshot.errors) == 1
    assert isinstance(snapshot.errors[0], ArchitectureAssetError)
    assert "architecture.broken.yaml" in str(snapshot.errors[0])


def test_loader_collects_corrupted_link_sets_without_failing_guides(tmp_path: Path) -> None:
    fake_git = FakeGit()
    fake_git.blobs[f"{_ASSETS_ROOT}/architecture-links/Task/task.x.yaml"] = (
        b"schema: asgs-architecture-links/v1\nasset_revision: nope\n"
    )

    snapshot = CommittedArchitectureAssetLoader(run_git=fake_git).load_assets(tmp_path)

    assert len(snapshot.git_links) == 1
    assert len(snapshot.errors) == 1
    assert isinstance(snapshot.errors[0], ArchitectureAssetError)
    assert "task.x.yaml" in str(snapshot.errors[0])


def test_loader_preserves_snapshot_and_source_commits_independently(tmp_path: Path) -> None:
    fake_git = FakeGit()

    snapshot = CommittedArchitectureAssetLoader(run_git=fake_git).load_assets(tmp_path)

    assert snapshot.snapshot_commit == _COMMIT_ID
    assert snapshot.guides[0].guide.source_commit == _SOURCE_COMMIT
    assert snapshot.guides[0].guide.source_commit != snapshot.snapshot_commit


@pytest.mark.parametrize(("mode", "object_type"), [("120000", "blob"), ("040000", "tree")])
def test_loader_rejects_non_regular_asset_blobs(
    mode: str, object_type: str, tmp_path: Path
) -> None:
    fake_git = FakeGit()
    fake_git.entries[f"{_ASSETS_ROOT}/architecture/architecture.main.yaml"] = (
        mode,
        object_type,
    )

    with pytest.raises(ArchitectureAssetLoadError) as captured:
        CommittedArchitectureAssetLoader(run_git=fake_git).load_assets(tmp_path)

    assert captured.value.reason == "snapshot_read_failed"


@pytest.mark.parametrize(
    "bad_path",
    [
        f"{_ASSETS_ROOT}/architecture/../escape.yaml",
        f"{_ASSETS_ROOT}/architecture/./dot.yaml",
        f"{_ASSETS_ROOT}/architecture//double.yaml",
    ],
)
def test_loader_rejects_out_of_bounds_tree_paths(bad_path: str, tmp_path: Path) -> None:
    fake_git = FakeGit()
    fake_git.entries[bad_path] = ("100644", "blob")

    with pytest.raises(ArchitectureAssetLoadError) as captured:
        CommittedArchitectureAssetLoader(run_git=fake_git).load_assets(tmp_path)

    assert captured.value.reason == "snapshot_read_failed"


def test_loader_rejects_tree_entries_outside_the_assets_root(tmp_path: Path) -> None:
    fake_git = FakeGit()
    fake_git.unfiltered_entries["/etc/passwd"] = ("100644", "blob")

    with pytest.raises(ArchitectureAssetLoadError) as captured:
        CommittedArchitectureAssetLoader(run_git=fake_git).load_assets(tmp_path)

    assert captured.value.reason == "snapshot_read_failed"


def test_loader_skips_non_asset_files_in_the_asset_directories(tmp_path: Path) -> None:
    fake_git = FakeGit()
    fake_git.blobs[f"{_ASSETS_ROOT}/architecture/README.md"] = b"not an asset\n"

    snapshot = CommittedArchitectureAssetLoader(run_git=fake_git).load_assets(tmp_path)

    assert [item.repo_path for item in snapshot.guides] == [
        f"{_ASSETS_ROOT}/architecture/architecture.main.yaml"
    ]
    assert snapshot.errors == ()


def test_loader_maps_git_command_failures_to_snapshot_errors(tmp_path: Path) -> None:
    fake_git = FakeGit()

    def failing_git(root: Path, *arguments: str) -> bytes:
        if arguments[0] == "ls-tree":
            raise OSError("Git tree unavailable")
        return fake_git(root, *arguments)

    with pytest.raises(ArchitectureAssetLoadError) as captured:
        CommittedArchitectureAssetLoader(run_git=failing_git).load_assets(tmp_path)

    assert captured.value.reason == "snapshot_read_failed"


def test_loader_maps_an_unborn_head_to_a_snapshot_error(tmp_path: Path) -> None:
    fake_git = FakeGit()

    def unborn_git(root: Path, *arguments: str) -> bytes:
        if arguments == ("rev-parse", "--verify", "HEAD^{commit}"):
            raise subprocess.CalledProcessError(128, ["git", *arguments])
        return fake_git(root, *arguments)

    with pytest.raises(ArchitectureAssetLoadError) as captured:
        CommittedArchitectureAssetLoader(run_git=unborn_git).load_assets(tmp_path)

    assert captured.value.reason == "head_unavailable"


def test_loader_accepts_a_custom_assets_root(tmp_path: Path) -> None:
    fake_git = FakeGit(assets_root="state/assets")

    snapshot = CommittedArchitectureAssetLoader(
        assets_root="state/assets", run_git=fake_git
    ).load_assets(tmp_path)

    assert snapshot.present is True
    assert [item.repo_path for item in snapshot.guides] == [
        "state/assets/architecture/architecture.main.yaml"
    ]


@pytest.mark.parametrize("assets_root", ["../assets", "/assets", "assets\\guides", ""])
def test_loader_rejects_a_noncanonical_assets_root(assets_root: str, tmp_path: Path) -> None:
    with pytest.raises(ArchitectureAssetLoadError) as captured:
        CommittedArchitectureAssetLoader(assets_root=assets_root)

    assert captured.value.reason == "invalid_assets_root"


def test_asset_load_error_carries_a_stable_reason() -> None:
    error = ArchitectureAssetLoadError(
        "head_changed", "Git HEAD changed.", details={"root": str(Path("."))}
    )

    assert error.reason == "head_changed"
    assert error.details == {"root": str(Path("."))}
    assert str(error) == "Git HEAD changed."
