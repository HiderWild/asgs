"""Repository path layout, atomic file IO, and Git checks for architecture assets.

The fixed path functions map one validated guide or subject identity onto the
``assets/`` layout inside the ASGS state root:

* ``assets/architecture/<guide-id>.yaml`` is the active guide document;
* ``assets/architecture-archive/<guide-id>.yaml`` is an archived guide;
* ``assets/architecture-links/<subject-kind>/<subject-id>.yaml`` holds the Git
  soft attachments of one non-Todo subject.

Todo attachments never enter this layout: they are routed to the Phase 2
local store by ``asgs.architecture.todo_links``.  All working-tree writes go
through ``atomic_write_asset`` so a torn write can only leave a same-directory
temporary file, which readers ignore because they always read the exact target
path.  ``verify_source_commit`` is the service-level Git check that a declared
source commit resolves to a commit with a readable tree in the current repo.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unicodedata
from typing import Final

from asgs.architecture.models import GIT_SUBJECT_KINDS
from asgs.errors import AsgsError, ErrorCode
from asgs.paths import normalize_repo_path
from asgs.project import ProjectContext

_GIT_TIMEOUT: Final = 15.0
_GUIDES_DIR: Final = "assets/architecture"
_ARCHIVE_DIR: Final = "assets/architecture-archive"
_LINKS_DIR: Final = "assets/architecture-links"


class UnresolvableSourceCommitError(AsgsError):
    """A declared source commit is not a commit with a readable tree here."""

    def __init__(self, root: Path, source_commit: str) -> None:
        super().__init__(
            ErrorCode.INVALID_RECORD,
            "Source commit is not resolvable as a commit in the current repository.",
            details={"root": str(root), "source_commit": source_commit},
        )
        self.args = (root, source_commit)


def _validated_id(value: object, field: str) -> str:
    """Return one identity that is safe to embed as a single path segment."""
    if type(value) is not str or not value:
        raise ValueError(f"{field} must be a non-empty string")
    if "/" in value or "\\" in value or "\x00" in value:
        raise ValueError(f"{field} must not contain path separators")
    return value


def _state_root_prefix(state_root: str) -> str:
    """Return the normalized state-root prefix, or ``""`` for the exact repo root."""
    if state_root == ".":
        return ""
    return normalize_repo_path(state_root)


def _asset_repo_path(state_root: str, directory: str, *segments: str) -> str:
    return "/".join(part for part in (_state_root_prefix(state_root), directory, *segments) if part)


def architecture_guide_repo_path(state_root: str, guide_id: str) -> str:
    """Return the repository-relative path of one active guide document."""
    guide = _validated_id(guide_id, "guide id")
    return _asset_repo_path(state_root, _GUIDES_DIR, f"{guide}.yaml")


def architecture_archive_repo_path(state_root: str, guide_id: str) -> str:
    """Return the repository-relative path of one archived guide document."""
    guide = _validated_id(guide_id, "guide id")
    return _asset_repo_path(state_root, _ARCHIVE_DIR, f"{guide}.yaml")


def architecture_link_repo_path(state_root: str, subject_kind: str, subject_id: str) -> str:
    """Return the repository-relative Git link-set path of one subject.

    ``Todo`` is a local-only subject kind and is rejected here: it must use the
    Phase 2 local adapter instead of a Git links file.
    """
    kind = _validated_id(subject_kind, "subject kind")
    if kind not in GIT_SUBJECT_KINDS:
        raise ValueError(
            f"Git link subject kind must be one of {sorted(GIT_SUBJECT_KINDS)}; "
            "Todo attachments must use the local adapter"
        )
    subject = _validated_id(subject_id, "subject id")
    return _asset_repo_path(state_root, _LINKS_DIR, kind, f"{subject}.yaml")


def guide_file_path(context: ProjectContext, guide_id: str) -> Path:
    """Resolve one active guide document to a working-tree file path."""
    state_root = context.state_root.relative_to(context.root).as_posix()
    return context.root / Path(architecture_guide_repo_path(state_root, guide_id))


def archive_file_path(context: ProjectContext, guide_id: str) -> Path:
    """Resolve one archived guide document to a working-tree file path."""
    state_root = context.state_root.relative_to(context.root).as_posix()
    return context.root / Path(architecture_archive_repo_path(state_root, guide_id))


def links_file_path(context: ProjectContext, subject_kind: str, subject_id: str) -> Path:
    """Resolve one Git link set to a working-tree file path."""
    state_root = context.state_root.relative_to(context.root).as_posix()
    return context.root / Path(architecture_link_repo_path(state_root, subject_kind, subject_id))


def guide_dir_path(context: ProjectContext) -> Path:
    """Resolve the active guide directory, used for listing and collision scans."""
    state_root = context.state_root.relative_to(context.root).as_posix()
    return context.root / Path(normalize_repo_path(state_root)) / _GUIDES_DIR


def archive_dir_path(context: ProjectContext) -> Path:
    """Resolve the archive directory, used for collision scans."""
    state_root = context.state_root.relative_to(context.root).as_posix()
    return context.root / Path(normalize_repo_path(state_root)) / _ARCHIVE_DIR


def id_collision_key(guide_id: str) -> str:
    """Return the cross-platform identity key that makes two ids equivalent.

    Two ids collide when their NFC-normalized, casefolded forms are equal,
    matching the Windows filesystem equivalence the model already guards.
    """
    return unicodedata.normalize("NFC", guide_id).casefold()


def atomic_write_asset(target: Path, payload: bytes) -> None:
    """Atomically replace ``target`` with ``payload`` via a same-directory temp file.

    The temporary file is created beside the target, flushed and fsynced before
    ``os.replace``, and removed again if the replace fails.  A reader that only
    opens the exact target path therefore never observes a torn document.
    """
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            delete=False,
            prefix=f".{target.name}.",
            suffix=".tmp",
        ) as handle:
            temporary = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass


def verify_source_commit(root: Path, source_commit: str) -> None:
    """Require ``source_commit`` to resolve to a commit with a readable tree.

    ``rev-parse`` peels the declared hash to a commit object (so tags and
    shortened references still resolve, while blobs and trees do not), and
    ``ls-tree`` reads that commit's tree, so a commit whose tree cannot be
    read is rejected too.
    """
    try:
        _run_git(root, "rev-parse", "--verify", "--quiet", f"{source_commit}^{{commit}}")
        _run_git(root, "ls-tree", source_commit)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise UnresolvableSourceCommitError(root, source_commit) from None


def _run_git(root: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", *arguments],
        cwd=root,
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=_GIT_TIMEOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


__all__ = [
    "UnresolvableSourceCommitError",
    "archive_dir_path",
    "archive_file_path",
    "architecture_archive_repo_path",
    "architecture_guide_repo_path",
    "architecture_link_repo_path",
    "atomic_write_asset",
    "guide_dir_path",
    "guide_file_path",
    "id_collision_key",
    "links_file_path",
    "verify_source_commit",
]
