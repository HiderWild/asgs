"""Read-only git snapshot probes underneath ``test_fix_analyze``.

Task 1 of the TestFixer full-loop plan: the probes observe the repository
without writing a single byte (fixture repos aside).  They feed the eight
analyze steps — tree-path normalization, unique case matching,
staged/worktree rename detection, bounded history archaeology, history
scope (shallow / sparse / submodules / LFS / remotes) and exact-blob
history membership — plus the bound-value recomputation that ``test_fix_apply``
re-checks before applying a proposal.

Every command runs through subprocess git (``CREATE_NO_WINDOW``, cwd =
project root), mirroring ``audit/inventory.py``.  Windows case handling
trusts ``git ls-files`` output as authoritative: NTFS cannot hold
``A.py``/``a.py`` in one directory, so the file system is never consulted.
Fingerprints hash sorted input only, so equal state always yields equal
digests.  Any git failure raises a stable ``AsgsError`` — a probe failure is
an analysis failure, never a silent fallback.  History queries are bounded
(``--max-count`` cap plus 30s timeout); hitting either bound marks the
finding ``bounded`` so the analyzer never claims "never implemented".
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext
from asgs.transactions.hashing import semantic_hash

_GIT_TIMEOUT = 30.0
_HISTORY_LIMIT = 500
_HEX_SHA = "0123456789abcdef"


@dataclass(frozen=True)
class IndexEntry:
    """One ``git ls-files -s`` row: repo-relative path with git separators."""

    path: str
    mode: str
    blob_digest: str


@dataclass(frozen=True)
class HistoryFinding:
    """Bounded result of following one path through history."""

    found: bool
    old_paths: tuple[str, ...]  # names the file had before renames
    deleted_at: str | None  # newest deletion commit (renames are not deletions)
    renamed_to: tuple[str, ...]  # rename targets still present in the index
    exact_blob_at: tuple[str, ...]  # commits where the input name had content
    bounded: bool  # the query touched its commit cap or 30s timeout


@dataclass(frozen=True)
class HistoryScope:
    """Completeness of the repository's history (scope gates)."""

    shallow: bool
    sparse: bool
    submodules_uninitialized: bool
    lfs_objects_missing: bool
    remote_refs_present: bool


def _git_error(operation: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_REPO_PATH,
        "Unable to read Git snapshot for test fixing.",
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
            timeout=_GIT_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise _git_error(f"{operation}_timeout") from None
    except OSError:
        raise _git_error(operation) from None
    if completed.returncode != 0:
        raise _git_error(operation)
    return completed.stdout


def _run_git_boolean(context: ProjectContext, arguments: tuple[str, ...], operation: str) -> bool:
    """Run a probe whose exit status 0/1 maps to True/False; anything else fails."""
    try:
        completed = subprocess.run(
            ["git", *arguments],
            cwd=context.root,
            check=False,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=False,
            timeout=_GIT_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise _git_error(f"{operation}_timeout") from None
    except OSError:
        raise _git_error(operation) from None
    if completed.returncode == 0:
        return True
    if completed.returncode == 1:
        return False
    raise _git_error(operation)


def _decode(raw: bytes, operation: str) -> str:
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeError:
        raise _git_error(f"{operation}_encoding") from None


def _normalize_path(path: str) -> str:
    """Tree form: backslashes to slashes, leading ``./`` segments removed."""
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _parse_index_records(text: str, operation: str) -> tuple[IndexEntry, ...]:
    entries: list[IndexEntry] = []
    for record in text.split("\0"):
        if not record:
            continue
        fields, separator, path = record.partition("\t")
        if not separator:
            raise _git_error(f"{operation}_format")
        try:
            mode, blob_digest, _stage = fields.split(" ", 2)
        except ValueError:
            raise _git_error(f"{operation}_format") from None
        entries.append(IndexEntry(path=path, mode=mode, blob_digest=blob_digest))
    return tuple(sorted(entries, key=lambda entry: entry.path))


def index_entries(context: ProjectContext) -> tuple[IndexEntry, ...]:
    """Every index row via ``git ls-files -s -z``, sorted by path."""
    raw = _run_git(context, ("ls-files", "-s", "-z"), "index_entries")
    return _parse_index_records(_decode(raw, "index_entries"), "index_entries")


def index_digest(context: ProjectContext) -> str:
    """Semantic hash of the sorted index rows — the index tree fingerprint."""
    raw = _run_git(context, ("ls-files", "-s"), "index_digest")
    lines = sorted(line for line in _decode(raw, "index_digest").split("\n") if line)
    return semantic_hash(lines)


def worktree_fingerprint(context: ProjectContext) -> str:
    """Semantic hash of the sorted porcelain-v1 entries, untracked included."""
    raw = _run_git(context, ("status", "--porcelain=v1", "-z"), "worktree_fingerprint")
    entries = sorted(entry for entry in _decode(raw, "worktree_fingerprint").split("\0") if entry)
    return semantic_hash(entries)


def normalize_to_tree(context: ProjectContext, path: str) -> str | None:
    """Step 1: the tree-form path if it exists in the index, else None."""
    normalized = _normalize_path(path)
    if not normalized:
        return None
    if normalized in {entry.path for entry in index_entries(context)}:
        return normalized
    return None


def case_unique_match(context: ProjectContext, path: str) -> tuple[str, ...]:
    """Step 2: index paths that casefold-equal ``path`` but differ in case.

    ``git ls-files`` output is authoritative — the file system is not
    consulted, so a POSIX-style ``Tests/``/``tests/`` pair stays visible
    (ambiguous) even on NTFS checkouts.
    """
    normalized = _normalize_path(path)
    if not normalized:
        return ()
    folded = normalized.casefold()
    return tuple(
        entry.path
        for entry in index_entries(context)
        if entry.path.casefold() == folded and entry.path != normalized
    )


def _rename_targets(text: str, path: str) -> tuple[str, ...]:
    """Destinations of rename rows whose source is ``path`` (NUL format)."""
    tokens = [token for token in text.split("\0") if token]
    targets: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.startswith("R"):
            if index + 2 < len(tokens):
                source, destination = tokens[index + 1], tokens[index + 2]
                if source == path:
                    targets.append(destination)
            index += 3
        else:
            index += 2  # status letter plus path
    return tuple(targets)


def _untracked_rename_targets(context: ProjectContext, path: str) -> tuple[str, ...]:
    """Read-only worktree-leg of rename detection.

    ``git diff`` cannot see a pure unstaged rename: the new file is
    untracked and therefore absent from every diff.  The only read-only
    signal is an untracked file whose would-be index blob equals the index
    blob of the missing path, so each untracked file is hashed with
    ``--path`` to apply the same attribute-driven normalization git would.
    """
    raw = _run_git(context, ("ls-files", "-s", "-z", "--", path), "staged_rename_blob")
    record = raw.split(b"\0", 1)[0] if raw else b""
    if not record:
        return ()
    fields = _decode(record, "staged_rename_blob").partition("\t")[0]
    try:
        _, blob_digest, _stage = fields.split(" ", 2)
    except ValueError:
        raise _git_error("staged_rename_blob_format") from None
    raw_others = _run_git(
        context, ("ls-files", "--others", "--exclude-standard", "-z"), "staged_rename_others"
    )
    others = [other for other in _decode(raw_others, "staged_rename_others").split("\0") if other]
    targets: list[str] = []
    for other in others:
        raw_hash = _run_git(
            context, ("hash-object", f"--path={other}", "--", other), "staged_rename_hash"
        )
        if _decode(raw_hash, "staged_rename_hash").strip() == blob_digest:
            targets.append(other)
    return tuple(targets)


def staged_rename(context: ProjectContext, path: str) -> tuple[str, ...]:
    """Step 4: rename targets of ``path`` visible in index or worktree."""
    normalized = _normalize_path(path)
    if not normalized:
        return ()
    targets: list[str] = []
    for arguments, operation in (
        (("diff", "--cached", "--find-renames", "--name-status", "-z"), "staged_rename_cached"),
        (("diff", "--find-renames", "--name-status", "-z"), "staged_rename_worktree"),
    ):
        raw = _run_git(context, arguments, operation)
        targets.extend(_rename_targets(_decode(raw, operation), normalized))
    targets.extend(_untracked_rename_targets(context, normalized))
    return tuple(sorted(set(targets)))


def _parse_log_blocks(text: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """``git log --format=%H --name-status`` into (sha, status rows) blocks.

    Blocks are ``sha``, blank line, status rows each ending with one
    newline, then the next sha directly — so parsing is line-based: a line
    that is exactly a 40-hex sha opens a new block.
    """
    blocks: list[tuple[str, tuple[str, ...]]] = []
    current_sha: str | None = None
    entries: list[str] = []
    for line in text.split("\n"):
        if len(line) == 40 and all(character in _HEX_SHA for character in line):
            if current_sha is not None:
                blocks.append((current_sha, tuple(entries)))
            current_sha = line
            entries = []
        elif current_sha is not None and line.strip():
            entries.append(line)
    if current_sha is not None:
        blocks.append((current_sha, tuple(entries)))
    return tuple(blocks)


def _rename_rows(blocks: tuple[tuple[str, tuple[str, ...]], ...]) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for _, entries in blocks:
        for line in entries:
            parts = line.split("\t")
            if parts and parts[0].startswith("R") and len(parts) >= 3:
                rows.append((parts[1], parts[2]))
    return rows


def _history_blocks(
    context: ProjectContext, arguments: tuple[str, ...], operation: str
) -> tuple[tuple[tuple[str, tuple[str, ...]], ...], bool]:
    """One bounded history query: blocks plus whether the bound was touched."""
    try:
        completed = subprocess.run(
            ["git", *arguments],
            cwd=context.root,
            check=False,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=False,
            timeout=_GIT_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return (), True
    except OSError:
        raise _git_error(operation) from None
    if completed.returncode != 0:
        raise _git_error(operation)
    try:
        text = completed.stdout.decode("utf-8", errors="strict")
    except UnicodeError:
        raise _git_error(f"{operation}_encoding") from None
    blocks = _parse_log_blocks(text)
    return blocks, len(blocks) > _HISTORY_LIMIT


def history_archaeology(context: ProjectContext, path: str) -> HistoryFinding:
    """Step 5: follow ``path`` through history, bounded.

    ``--follow`` only traces backward from the name it is given, so a
    rename-away shows up as a deletion there.  A second bounded query
    (``--diff-filter=R``, no follow) recovers the actual rename targets;
    those commits are then excluded from ``deleted_at`` — a rename is not a
    deletion.
    """
    normalized = _normalize_path(path)
    if not normalized:
        return HistoryFinding(False, (), None, (), (), False)
    limit = _HISTORY_LIMIT + 1
    follow, follow_bounded = _history_blocks(
        context,
        (
            "log",
            "--all",
            "--follow",
            "--diff-filter=ADRM",
            "--name-status",
            "--format=%H",
            f"--max-count={limit}",
            "--",
            normalized,
        ),
        "history_follow",
    )
    # Path-scoped --diff-filter=R suppresses rename rows (the pathspec
    # matches only one side), so renames are listed repo-wide and filtered
    # here; unrelated rows never join the chain below.
    renames, rename_bounded = _history_blocks(
        context,
        (
            "log",
            "--all",
            "--diff-filter=R",
            "--name-status",
            "--format=%H",
            f"--max-count={limit}",
        ),
        "history_renames",
    )
    bounded = follow_bounded or rename_bounded
    found = bool(follow) or bool(renames)

    rows = _rename_rows(follow) + _rename_rows(renames)
    chain = {normalized}
    while True:
        extended = set(chain)
        for source, destination in rows:
            if destination in chain:
                extended.add(source)
        if extended == chain:
            break
        chain = extended
    old_paths = tuple(sorted(chain - {normalized}))

    targets = {destination for source, destination in rows if source == normalized}
    if targets:
        index_paths = {entry.path for entry in index_entries(context)}
        targets = {target for target in targets if target in index_paths}
    renamed_to = tuple(sorted(targets))

    renamed_away = {
        sha
        for sha, entries in renames
        if any(source == normalized for source, _destination in _rename_rows(((sha, entries),)))
    }
    deleted_at: str | None = None
    for sha, entries in follow:
        if sha in renamed_away or deleted_at is not None:
            continue
        for line in entries:
            if line.split("\t", 1)[0] == "D":
                deleted_at = sha
                break

    exact_blob_at = tuple(
        sha for sha, entries in follow if any(normalized in line.split("\t") for line in entries)
    )
    return HistoryFinding(found, old_paths, deleted_at, renamed_to, exact_blob_at, bounded)


def _sparse_checkout(context: ProjectContext) -> bool:
    try:
        completed = subprocess.run(
            ["git", "config", "--get", "core.sparseCheckout"],
            cwd=context.root,
            check=False,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=False,
            timeout=_GIT_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise _git_error("history_scope_sparse_timeout") from None
    except OSError:
        raise _git_error("history_scope_sparse") from None
    if completed.returncode not in (0, 1):
        raise _git_error("history_scope_sparse")
    if (
        completed.returncode == 0
        and _decode(completed.stdout, "history_scope_sparse").strip().lower() == "true"
    ):
        return True
    raw = _run_git(
        context, ("rev-parse", "--git-path", "info/sparse-checkout"), "history_scope_sparse_path"
    )
    sparse_path = Path(_decode(raw, "history_scope_sparse_path").strip())
    if not sparse_path.is_absolute():
        sparse_path = context.root / sparse_path
    return sparse_path.is_file()


def _submodules_uninitialized(context: ProjectContext) -> bool:
    raw = _run_git(context, ("submodule", "status"), "history_scope_submodules")
    text = _decode(raw, "history_scope_submodules")
    return any(line.strip().startswith("-") for line in text.split("\n"))


def _lfs_objects_missing(context: ProjectContext) -> bool:
    if not _lfs_declared(context):
        return False
    if _lfs_pointer_present(context):
        return True
    return not _run_git_boolean(context, ("lfs", "version"), "lfs_availability")


def _lfs_declared(context: ProjectContext) -> bool:
    attribute_paths = [
        entry.path for entry in index_entries(context) if entry.path.endswith(".gitattributes")
    ]
    for attribute_path in attribute_paths:
        raw = _run_git(context, ("show", f":{attribute_path}"), "lfs_attributes_show")
        text = _decode(raw, "lfs_attributes_show")
        if any("filter=lfs" in line for line in text.splitlines()):
            return True
    return False


def _lfs_pointer_present(context: ProjectContext) -> bool:
    return _run_git_boolean(
        context,
        ("grep", "-l", "-e", "^version https://git-lfs.github.com/spec/v1"),
        "lfs_pointer_grep",
    )


def history_scope(context: ProjectContext) -> HistoryScope:
    """Completeness gates: shallow / sparse / submodules / LFS / remotes."""
    shallow_raw = _decode(
        _run_git(context, ("rev-parse", "--is-shallow-repository"), "history_scope_shallow"),
        "history_scope_shallow",
    )
    remotes_raw = _run_git(context, ("for-each-ref", "refs/remotes"), "history_scope_remotes")
    return HistoryScope(
        shallow=shallow_raw.strip() == "true",
        sparse=_sparse_checkout(context),
        submodules_uninitialized=_submodules_uninitialized(context),
        lfs_objects_missing=_lfs_objects_missing(context),
        remote_refs_present=bool(remotes_raw.strip()),
    )


def blob_exists_in_history(context: ProjectContext, path: str, blob: str) -> bool:
    """Whether the exact blob ever existed under ``path`` in any history."""
    normalized = _normalize_path(path)
    if not normalized or not blob:
        return False
    raw = _run_git(
        context, ("rev-list", "--all", "--objects", "--", normalized), "blob_exists_in_history"
    )
    for line in _decode(raw, "blob_exists_in_history").splitlines():
        sha, separator, _rest = line.partition(" ")
        if separator and sha == blob:
            return True
    return False


__all__ = [
    "HistoryFinding",
    "HistoryScope",
    "IndexEntry",
    "blob_exists_in_history",
    "case_unique_match",
    "history_archaeology",
    "history_scope",
    "index_digest",
    "index_entries",
    "normalize_to_tree",
    "staged_rename",
    "worktree_fingerprint",
]
