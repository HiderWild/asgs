"""Read immutable ASGS state directly from one captured Git commit."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
import re
import subprocess
from typing import Literal
from uuid import UUID

import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectManifest, parse_project_manifest_bytes
from asgs.records import LoadedRecord, RecordSet, load_record_bytes
from asgs.schema.models import Registry
from asgs.schema.registry import load_registry_bytes
from asgs.versioning import assert_v2_engine_compatible, runtime_version
from asgs.workspaces import Workspace

_GIT_TIMEOUT = 15.0
_DETACHED = "DETACHED"
# Committed manifest candidates probed per commit, new layout first (layout
# PRD §7 C3); the legacy root ``.asgs.yaml`` stays readable (§8.3 dual-read).
_MANIFEST_PATHS = (".asgs/config.yaml", ".asgs.yaml")
_REGULAR_BLOB_MODES = frozenset({"100644", "100755"})
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")


@dataclass(frozen=True)
class GitFacts:
    """Facts read at the start of one committed snapshot request."""

    commit_id: str
    branch: str
    commit_subject: str


@dataclass(frozen=True)
class CommittedSnapshotMeta:
    """The immutable Git and ASGS identity attached to one snapshot."""

    asgs_version: str
    project_id: UUID
    workspace_id: UUID
    commit_id: str
    commit_short_id: str
    commit_subject: str
    branch: str


@dataclass(frozen=True)
class CommittedProjectSnapshot:
    """The parsed ASGS project state from one Git commit."""

    meta: CommittedSnapshotMeta
    project_name: str
    manifest: ProjectManifest
    registry: Registry
    records: RecordSet


@dataclass(frozen=True)
class ExactRootCommittedProjectSnapshot:
    """The parsed ASGS project state loaded from one exact committed project root."""

    project_root: Path
    commit_id: str
    branch: str
    manifest: ProjectManifest
    registry: Registry
    records: RecordSet


@dataclass(frozen=True)
class _CommittedProjectState:
    """The parsed committed manifest, registry, and records shared by both loaders."""

    manifest: ProjectManifest
    registry: Registry
    records: RecordSet


@dataclass(frozen=True)
class _SnapshotHeader:
    """The identity and registry parts streamed before any records."""

    meta: CommittedSnapshotMeta
    project_name: str
    manifest: ProjectManifest
    registry: Registry
    records_root: str


StreamEvent = tuple[Literal["header"], _SnapshotHeader] | tuple[Literal["record"], LoadedRecord]


@dataclass(frozen=True)
class _TreeEntry:
    """One raw Git tree entry after its wire format has been decoded."""

    mode: str
    object_type: str
    repo_path: str


GitRunner = Callable[..., bytes]


def _run_git(root: Path, *arguments: str) -> bytes:
    """Run one bounded Git command and return its un-decoded stdout bytes."""
    completed = subprocess.run(
        ["git", *arguments],
        cwd=root,
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=_GIT_TIMEOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if type(completed.stdout) is not bytes:
        raise TypeError("Git stdout must be bytes")
    return completed.stdout


def _snapshot_read_failure(root: Path, operation: str) -> AsgsError:
    return AsgsError(
        ErrorCode.GIT_SNAPSHOT_READ_FAILED,
        "Unable to read committed Git snapshot.",
        details={"root": str(root), "operation": operation},
    )


def _head_unavailable(root: Path) -> AsgsError:
    return AsgsError(
        ErrorCode.GIT_HEAD_UNAVAILABLE,
        "Git HEAD is unavailable.",
        details={"root": str(root)},
    )


def _head_changed(root: Path) -> AsgsError:
    return AsgsError(
        ErrorCode.GIT_HEAD_CHANGED,
        "Git HEAD changed while reading the committed snapshot.",
        details={"root": str(root)},
    )


def _committed_state_not_found(root: Path, repo_path: str) -> AsgsError:
    return AsgsError(
        ErrorCode.COMMITTED_ASGS_STATE_NOT_FOUND,
        "Committed ASGS state was not found.",
        details={"root": str(root), "repo_path": repo_path},
    )


def _invalid_record(repo_path: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Invalid ASGS record.",
        details={"record": repo_path},
    )


def _canonical_repo_path(repo_path: str) -> str:
    """Return only an already-canonical, portable repository-relative path."""
    if (
        type(repo_path) is not str
        or not repo_path
        or repo_path.startswith("/")
        or "\\" in repo_path
        or _WINDOWS_DRIVE.match(repo_path) is not None
    ):
        raise ValueError("repository path must be a portable relative path")
    parts = repo_path.split("/")
    if any(not part or part in {".", ".."} for part in parts):
        raise ValueError("repository path must already be canonical")
    return repo_path


def _canonical_state_root(state_root: str, *, allow_empty: bool) -> str:
    """Return a canonical state-root repo path, or ``""`` when it is the exact repo root."""
    if allow_empty and state_root == ".":
        return ""
    return _canonical_repo_path(state_root)


def _join_state_root(state_root: str, child: str) -> str:
    """Join a canonical state root with a fixed child without a leading ``./``."""
    return child if state_root == "" else f"{state_root}/{child}"


def _manifest_has_noncanonical_state_root(raw_manifest: bytes) -> bool:
    """Identify the V2-only path violation before the legacy manifest boundary masks it."""
    try:
        document = yaml.safe_load(raw_manifest.decode("utf-8"))
    except (UnicodeError, yaml.YAMLError):
        return False
    if not isinstance(document, Mapping) or "state_root" not in document:
        return False
    if type(document["state_root"]) is not str:
        return False
    try:
        _canonical_repo_path(document["state_root"])
    except (AttributeError, KeyError, TypeError, ValueError):
        return True
    return False


class CommittedProjectSnapshotLoader:
    """Build one ASGS read model exclusively from a captured Git commit."""

    def __init__(self, *, run_git: GitRunner = _run_git) -> None:
        self._run_git = run_git

    def load(self, workspace: Workspace) -> CommittedProjectSnapshot:
        """Read the committed manifest, registry, and active records for ``workspace``."""
        header: _SnapshotHeader | None = None
        records: dict[str, LoadedRecord] = {}
        for _kind, value in self.stream_snapshot(workspace):
            if isinstance(value, _SnapshotHeader):
                header = value
            else:
                records[value.record_id] = value
        if header is None:  # pragma: no cover - stream_snapshot yields a header first.
            raise RuntimeError("stream_snapshot must yield a header")
        return CommittedProjectSnapshot(
            meta=header.meta,
            project_name=header.project_name,
            manifest=header.manifest,
            registry=header.registry,
            records=RecordSet(records),
        )

    def stream_snapshot(self, workspace: Workspace) -> Iterator[StreamEvent]:
        """Yield the committed header then every record from one captured commit.

        Emits ``("header", _SnapshotHeader)`` once, then ``("record", LoadedRecord)``
        for each active record as its blob is read, so an SSE endpoint can relay
        items to the UI incrementally instead of waiting for the whole snapshot.
        """
        root = Path(workspace.root)
        facts = self._read_facts(root)
        manifest, registry, records_root = self._load_manifest_and_registry(root, facts.commit_id)
        if manifest.project_id != workspace.project_id:
            raise AsgsError(
                ErrorCode.INVALID_WORKSPACE,
                "Workspace manifest identity does not match its catalog entry.",
                details={
                    "catalog_project_id": str(workspace.project_id),
                    "manifest_project_id": str(manifest.project_id),
                    "workspace_id": str(workspace.workspace_id),
                },
            )
        yield (
            "header",
            _SnapshotHeader(
                meta=CommittedSnapshotMeta(
                    asgs_version=runtime_version(),
                    project_id=manifest.project_id,
                    workspace_id=workspace.workspace_id,
                    commit_id=facts.commit_id,
                    commit_short_id=facts.commit_id[:12],
                    commit_subject=facts.commit_subject,
                    branch=facts.branch,
                ),
                project_name=manifest.project_name,
                manifest=manifest,
                registry=registry,
                records_root=records_root,
            ),
        )
        for record in self._iter_records(root, facts.commit_id, records_root, registry):
            yield ("record", record)
        if self._read_head_and_branch(root, final=True) != (facts.commit_id, facts.branch):
            raise _head_changed(root)

    def load_exact_root(self, project_root: Path) -> ExactRootCommittedProjectSnapshot:
        """Read committed project state from one exact absolute repository root."""
        root = self._require_exact_root(project_root)
        facts = self._read_facts(root)
        state = self._load_project_state(root, facts.commit_id, allow_empty_state_root=True)
        if self._read_head_and_branch(root, final=True) != (facts.commit_id, facts.branch):
            raise _head_changed(root)
        return ExactRootCommittedProjectSnapshot(
            project_root=root,
            commit_id=facts.commit_id,
            branch=facts.branch,
            manifest=state.manifest,
            registry=state.registry,
            records=state.records,
        )

    def read_manifest(self, workspace: Workspace) -> ProjectManifest:
        """Read exactly one committed manifest for ``workspace`` without records.

        Used by the catalog overview to project the committed project name
        without paying for a full registry and records snapshot read.
        """
        root = Path(workspace.root)
        commit_id, _branch = self._read_head_and_branch(root)
        manifest_bytes, manifest_path = self._read_manifest_bytes(root, commit_id)
        return parse_project_manifest_bytes(manifest_bytes, repo_path=manifest_path)

    def _require_exact_root(self, project_root: Path) -> Path:
        if not isinstance(project_root, Path) or not project_root.is_absolute():
            raise AsgsError(
                ErrorCode.INVALID_PROJECT,
                "Exact project root must be an absolute path.",
                details={"root": str(project_root)},
            )
        resolved = project_root.resolve()
        top_level = self._git_text(resolved, "resolve_exact_root", "rev-parse", "--show-toplevel")
        if top_level and Path(top_level).resolve() != resolved:
            raise AsgsError(
                ErrorCode.INVALID_PROJECT,
                "Exact project root must be the repository top level.",
                details={"root": str(resolved), "top_level": top_level},
            )
        return resolved

    def _read_facts(self, root: Path) -> GitFacts:
        commit_id, branch = self._read_head_and_branch(root)
        subject = self._git_text(
            root, "read_commit_subject", "show", "-s", "--format=%s", commit_id
        )
        return GitFacts(commit_id=commit_id, branch=branch, commit_subject=subject)

    def _read_head_and_branch(self, root: Path, *, final: bool = False) -> tuple[str, str]:
        try:
            raw_commit_id = self._run_git(root, "rev-parse", "--verify", "HEAD^{commit}")
        except subprocess.CalledProcessError:
            if final:
                raise _head_changed(root) from None
            raise _head_unavailable(root) from None
        except (
            AttributeError,
            KeyError,
            OSError,
            RuntimeError,
            TypeError,
            UnicodeError,
            ValueError,
            subprocess.SubprocessError,
        ):
            raise _snapshot_read_failure(root, "read_head") from None
        if type(raw_commit_id) is not bytes:
            raise _snapshot_read_failure(root, "read_head")
        try:
            commit_id = raw_commit_id.decode("utf-8").removesuffix("\n")
        except UnicodeError:
            if final:
                raise _head_changed(root) from None
            raise _head_unavailable(root) from None
        if len(commit_id) not in {40, 64} or any(
            character not in "0123456789abcdef" for character in commit_id.lower()
        ):
            if final:
                raise _head_changed(root)
            raise _head_unavailable(root)
        branch = self._git_text(root, "read_branch", "branch", "--show-current") or _DETACHED
        return commit_id, branch

    def _load_manifest_and_registry(
        self, root: Path, commit_id: str, *, allow_empty_state_root: bool = False
    ) -> tuple[ProjectManifest, Registry, str]:
        """Read the committed manifest, registry, and records root path."""
        manifest_bytes, manifest_path = self._read_manifest_bytes(root, commit_id)
        try:
            manifest = parse_project_manifest_bytes(manifest_bytes, repo_path=manifest_path)
        except AsgsError:
            if _manifest_has_noncanonical_state_root(manifest_bytes):
                raise _snapshot_read_failure(root, "validate_state_root") from None
            raise
        assert_v2_engine_compatible(manifest.engine_version, runtime_version())
        try:
            state_root = _canonical_state_root(
                manifest.state_root, allow_empty=allow_empty_state_root
            )
        except (AttributeError, TypeError, ValueError):
            raise _snapshot_read_failure(root, "validate_state_root") from None
        registry_root = _join_state_root(state_root, "registry")
        records_root = _join_state_root(state_root, "records")
        registry = load_registry_bytes(
            self._read_blob(root, commit_id, f"{registry_root}/field-types.yaml"),
            self._read_blob(root, commit_id, f"{registry_root}/fields.yaml"),
            repo_registry_root=registry_root,
        )
        return manifest, registry, records_root

    def _load_project_state(
        self, root: Path, commit_id: str, *, allow_empty_state_root: bool = False
    ) -> _CommittedProjectState:
        """Parse the committed manifest, registry, and records from one captured commit."""
        manifest, registry, records_root = self._load_manifest_and_registry(
            root, commit_id, allow_empty_state_root=allow_empty_state_root
        )
        records = self._read_records(root, commit_id, records_root, registry)
        return _CommittedProjectState(manifest=manifest, registry=registry, records=records)

    def _read_manifest_bytes(self, root: Path, commit_id: str) -> tuple[bytes, str]:
        """Read the committed manifest, preferring the new layout then the legacy one."""
        for manifest_path in _MANIFEST_PATHS:
            self._validate_repo_path(root, manifest_path)
            entries = self._read_tree(root, commit_id, manifest_path, recursive=False)
            if not entries:
                continue
            if len(entries) != 1 or entries[0].repo_path != manifest_path:
                raise _snapshot_read_failure(root, "read_manifest_tree")
            self._require_regular_blob(root, entries[0], "read_manifest_tree")
            return self._read_blob_content(root, commit_id, manifest_path), manifest_path
        raise _committed_state_not_found(root, _MANIFEST_PATHS[0])

    def _read_blob(self, root: Path, commit_id: str, repo_path: str) -> bytes:
        self._validate_repo_path(root, repo_path)
        entries = self._read_tree(root, commit_id, repo_path, recursive=False)
        if not entries:
            raise _committed_state_not_found(root, repo_path)
        if len(entries) != 1 or entries[0].repo_path != repo_path:
            raise _snapshot_read_failure(root, "read_blob_tree")
        self._require_regular_blob(root, entries[0], "read_blob_tree")
        return self._read_blob_content(root, commit_id, repo_path)

    def _iter_records(
        self, root: Path, commit_id: str, records_root: str, registry: Registry
    ) -> Iterator[LoadedRecord]:
        """Yield each active committed record as its blob is read."""
        self._validate_repo_path(root, records_root)
        prefix = f"{records_root}/"
        seen: set[str] = set()
        for entry in self._read_tree(root, commit_id, records_root, recursive=True):
            if not entry.repo_path.startswith(prefix):
                raise _snapshot_read_failure(root, "list_records_tree")
            self._validate_repo_path(root, entry.repo_path)
            relative_parts = entry.repo_path.removeprefix(prefix).split("/")
            if "archive" in relative_parts or not entry.repo_path.endswith(".yaml"):
                continue
            self._require_regular_blob(root, entry, "list_records_tree")
            record = load_record_bytes(
                self._read_blob_content(root, commit_id, entry.repo_path),
                entry.repo_path,
                registry,
                enforce_disk_path=True,
            )
            if record.record_id in seen:
                raise _invalid_record(entry.repo_path)
            seen.add(record.record_id)
            yield record

    def _read_records(
        self, root: Path, commit_id: str, records_root: str, registry: Registry
    ) -> RecordSet:
        return RecordSet(
            {
                record.record_id: record
                for record in self._iter_records(root, commit_id, records_root, registry)
            }
        )

    def _read_tree(
        self, root: Path, commit_id: str, repo_path: str, *, recursive: bool
    ) -> tuple[_TreeEntry, ...]:
        arguments = ["ls-tree"]
        if recursive:
            arguments.append("-r")
        arguments.extend(("-z", commit_id, "--", repo_path))
        raw_entries = self._git_bytes(root, "list_tree", *arguments)
        return self._parse_tree(root, raw_entries)

    def _read_blob_content(self, root: Path, commit_id: str, repo_path: str) -> bytes:
        self._validate_repo_path(root, repo_path)
        return self._git_bytes(root, "read_blob", "show", f"{commit_id}:{repo_path}")

    def _git_text(self, root: Path, operation: str, *arguments: str) -> str:
        try:
            return self._git_bytes(root, operation, *arguments).decode("utf-8").removesuffix("\n")
        except UnicodeError:
            raise _snapshot_read_failure(root, operation) from None

    def _git_bytes(self, root: Path, operation: str, *arguments: str) -> bytes:
        try:
            output = self._run_git(root, *arguments)
            if type(output) is not bytes:
                raise TypeError("Git runner must return bytes")
            return output
        except (
            AttributeError,
            KeyError,
            OSError,
            RuntimeError,
            TypeError,
            UnicodeError,
            ValueError,
            subprocess.SubprocessError,
        ):
            raise _snapshot_read_failure(root, operation) from None

    def _parse_tree(self, root: Path, raw_entries: bytes) -> tuple[_TreeEntry, ...]:
        entries: list[_TreeEntry] = []
        try:
            for raw_entry in raw_entries.split(b"\0"):
                if not raw_entry:
                    continue
                raw_header, raw_path = raw_entry.split(b"\t", maxsplit=1)
                mode, object_type, object_id = raw_header.decode("ascii").split(" ")
                if len(object_id) not in {40, 64} or any(
                    character not in "0123456789abcdef" for character in object_id.lower()
                ):
                    raise ValueError("tree object ID is invalid")
                entries.append(_TreeEntry(mode, object_type, raw_path.decode("utf-8")))
        except (AttributeError, TypeError, UnicodeError, ValueError):
            raise _snapshot_read_failure(root, "parse_tree") from None
        return tuple(entries)

    def _validate_repo_path(self, root: Path, repo_path: str) -> None:
        try:
            _canonical_repo_path(repo_path)
        except (AttributeError, TypeError, ValueError):
            raise _snapshot_read_failure(root, "validate_repo_path") from None

    def _require_regular_blob(self, root: Path, entry: _TreeEntry, operation: str) -> None:
        if entry.object_type != "blob" or entry.mode not in _REGULAR_BLOB_MODES:
            raise _snapshot_read_failure(root, operation)


__all__ = [
    "CommittedProjectSnapshot",
    "CommittedProjectSnapshotLoader",
    "CommittedSnapshotMeta",
    "ExactRootCommittedProjectSnapshot",
    "GitFacts",
]
