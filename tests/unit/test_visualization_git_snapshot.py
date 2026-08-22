"""Committed Git snapshot loader contracts."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess
from uuid import UUID

import pytest
import yaml  # type: ignore[import-untyped]

import asgs.visualization.git_snapshot as git_snapshot
from asgs.errors import AsgsError, ErrorCode
from asgs.versioning import runtime_version
from asgs.workspaces import Workspace


_PROJECT_ID = UUID("3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517")
_WORKSPACE_ID = UUID("550e8400-e29b-41d4-a716-446655440000")
_COMMIT_ID = "a" * 40
_STATE_ROOT = ".agent-state"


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
    """A fixed Git tree that makes every committed-blob command observable."""

    def __init__(
        self,
        *,
        state_root: object = _STATE_ROOT,
        project_id: UUID = _PROJECT_ID,
        top_level: Path | None = None,
        manifest_repo_paths: tuple[str, ...] = (".asgs.yaml",),
    ) -> None:
        self.commit_id = _COMMIT_ID
        self.branch = "main"
        self.subject = "committed fixture"
        self.calls: list[GitCall] = []
        self.modes: dict[str, str] = {}
        self._change: str | None = None
        self._changed = False
        self._top_level = top_level
        prefix = "" if state_root == "." else str(state_root)

        def _state_path(child: str) -> str:
            return child if not prefix else f"{prefix}/{child}"

        manifest_bytes = yaml.safe_dump(
            {
                "schema": "asgs-project/v1",
                "project_id": str(project_id),
                "project_name": "committed fixture",
                "state_root": state_root,
                "engine_version": "0.2.0",
                "registry_revision": 1,
            },
            sort_keys=True,
        ).encode("utf-8")
        self.blobs = {
            **{repo_path: manifest_bytes for repo_path in manifest_repo_paths},
            _state_path(
                "registry/field-types.yaml"
            ): b"version: 1\ntypes:\n  string:\n    kind: string\n",
            _state_path("registry/fields.yaml"): (
                b"version: 1\nfields:\n  id:\n    type: string\n  type:\n    type: string\n"
                b"  summary:\n    type: string\nrecord_types:\n  task:\n"
                b"    required: [id, type, summary]\n    optional: []\n"
            ),
            _state_path("records/tasks/task.example.yaml"): (
                b"id: task.example\ntype: task\nsummary: Committed task\n"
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
        if arguments == ("rev-parse", "--show-toplevel"):
            if self._top_level is not None:
                return str(Path(self._top_level).resolve()).encode("utf-8")
            return str(Path(_root).resolve()).encode("utf-8")
        if arguments == ("branch", "--show-current"):
            return f"{self.branch}\n".encode("utf-8")
        if arguments == ("show", "-s", "--format=%s", self.commit_id):
            return f"{self.subject}\n".encode("utf-8")
        if arguments[0] == "ls-tree":
            return self._tree(arguments)
        if arguments[0] == "show":
            commit_id, repo_path = arguments[1].split(":", maxsplit=1)
            if commit_id != self.commit_id:
                raise AssertionError("blob read did not use the captured commit")
            return self.blobs[repo_path]
        raise AssertionError(f"unexpected Git command: {arguments!r}")

    def _apply_requested_change(self) -> None:
        if self._change is None or self._changed or not self.blob_calls:
            return
        self._changed = True
        if self._change == "new_commit":
            self.commit_id = "c" * 40
        elif self._change == "detach":
            self.branch = ""
        else:
            self.branch = "other"

    def _tree(self, arguments: tuple[str, ...]) -> bytes:
        commit_id = arguments[arguments.index("-z") + 1]
        if commit_id != self.commit_id:
            raise AssertionError("tree read did not use the captured commit")
        repo_path = arguments[-1]
        if "-r" in arguments:
            paths = sorted(path for path in self.blobs if path.startswith(f"{repo_path}/"))
        else:
            paths = [repo_path] if repo_path in self.blobs else []
        return b"".join(
            f"{self.modes.get(path, '100644')} blob {'b' * 40}\t{path}\0".encode("utf-8")
            for path in paths
        )


_MANIFEST_REPO_PATHS = (".asgs/config.yaml", ".asgs.yaml")


def _first_manifest_probe(fake_git: FakeGit) -> str:
    """Return the first manifest repo path the loader probed in the git tree."""
    return next(
        call.arguments[-1]
        for call in fake_git.blob_calls
        if call.arguments[-1] in _MANIFEST_REPO_PATHS
    )


def _workspace(root: Path) -> Workspace:
    return Workspace(
        project_id=_PROJECT_ID,
        workspace_id=_WORKSPACE_ID,
        project_name="stale catalog project name",
        branch="stale-catalog-branch",
        root=root,
    )


def _commit_v2_manifest(root: Path) -> None:
    manifest_path = root / ".asgs.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["engine_version"] = "0.2.0"
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=True), encoding="utf-8")
    subprocess.run(["git", "add", ".asgs.yaml"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-m", "upgrade fixture engine"], cwd=root, check=True)


def test_loader_ignores_dirty_and_staged_state(adoption_project: Path) -> None:
    _commit_v2_manifest(adoption_project)
    workspace = _workspace(adoption_project)
    expected = git_snapshot.CommittedProjectSnapshotLoader().load(workspace)

    (adoption_project / ".asgs.yaml").write_text("broken: true\n", encoding="utf-8")
    subprocess.run(["git", "add", ".asgs.yaml"], cwd=adoption_project, check=True)

    assert git_snapshot.CommittedProjectSnapshotLoader().load(workspace) == expected


def test_loader_reads_every_blob_from_the_captured_commit(tmp_path: Path) -> None:
    fake_git = FakeGit()

    snapshot = git_snapshot.CommittedProjectSnapshotLoader(run_git=fake_git).load(
        _workspace(tmp_path)
    )

    assert fake_git.blob_calls
    assert all(call.commit_id == snapshot.meta.commit_id for call in fake_git.blob_calls)


def test_loader_reads_the_manifest_from_the_new_config_layout(tmp_path: Path) -> None:
    fake_git = FakeGit(manifest_repo_paths=(".asgs/config.yaml",))

    snapshot = git_snapshot.CommittedProjectSnapshotLoader(run_git=fake_git).load(
        _workspace(tmp_path)
    )

    assert snapshot.manifest.project_id == _PROJECT_ID
    assert tuple(snapshot.records.by_id) == ("task.example",)
    assert _first_manifest_probe(fake_git) == ".asgs/config.yaml"


def test_loader_prefers_the_new_config_layout_over_the_legacy_manifest(
    tmp_path: Path,
) -> None:
    fake_git = FakeGit(manifest_repo_paths=(".asgs/config.yaml", ".asgs.yaml"))

    snapshot = git_snapshot.CommittedProjectSnapshotLoader(run_git=fake_git).load(
        _workspace(tmp_path)
    )

    assert snapshot.manifest.project_id == _PROJECT_ID
    assert _first_manifest_probe(fake_git) == ".asgs/config.yaml"


def test_loader_falls_back_to_the_legacy_manifest_when_the_new_layout_is_absent(
    tmp_path: Path,
) -> None:
    fake_git = FakeGit(manifest_repo_paths=(".asgs.yaml",))

    snapshot = git_snapshot.CommittedProjectSnapshotLoader(run_git=fake_git).load(
        _workspace(tmp_path)
    )

    assert snapshot.manifest.project_id == _PROJECT_ID
    manifest_probes = [
        call.arguments[-1]
        for call in fake_git.blob_calls
        if call.arguments[-1] in (".asgs/config.yaml", ".asgs.yaml")
    ]
    assert manifest_probes[0] == ".asgs/config.yaml"
    assert ".asgs.yaml" in manifest_probes


def test_loader_rejects_a_committed_manifest_for_another_catalog_project(tmp_path: Path) -> None:
    committed_project_id = UUID("d4cd01c1-d20e-4973-aef0-8a2571dfab51")

    with pytest.raises(AsgsError) as captured:
        git_snapshot.CommittedProjectSnapshotLoader(
            run_git=FakeGit(project_id=committed_project_id)
        ).load(_workspace(tmp_path))

    assert captured.value.code is ErrorCode.INVALID_WORKSPACE
    assert str(captured.value) == "Workspace manifest identity does not match its catalog entry."
    assert captured.value.details == {
        "catalog_project_id": str(_PROJECT_ID),
        "manifest_project_id": str(committed_project_id),
        "workspace_id": str(_WORKSPACE_ID),
    }


@pytest.mark.parametrize("change", ["new_commit", "detach", "switch_branch"])
def test_loader_rejects_head_or_branch_change_after_blob_reads(change: str, tmp_path: Path) -> None:
    fake_git = FakeGit()
    fake_git.change_after_blob_reads(change)

    with pytest.raises(AsgsError) as captured:
        git_snapshot.CommittedProjectSnapshotLoader(run_git=fake_git).load(_workspace(tmp_path))

    assert captured.value.code is ErrorCode.GIT_HEAD_CHANGED
    assert [
        call.arguments
        for call in fake_git.calls
        if call.arguments[:3] == ("show", "-s", "--format=%s")
    ] == [("show", "-s", "--format=%s", _COMMIT_ID)]
    assert sum(call.arguments[0] == "rev-parse" for call in fake_git.calls) == 2


def test_loader_maps_git_command_failures_to_snapshot_read_failure(tmp_path: Path) -> None:
    fake_git = FakeGit()

    def failing_git(root: Path, *arguments: str) -> bytes:
        if arguments[0] == "ls-tree":
            raise OSError("Git tree unavailable")
        return fake_git(root, *arguments)

    with pytest.raises(AsgsError) as captured:
        git_snapshot.CommittedProjectSnapshotLoader(run_git=failing_git).load(_workspace(tmp_path))

    assert captured.value.code is ErrorCode.GIT_SNAPSHOT_READ_FAILED


def test_loader_maps_malformed_git_tree_to_snapshot_read_failure(tmp_path: Path) -> None:
    fake_git = FakeGit()

    def malformed_tree_git(root: Path, *arguments: str) -> bytes:
        if arguments[0] == "ls-tree":
            return b"not a Git tree entry"
        return fake_git(root, *arguments)

    with pytest.raises(AsgsError) as captured:
        git_snapshot.CommittedProjectSnapshotLoader(run_git=malformed_tree_git).load(
            _workspace(tmp_path)
        )

    assert captured.value.code is ErrorCode.GIT_SNAPSHOT_READ_FAILED


@pytest.mark.parametrize(
    "failure",
    [
        OSError("Git transport unavailable"),
        subprocess.TimeoutExpired(["git", "rev-parse"], 15.0),
    ],
)
def test_loader_preserves_transport_failures_while_reading_initial_head(
    failure: BaseException, tmp_path: Path
) -> None:
    fake_git = FakeGit()

    def failing_initial_head(root: Path, *arguments: str) -> bytes:
        if arguments == ("rev-parse", "--verify", "HEAD^{commit}"):
            raise failure
        return fake_git(root, *arguments)

    with pytest.raises(AsgsError) as captured:
        git_snapshot.CommittedProjectSnapshotLoader(run_git=failing_initial_head).load(
            _workspace(tmp_path)
        )

    assert captured.value.code is ErrorCode.GIT_SNAPSHOT_READ_FAILED


@pytest.mark.parametrize("after_blobs", ["missing", "malformed"])
def test_loader_treats_an_unreadable_final_head_as_changed(
    after_blobs: str, tmp_path: Path
) -> None:
    fake_git = FakeGit()

    def final_head_disappears(root: Path, *arguments: str) -> bytes:
        if arguments == ("rev-parse", "--verify", "HEAD^{commit}") and fake_git.blob_calls:
            if after_blobs == "missing":
                raise subprocess.CalledProcessError(128, ["git", *arguments])
            return b"not-a-commit\n"
        return fake_git(root, *arguments)

    with pytest.raises(AsgsError) as captured:
        git_snapshot.CommittedProjectSnapshotLoader(run_git=final_head_disappears).load(
            _workspace(tmp_path)
        )

    assert captured.value.code is ErrorCode.GIT_HEAD_CHANGED
    assert sum(call.arguments[0] == "rev-parse" for call in fake_git.calls) == 1


def test_loader_preserves_branch_transport_failures_as_snapshot_read_failures(
    tmp_path: Path,
) -> None:
    fake_git = FakeGit()

    def failing_branch(root: Path, *arguments: str) -> bytes:
        if arguments == ("branch", "--show-current"):
            raise OSError("Git branch unavailable")
        return fake_git(root, *arguments)

    with pytest.raises(AsgsError) as captured:
        git_snapshot.CommittedProjectSnapshotLoader(run_git=failing_branch).load(
            _workspace(tmp_path)
        )

    assert captured.value.code is ErrorCode.GIT_SNAPSHOT_READ_FAILED


@pytest.mark.parametrize("state_root", [[], None, 1])
def test_loader_preserves_nonstring_fake_manifest_state_roots_as_invalid_projects(
    state_root: object, tmp_path: Path
) -> None:
    with pytest.raises(AsgsError) as captured:
        git_snapshot.CommittedProjectSnapshotLoader(run_git=FakeGit(state_root=state_root)).load(
            _workspace(tmp_path)
        )

    assert captured.value.code is ErrorCode.INVALID_PROJECT


@pytest.mark.parametrize("state_root", [[], None, 1])
def test_loader_preserves_nonstring_committed_manifest_state_roots_as_invalid_projects(
    state_root: object, adoption_project: Path
) -> None:
    manifest_path = adoption_project / ".asgs.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["engine_version"] = "0.2.0"
    manifest["state_root"] = state_root
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=True), encoding="utf-8")
    subprocess.run(["git", "add", ".asgs.yaml"], cwd=adoption_project, check=True)
    subprocess.run(
        ["git", "commit", "-m", "commit non-string state root"],
        cwd=adoption_project,
        check=True,
    )

    with pytest.raises(AsgsError) as captured:
        git_snapshot.CommittedProjectSnapshotLoader().load(_workspace(adoption_project))

    assert captured.value.code is ErrorCode.INVALID_PROJECT


def test_task4_snapshot_error_codes_are_explicit() -> None:
    assert {
        ErrorCode.GIT_HEAD_UNAVAILABLE,
        ErrorCode.GIT_HEAD_CHANGED,
        ErrorCode.COMMITTED_ASGS_STATE_NOT_FOUND,
        ErrorCode.INVALID_PROJECT_STRUCTURE,
    } == {
        "GIT_HEAD_UNAVAILABLE",
        "GIT_HEAD_CHANGED",
        "COMMITTED_ASGS_STATE_NOT_FOUND",
        "INVALID_PROJECT_STRUCTURE",
    }


@pytest.mark.parametrize(
    "state_root",
    [
        ".",
        "./state",
        "state/",
        "state//records",
        "state\\records",
        "state/../records",
        "/state",
        "C:/state",
    ],
)
def test_loader_rejects_noncanonical_committed_state_root(state_root: str, tmp_path: Path) -> None:
    with pytest.raises(AsgsError) as captured:
        git_snapshot.CommittedProjectSnapshotLoader(run_git=FakeGit(state_root=state_root)).load(
            _workspace(tmp_path)
        )

    assert captured.value.code is ErrorCode.GIT_SNAPSHOT_READ_FAILED


def test_loader_excludes_invalid_archived_records(tmp_path: Path) -> None:
    fake_git = FakeGit()
    fake_git.blobs[f"{_STATE_ROOT}/records/archive/broken.yaml"] = b"id: [\n"

    snapshot = git_snapshot.CommittedProjectSnapshotLoader(run_git=fake_git).load(
        _workspace(tmp_path)
    )

    assert tuple(snapshot.records.by_id) == ("task.example",)
    assert all(
        "archive" not in record.repo_path.split("/") for record in snapshot.records.by_id.values()
    )


def test_loader_rejects_committed_record_symlinks(tmp_path: Path) -> None:
    fake_git = FakeGit()
    record_path = f"{_STATE_ROOT}/records/tasks/task.example.yaml"
    fake_git.modes[record_path] = "120000"

    with pytest.raises(AsgsError) as captured:
        git_snapshot.CommittedProjectSnapshotLoader(run_git=fake_git).load(_workspace(tmp_path))

    assert captured.value.code is ErrorCode.GIT_SNAPSHOT_READ_FAILED


def test_snapshot_metadata_uses_runtime_and_committed_facts(tmp_path: Path) -> None:
    fake_git = FakeGit()

    snapshot = git_snapshot.CommittedProjectSnapshotLoader(run_git=fake_git).load(
        _workspace(tmp_path)
    )

    assert snapshot.meta.asgs_version == runtime_version()
    assert snapshot.meta.project_id == _PROJECT_ID
    assert snapshot.meta.workspace_id == _WORKSPACE_ID
    assert snapshot.meta.commit_id == _COMMIT_ID
    assert snapshot.meta.commit_short_id == _COMMIT_ID[:12]
    assert snapshot.meta.commit_subject == fake_git.subject
    assert snapshot.meta.branch == fake_git.branch
    assert snapshot.project_name == "committed fixture"


def test_default_git_runner_uses_bytes_and_bounded_safe_subprocess(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    observed: dict[str, object] = {}

    def run(arguments: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        observed["arguments"] = arguments
        observed["kwargs"] = kwargs
        return subprocess.CompletedProcess(arguments, 0, stdout=b"git bytes\n")

    monkeypatch.setattr(git_snapshot.subprocess, "run", run)

    assert git_snapshot._run_git(tmp_path, "rev-parse", "HEAD") == b"git bytes\n"  # noqa: SLF001
    assert observed["arguments"] == ["git", "rev-parse", "HEAD"]
    assert observed["kwargs"] == {
        "cwd": tmp_path,
        "check": True,
        "capture_output": True,
        "stdin": subprocess.DEVNULL,
        "timeout": git_snapshot._GIT_TIMEOUT,  # noqa: SLF001
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }


def test_exact_root_loader_resolves_and_loads_an_absolute_root(tmp_path: Path) -> None:
    fake_git = FakeGit()

    snapshot = git_snapshot.CommittedProjectSnapshotLoader(run_git=fake_git).load_exact_root(
        tmp_path
    )

    assert isinstance(snapshot, git_snapshot.ExactRootCommittedProjectSnapshot)
    assert snapshot.project_root == tmp_path.resolve()
    assert snapshot.commit_id == _COMMIT_ID
    assert snapshot.branch == "main"
    assert snapshot.manifest.project_id == _PROJECT_ID
    assert snapshot.manifest.state_root == _STATE_ROOT
    assert tuple(snapshot.records.by_id) == ("task.example",)


def test_exact_root_loader_resolves_a_noncanonical_absolute_root(tmp_path: Path) -> None:
    fake_git = FakeGit()

    snapshot = git_snapshot.CommittedProjectSnapshotLoader(run_git=fake_git).load_exact_root(
        tmp_path / "nested" / ".."
    )

    assert snapshot.project_root == tmp_path.resolve()


def test_exact_root_loader_rejects_a_relative_path(tmp_path: Path) -> None:
    def fail_git(root: Path, *arguments: str) -> bytes:
        raise AssertionError("Git must not run for a relative project root")

    with pytest.raises(AsgsError) as captured:
        git_snapshot.CommittedProjectSnapshotLoader(run_git=fail_git).load_exact_root(
            Path("relative")
        )

    assert captured.value.code is ErrorCode.INVALID_PROJECT


def test_exact_root_loader_rejects_a_descendant_node(tmp_path: Path) -> None:
    fake_git = FakeGit(top_level=tmp_path)

    with pytest.raises(AsgsError) as captured:
        git_snapshot.CommittedProjectSnapshotLoader(run_git=fake_git).load_exact_root(
            tmp_path / "nested"
        )

    assert captured.value.code is ErrorCode.INVALID_PROJECT


def test_exact_root_loader_joins_a_dot_state_root(tmp_path: Path) -> None:
    fake_git = FakeGit(state_root=".")

    snapshot = git_snapshot.CommittedProjectSnapshotLoader(run_git=fake_git).load_exact_root(
        tmp_path
    )

    assert snapshot.manifest.state_root == "."
    assert tuple(snapshot.records.by_id) == ("task.example",)


@pytest.mark.parametrize("change", ["new_commit", "detach", "switch_branch"])
def test_exact_root_loader_rejects_head_or_branch_change(change: str, tmp_path: Path) -> None:
    fake_git = FakeGit()
    fake_git.change_after_blob_reads(change)

    with pytest.raises(AsgsError) as captured:
        git_snapshot.CommittedProjectSnapshotLoader(run_git=fake_git).load_exact_root(tmp_path)

    assert captured.value.code is ErrorCode.GIT_HEAD_CHANGED


def test_exact_root_loader_ignores_dirty_and_staged_state(adoption_project: Path) -> None:
    _commit_v2_manifest(adoption_project)
    expected = git_snapshot.CommittedProjectSnapshotLoader().load_exact_root(adoption_project)

    (adoption_project / ".asgs.yaml").write_text("broken: true\n", encoding="utf-8")
    subprocess.run(["git", "add", ".asgs.yaml"], cwd=adoption_project, check=True)

    assert (
        git_snapshot.CommittedProjectSnapshotLoader().load_exact_root(adoption_project) == expected
    )
