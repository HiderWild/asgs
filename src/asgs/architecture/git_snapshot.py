"""Read the optional architecture assets from one captured Git commit.

The loader reuses ``CommittedProjectSnapshotLoader`` for Git execution, HEAD
capture and path safety, but reads only the optional asset directories and
never the core manifest, registry or records: a missing asset directory is
``present=false`` and a corrupted asset document is an architecture-side
error that can never fail a core committed snapshot.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from asgs.architecture.codec import (
    ArchitectureAssetError,
    load_architecture_guide_bytes,
    load_architecture_links_bytes,
)
from asgs.architecture.models import ArchitectureGuide, ArchitectureLinkSet
from asgs.errors import AsgsError, ErrorCode
from asgs.visualization.git_snapshot import (
    CommittedProjectSnapshotLoader,
    GitRunner,
    _TreeEntry,
    _canonical_repo_path,
    _run_git,
)

_DEFAULT_ASSETS_ROOT = ".agent-state/assets"
_GUIDES_DIR = "architecture"
_LINKS_DIR = "architecture-links"


class ArchitectureAssetLoadError(ValueError):
    """A snapshot-level failure while reading committed architecture assets."""

    def __init__(self, reason: str, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.details = details
        self.args = (reason, message, details)

    def __str__(self) -> str:
        return self.message


@dataclass(frozen=True)
class CommittedGuide:
    """One parsed guide and the committed repository path it was read from."""

    guide: ArchitectureGuide
    repo_path: str


@dataclass(frozen=True)
class CommittedLinkSet:
    """One parsed Git link set and the committed repository path it was read from."""

    links: ArchitectureLinkSet
    repo_path: str


@dataclass(frozen=True)
class CommittedArchitectureSnapshot:
    """The optional architecture assets read from one captured Git commit."""

    present: bool
    snapshot_commit: str
    guides: tuple[CommittedGuide, ...]
    git_links: tuple[CommittedLinkSet, ...]
    errors: tuple[ArchitectureAssetError, ...]


class CommittedArchitectureAssetLoader(CommittedProjectSnapshotLoader):
    """Build one architecture read model exclusively from a captured Git commit."""

    def __init__(
        self, *, assets_root: str = _DEFAULT_ASSETS_ROOT, run_git: GitRunner = _run_git
    ) -> None:
        super().__init__(run_git=run_git)
        try:
            self._assets_root = _canonical_repo_path(assets_root)
        except (AttributeError, TypeError, ValueError):
            raise ArchitectureAssetLoadError(
                "invalid_assets_root",
                "assets root must be a canonical repository-relative path",
            ) from None

    def load_assets(self, root: Path | str) -> CommittedArchitectureSnapshot:
        """Read the committed guides and link sets for the repository at ``root``.

        The initial HEAD is captured before any blob read and re-read after
        every blob; any change (new commit, detach or branch switch) raises
        ``ArchitectureAssetLoadError`` with reason ``head_changed`` so a
        snapshot is never assembled from two different commits.
        """
        root_path = Path(root)
        try:
            commit_id, branch = self._read_head_and_branch(root_path)
            guide_entries = self._read_tree(
                root_path, commit_id, self._guides_dir(), recursive=True
            )
            link_entries = self._read_tree(root_path, commit_id, self._links_dir(), recursive=True)
            guides, guide_errors = self._load_guides(root_path, commit_id, guide_entries)
            links, link_errors = self._load_links(root_path, commit_id, link_entries)
            if self._read_head_and_branch(root_path, final=True) != (commit_id, branch):
                raise ArchitectureAssetLoadError(
                    "head_changed",
                    "Git HEAD changed while reading committed architecture assets.",
                    details={"root": str(root_path)},
                )
        except AsgsError as error:
            raise self._translate_error(error) from None
        return CommittedArchitectureSnapshot(
            present=bool(guide_entries or link_entries),
            snapshot_commit=commit_id,
            guides=guides,
            git_links=links,
            errors=guide_errors + link_errors,
        )

    def _guides_dir(self) -> str:
        return f"{self._assets_root}/{_GUIDES_DIR}"

    def _links_dir(self) -> str:
        return f"{self._assets_root}/{_LINKS_DIR}"

    def _load_guides(
        self, root: Path, commit_id: str, entries: tuple[_TreeEntry, ...]
    ) -> tuple[tuple[CommittedGuide, ...], tuple[ArchitectureAssetError, ...]]:
        prefix = f"{self._guides_dir()}/"
        guides: list[CommittedGuide] = []
        errors: list[ArchitectureAssetError] = []
        for entry in self._iter_asset_entries(root, entries, prefix):
            try:
                guide = load_architecture_guide_bytes(
                    self._read_blob_content(root, commit_id, entry.repo_path),
                    entry.repo_path,
                )
            except ArchitectureAssetError as error:
                errors.append(error)
            else:
                guides.append(CommittedGuide(guide=guide, repo_path=entry.repo_path))
        return tuple(guides), tuple(errors)

    def _load_links(
        self, root: Path, commit_id: str, entries: tuple[_TreeEntry, ...]
    ) -> tuple[tuple[CommittedLinkSet, ...], tuple[ArchitectureAssetError, ...]]:
        prefix = f"{self._links_dir()}/"
        links: list[CommittedLinkSet] = []
        errors: list[ArchitectureAssetError] = []
        for entry in self._iter_asset_entries(root, entries, prefix):
            try:
                link_set = load_architecture_links_bytes(
                    self._read_blob_content(root, commit_id, entry.repo_path),
                    entry.repo_path,
                )
            except ArchitectureAssetError as error:
                errors.append(error)
            else:
                links.append(CommittedLinkSet(links=link_set, repo_path=entry.repo_path))
        return tuple(links), tuple(errors)

    def _iter_asset_entries(
        self, root: Path, entries: tuple[_TreeEntry, ...], prefix: str
    ) -> Iterator[_TreeEntry]:
        """Yield only regular ``.yaml`` asset blobs inside ``prefix``."""
        for entry in entries:
            if not entry.repo_path.startswith(prefix):
                raise self._asset_failure(root, "list_assets_tree")
            self._validate_repo_path(root, entry.repo_path)
            if not entry.repo_path.endswith(".yaml"):
                continue
            self._require_regular_blob(root, entry, "list_assets_tree")
            yield entry

    def _asset_failure(self, root: Path, operation: str) -> AsgsError:
        return AsgsError(
            ErrorCode.GIT_SNAPSHOT_READ_FAILED,
            "Unable to read committed architecture assets.",
            details={"root": str(root), "operation": operation},
        )

    def _translate_error(self, error: AsgsError) -> ArchitectureAssetLoadError:
        if error.code is ErrorCode.GIT_HEAD_CHANGED:
            reason = "head_changed"
        elif error.code is ErrorCode.GIT_HEAD_UNAVAILABLE:
            reason = "head_unavailable"
        else:
            reason = "snapshot_read_failed"
        return ArchitectureAssetLoadError(reason, str(error), details=error.details)


__all__ = [
    "ArchitectureAssetLoadError",
    "CommittedArchitectureAssetLoader",
    "CommittedArchitectureSnapshot",
    "CommittedGuide",
    "CommittedLinkSet",
]
