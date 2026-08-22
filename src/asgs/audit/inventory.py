"""Stable, read-only Git inventory collection for adoption audits."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import MappingProxyType

from asgs.audit.models import AdoptionFile, LineEnding
from asgs.errors import AsgsError, ErrorCode
from asgs.paths import normalize_repo_path, resolve_repo_path
from asgs.project import ProjectContext


@dataclass(frozen=True)
class InventorySnapshot:
    """Internal immutable pairing of public metadata and the bytes it describes."""

    files: tuple[AdoptionFile, ...]
    contents: Mapping[str, bytes]

    def __post_init__(self) -> None:
        object.__setattr__(self, "contents", MappingProxyType(dict(self.contents)))


def _git_error(operation: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_REPO_PATH,
        "Unable to inspect Git repository for adoption audit.",
        details={"operation": operation},
    )


def _run_git(context: ProjectContext, arguments: tuple[str, ...], operation: str) -> bytes:
    try:
        completed = subprocess.run(
            ["git", *arguments],
            cwd=context.root,
            check=False,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        raise _git_error(operation) from None
    if completed.returncode != 0:
        raise _git_error(operation)
    return completed.stdout


def git_head(context: ProjectContext) -> str:
    """Return a verified hexadecimal HEAD or a stable domain error."""
    raw = _run_git(context, ("rev-parse", "--verify", "HEAD"), "git_head")
    try:
        head = raw.decode("ascii", errors="strict").strip()
    except UnicodeError:
        raise _git_error("git_head_encoding") from None
    if len(head) not in {40, 64} or any(
        character not in "0123456789abcdefABCDEF" for character in head
    ):
        raise _git_error("git_head_format")
    return head


def git_tree_digest(context: ProjectContext) -> str:
    """Return the verified tree digest of the current HEAD commit."""
    raw = _run_git(context, ("rev-parse", "--verify", "HEAD^{tree}"), "git_tree_digest")
    try:
        tree_digest = raw.decode("ascii", errors="strict").strip()
    except UnicodeError:
        raise _git_error("git_tree_digest_encoding") from None
    if len(tree_digest) not in {40, 64} or any(
        character not in "0123456789abcdefABCDEF" for character in tree_digest
    ):
        raise _git_error("git_tree_digest_format")
    return tree_digest


def _classify_line_ending(raw: bytes) -> LineEnding:
    """Classify text bytes; newline-free UTF-8 is canonical ``lf`` text."""
    if b"\x00" in raw:
        return "binary"
    try:
        raw.decode("utf-8", errors="strict")
    except UnicodeError:
        return "binary"
    crlf_count = raw.count(b"\r\n")
    lf_count = raw.count(b"\n") - crlf_count
    lone_cr_count = raw.count(b"\r") - crlf_count
    if lone_cr_count or (crlf_count and lf_count):
        return "mixed"
    if crlf_count:
        return "crlf"
    return "lf"


def _windows_final_handle_path(file_descriptor: int) -> Path:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    get_final_path = kernel32.GetFinalPathNameByHandleW
    get_final_path.argtypes = (
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    )
    get_final_path.restype = wintypes.DWORD
    buffer_size = 32_768
    buffer = ctypes.create_unicode_buffer(buffer_size)
    length = get_final_path(msvcrt.get_osfhandle(file_descriptor), buffer, buffer_size, 0)
    if length == 0 or length >= buffer_size:
        raise OSError("unable to resolve the opened file handle")
    final_path = buffer.value
    if final_path.startswith("\\\\?\\UNC\\"):
        final_path = f"\\\\{final_path[8:]}"
    elif final_path.startswith("\\\\?\\"):
        final_path = final_path[4:]
    return Path(final_path)


def _open_windows_file(root: Path, normalized: str) -> int:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
    file_descriptor = os.open(root / normalized, flags)
    try:
        final_path = _windows_final_handle_path(file_descriptor)
        final_path.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        os.close(file_descriptor)
        raise
    return file_descriptor


def _open_posix_file(root: Path, normalized: str) -> int:
    no_follow = getattr(os, "O_NOFOLLOW", None)
    directory = getattr(os, "O_DIRECTORY", None)
    if no_follow is None or directory is None:
        raise OSError("safe descriptor-relative open is unavailable")
    parts = PurePosixPath(normalized).parts
    if not parts:
        raise OSError("tracked file path is empty")
    directory_descriptor = os.open(root, os.O_RDONLY | directory | no_follow)
    try:
        for part in parts[:-1]:
            child_descriptor = os.open(
                part,
                os.O_RDONLY | directory | no_follow,
                dir_fd=directory_descriptor,
            )
            os.close(directory_descriptor)
            directory_descriptor = child_descriptor
        return os.open(parts[-1], os.O_RDONLY | no_follow, dir_fd=directory_descriptor)
    finally:
        os.close(directory_descriptor)


def _open_verified_file(context: ProjectContext, normalized: str) -> int:
    try:
        resolved_root = context.root.resolve()
        resolve_repo_path(resolved_root, normalized)
        if os.name == "nt":
            return _open_windows_file(resolved_root, normalized)
        return _open_posix_file(resolved_root, normalized)
    except (AsgsError, OSError, RuntimeError, ValueError):
        raise _git_error("inventory_handle_escape") from None


def _read_verified_file(context: ProjectContext, normalized: str) -> tuple[bytes, os.stat_result]:
    file_descriptor = _open_verified_file(context, normalized)
    try:
        before = os.fstat(file_descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise _git_error("inventory_handle_escape")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(file_descriptor, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        after = os.fstat(file_descriptor)
    except AsgsError:
        raise
    except OSError:
        raise _git_error("inventory_read") from None
    finally:
        os.close(file_descriptor)
    raw = b"".join(chunks)
    identity_before = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    identity_after = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
    if identity_before != identity_after or len(raw) != after.st_size:
        raise _git_error("inventory_changed_during_read")
    return raw, after


def _read_tracked_file(context: ProjectContext, repo_path: str) -> tuple[AdoptionFile, bytes]:
    normalized = normalize_repo_path(repo_path)
    state_prefix = normalize_repo_path(context.manifest.state_root)
    if normalized != state_prefix and not normalized.startswith(f"{state_prefix}/"):
        raise _git_error("git_ls_files_scope")
    raw, after = _read_verified_file(context, normalized)
    return (
        AdoptionFile(
            path=normalized,
            sha256=hashlib.sha256(raw).hexdigest(),
            bytes=len(raw),
            mtime_ns=after.st_mtime_ns,
            line_ending=_classify_line_ending(raw),
        ),
        raw,
    )


def snapshot_tracked_state(context: ProjectContext) -> InventorySnapshot:
    """Snapshot tracked state metadata and bytes through one fail-closed read path."""
    state_root = normalize_repo_path(context.manifest.state_root)
    raw = _run_git(
        context,
        ("--literal-pathspecs", "ls-files", "-z", "--", state_root),
        "git_ls_files",
    )
    raw_paths = raw.split(b"\x00")
    if raw_paths and raw_paths[-1] == b"":
        raw_paths.pop()
    try:
        paths = [path.decode("utf-8", errors="strict") for path in raw_paths]
    except UnicodeError:
        raise _git_error("git_ls_files_encoding") from None
    if any(not path for path in paths):
        raise _git_error("git_ls_files_format")
    normalized = sorted(normalize_repo_path(path) for path in paths)
    if len(normalized) != len(set(normalized)):
        raise _git_error("git_ls_files_duplicate")
    readings = tuple(_read_tracked_file(context, path) for path in normalized)
    return InventorySnapshot(
        files=tuple(file for file, _ in readings),
        contents={file.path: raw_bytes for file, raw_bytes in readings},
    )


def tracked_state_inventory(context: ProjectContext) -> tuple[AdoptionFile, ...]:
    """Return stable-sorted metadata for tracked files below the configured state root."""
    return snapshot_tracked_state(context).files
