#!/usr/bin/env python3
"""Pre-merge runtime-data guard: keep runtime bare files out of protected
branches and gate merges on finished-trajectory dumps.

Minimal ``pre-merge-commit`` hook.  It started as the ASGS todo/task boundary
revision guard (``docs/superpowers/plans/2026-08-16-todo-revision.md``
section 3 and task T4): todo content must never enter a protected branch as
bare files — the only carrier into Git is the ``Task.exec_traj`` field — and
a branch whose finished trajectory was not dumped must not be merged into a
protected branch.  The write-addressing plan task T2 generalized the bare-file
set into a single interception collection: the worktree-local runtime-policy
file (``branch_mode``) in both its legacy root (``**/.runtime.yaml``) and
relocated (``**/.asgs/runtime.yaml``) locations, plus the todo bare-file
patterns — all "runtime data that a multi-branch merge would overwrite" — as
one unified set, and a branch whose finished trajectory was not dumped must
not be merged into a protected branch.

Hook contract
-------------
Standard git hook: no arguments, no stdin (git does not pass refs on
stdin), cwd is the worktree top level.  Git invokes it after a merge has
been carried out and before the merge commit is created; a non-zero exit
aborts the merge.  Only a merge in progress triggers it — plain commits
between task items never run this hook, which is what makes the dump gate a
"before the merge, once" restriction.

Dual-mode bare-file check
-------------------------
When the merge target branch is protected (default ``dev``), any path in
the incoming diff (three-dot ``HEAD...<merge source>`` range, i.e.
merge-base..<source>; additions and modifications only) or in the staged
area (``git diff --cached``; additions and modifications only) that matches
one of the runtime bare-file patterns (the unified interception set):

* ``**/.runtime.yaml``
* ``**/.asgs/runtime.yaml``
* ``**/.agent-state/local/**``
* ``**/.agent-state/**/todos/**``
* ``**/todos/*.yaml``

is reported with the path list.  The default mode warns and lets the merge
continue (exit 0), telling the agent to exclude the paths; with
``ASGS_TODO_GUARD_STRICT=1`` the merge is rejected (exit 1) with a
``todo_content_blocked`` diagnostic.

Merge dump gate
---------------
For every merge source ref, the source branch's worktree is resolved via
``git worktree list --porcelain`` (the source commit matched against a
worktree HEAD).  The worktree's todo/finished deque document is read with a
minimal flat-YAML subset parser from two sources: the runtime manifest's
``todo`` section (``{state_root}/runtime.yaml``, canonical
``.asgs/runtime.yaml`` — the actively-written carrier after the runtime
relocation) and the legacy deque file (``{state_root}/local/todos/deque.yaml``);
when both exist the one with the newer ``revision`` wins, so the gate reads
exactly the newest deque state during and after the transition
(``state_root`` from the worktree's ``.asgs/config.yaml`` or legacy
``.asgs.yaml``, default ``.agent-state``).  When the deque is owned by the
source branch (``owner_branch``), has non-empty ``finished_ids``, and shows
``dump_state != dumped``, the merge is rejected with a
``finished_not_dumped`` diagnostic pointing at ``asgs_todo
todo_dump_finished``.  Sources without a matching local worktree (remote
merges, PRs) or without a deque cannot be verified and are skipped with a
note; the gitignore remains the structural line of defense for content, and
dump discipline is a workflow-layer rule.

The merge sources are read from the ``GITHEAD_<sha>`` environment variables
that git sets when running merge hooks (git removes ``.git/MERGE_HEAD``
before invoking ``pre-merge-commit`` on current git), falling back to the
``.git/MERGE_HEAD`` file when present (older git, or direct invocation).

Patterns are matched as path-segment runs (``**/`` = zero or more leading
segments, trailing ``**`` = content below), not with fnmatch or git
pathspec semantics — ``**`` behaves differently in each.  For octopus
merges the union across all merge sources is checked.

Boundaries
----------
* Only incoming additions/modifications are checked; deletions pass.
* History is never scanned: v1 ``todo`` records already committed as
  migration sources are untouched (self-hosted carve-out).
* ``.agent-state/local/`` is git-ignored, which normally keeps it out of
  every diff; this hook is the defense in depth that also covers escapes
  such as ``git add -f``.
* The dump gate is local-only: it reads the source worktree's deque state
  on disk (runtime manifest ``todo`` section and/or legacy deque file).
  Merges whose source has no local worktree or no deque skip the gate with
  a note instead of failing.

Configuration
-------------
Protected branches default to ``dev``; override with the environment
variable ``ASGS_TODO_GUARD_PROTECTED_BRANCHES`` (comma-separated names).
Strict mode: ``ASGS_TODO_GUARD_STRICT=1`` rejects instead of warning.

Installation
------------
Copy or symlink this file to ``.git/hooks/pre-merge-commit`` (or a hooks
directory registered via ``core.hooksPath``) and make it executable.  The
script is stdlib-only Python; on Windows it runs under Git-Bash (use the
worktree venv python if ``python3`` is not on the shell PATH).

Dependency notes
----------------
Phase 3B (repository-level hooks dispatcher) will absorb this guard as one
handler; until then this standalone script is the hook.  The flat YAML
subset parser is pinned by the hook tests against documents written by the
real ``LocalStore``.  Managed worktree ownership (Phase 4A/4B) can later
add per-worktree hints, and agent-exit auto-dump (Phase 5A/6A) can narrow
the cases where the merge gate fires.

Unexpected git failures fail closed: if the check cannot be completed the
merge is refused with a diagnostic.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_ENV_PROTECTED_BRANCHES = "ASGS_TODO_GUARD_PROTECTED_BRANCHES"
_ENV_STRICT = "ASGS_TODO_GUARD_STRICT"
_DEFAULT_PROTECTED_BRANCHES = ("dev",)
_BLOCK_DIAGNOSTIC = "todo_content_blocked"
_DUMP_DIAGNOSTIC = "finished_not_dumped"
_DEFAULT_STATE_ROOT = ".agent-state"
_RUNTIME_REL = "runtime.yaml"
_RUNTIME_FILE = ".runtime.yaml"
_DEQUE_REL = "local/todos/deque.yaml"

# Runtime-data bare-file patterns (single unified interception set).
# ``**/.runtime.yaml`` (the legacy root runtime-policy file) plus
# ``**/.asgs/runtime.yaml`` (its relocated home at ``{state_root}/runtime.yaml``,
# canonical ``.asgs``) plus the todo bare-file patterns (revision plan section
# 3.1 rule 6): all are "runtime data that a multi-branch merge would overwrite"
# and must never enter a protected branch.
_BARE_FILE_PATTERNS = (
    "**/.runtime.yaml",
    "**/.asgs/runtime.yaml",
    "**/.agent-state/local/**",
    "**/.agent-state/**/todos/**",
    "**/todos/*.yaml",
)


class _GuardFailure(Exception):
    """The guard could not complete its checks; the merge is refused."""


def _git(cwd: Path, *arguments: str) -> str:
    """Run git in the given directory and return stdout; raises on failure."""
    completed = subprocess.run(
        ["git", *arguments],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return completed.stdout


def _segments(path: str) -> list[str]:
    """Split a repo-relative path into segments with forward slashes."""
    return [part for part in path.replace("\\", "/").split("/") if part not in ("", ".", "..")]


def _matches_local_persistence(segments: list[str]) -> bool:
    """``**/.agent-state/local/**``: an ``.agent-state`` segment directly followed
    by ``local``, with at least one segment after it."""
    for index, segment in enumerate(segments):
        if (
            segment == ".agent-state"
            and index + 2 < len(segments)
            and segments[index + 1] == "local"
        ):
            return True
    return False


def _matches_agent_state_todos(segments: list[str]) -> bool:
    """``**/.agent-state/**/todos/**``: an ``.agent-state`` segment with a later
    ``todos`` segment that has at least one segment after it."""
    for index, segment in enumerate(segments):
        if segment != ".agent-state":
            continue
        for later in range(index + 1, len(segments) - 1):
            if segments[later] == "todos":
                return True
    return False


def _matches_todos_yaml(segments: list[str]) -> bool:
    """``**/todos/*.yaml``: a ``todos`` segment with a direct ``*.yaml`` child
    (``*`` requires at least one character)."""
    for index in range(len(segments) - 1):
        if segments[index] == "todos" and _is_yaml_name(segments[index + 1]):
            return True
    return False


def _is_yaml_name(name: str) -> bool:
    return len(name) > len(".yaml") and name.endswith(".yaml")


def _matches_runtime_yaml(segments: list[str]) -> bool:
    """``**/.runtime.yaml`` or ``**/.asgs/runtime.yaml``: the worktree-local
    runtime-policy file in its legacy root location or its relocated home under
    the canonical ``.asgs`` layout (``{state_root}/runtime.yaml``).  ``**`` =
    zero or more leading segments, so the root-level file matches both shapes."""
    if not segments:
        return False
    if segments[-1] == ".runtime.yaml":
        return True
    return segments[-2:] == [".asgs", "runtime.yaml"]


def matches_runtime_bare_file(path: str) -> bool:
    """True when a repo-relative path matches the unified runtime bare-file set
    (``**/.runtime.yaml`` / ``**/.asgs/runtime.yaml`` plus the todo bare-file
    patterns)."""
    segments = _segments(path)
    return (
        _matches_runtime_yaml(segments)
        or _matches_local_persistence(segments)
        or _matches_agent_state_todos(segments)
        or _matches_todos_yaml(segments)
    )


def matches_todo_bare_file(path: str) -> bool:
    """Backwards-compatible name for the unified runtime bare-file matcher.

    Retained so the existing hook-test contract keeps passing; new callers
    should use ``matches_runtime_bare_file``.
    """
    return matches_runtime_bare_file(path)


def _protected_branches() -> frozenset[str]:
    """Protected branch names from the environment, defaulting to ``dev``."""
    raw = os.environ.get(_ENV_PROTECTED_BRANCHES, "").strip()
    if not raw:
        return frozenset(_DEFAULT_PROTECTED_BRANCHES)
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


def _strict_mode() -> bool:
    """True when ``ASGS_TODO_GUARD_STRICT=1``: reject instead of warning."""
    return os.environ.get(_ENV_STRICT) == "1"


def _incoming_changed_paths(cwd: Path, ref: str) -> list[str]:
    """Additions/modifications the merge would bring in from one source ref
    (three-dot ``HEAD...ref`` = merge-base..ref range)."""
    output = _git(cwd, "diff", "--name-only", "--diff-filter=AM", f"HEAD...{ref}")
    return [line.strip() for line in output.splitlines() if line.strip()]


def _staged_changed_paths(cwd: Path) -> set[str]:
    """Additions/modifications staged in the index (``git diff --cached``)."""
    output = _git(cwd, "diff", "--cached", "--name-only", "--diff-filter=AM")
    return {line.strip() for line in output.splitlines() if line.strip()}


def _merge_source_refs(top: Path) -> list[str]:
    """The merge sources git would fold in: the ``GITHEAD_<sha>`` environment
    variables git sets for merge hooks (it removes ``.git/MERGE_HEAD`` before
    invoking ``pre-merge-commit``), falling back to the ``MERGE_HEAD`` file.

    The sha portion is case-folded: on Windows/MSYS the hook environment
    variable names arrive uppercased (``GITHEAD_8F1BB22E...``), while
    ``git worktree list --porcelain`` emits lowercase shas.
    """
    env_refs = sorted(
        name.removeprefix("GITHEAD_").lower() for name in os.environ if name.startswith("GITHEAD_")
    )
    if env_refs:
        return env_refs
    merge_head_rel = _git(top, "rev-parse", "--git-path", "MERGE_HEAD").strip()
    merge_head = Path(merge_head_rel)
    if not merge_head.is_absolute():
        merge_head = top / merge_head
    if not merge_head.exists():
        return []
    return [
        line.strip() for line in merge_head.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _parse_scalar(raw: str) -> object:
    """One scalar value from the flat YAML subset (nulls, booleans, integers,
    quoted strings, and plain scalars)."""
    text = raw.strip()
    if not text or text in ("null", "~"):
        return None
    if text in ("true", "false"):
        return text == "true"
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    if text.lstrip("-").isdigit():
        return int(text)
    return text


def _parse_flat_yaml(document: str) -> dict[str, object]:
    """Parse the flat YAML subset the hook reads (stdlib only).

    The ASGS ``LocalStore`` writes documents with
    ``yaml.safe_dump(..., sort_keys=True)``: top-level ``key: scalar``
    entries, ``key:`` followed by ``- item`` list lines, and ``key: []``
    empty lists.  Runtime.yaml v2 adds a one-level ``todo:`` subsection whose
    sub-keys follow the same scalar/list rules.  Anything else is out of scope
    and ignored; the hook tests pin this parser against real ``LocalStore``
    output.
    """
    data: dict[str, object] = {}
    section: dict[str, object] | None = None  # the ``todo`` subsection, when open
    list_key: str | None = None
    for raw_line in document.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip())
        if line.startswith("- "):
            if list_key is not None:
                items = (section if section is not None else data).get(list_key)
                if type(items) is list:
                    items.append(_parse_scalar(line[2:]))
            continue
        key, separator, rest = line.partition(":")
        if not separator:
            continue
        if indent == 0 and section is not None:
            data["todo"] = section
            section = None
            list_key = None
        value = rest.strip()
        target = section if section is not None else data
        if value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            target[key] = [] if not inner else [_parse_scalar(part) for part in inner.split(",")]
            list_key = None
        elif not value:
            if indent == 0 and key == "todo":
                section = {}
                list_key = None
            else:
                target[key] = []
                list_key = key
        else:
            target[key] = _parse_scalar(value)
            list_key = None
    if section is not None:
        data["todo"] = section
    return data


def _worktree_branches(top: Path) -> dict[str, tuple[Path, str]]:
    """Map worktree HEAD sha → (worktree path, branch name) from
    ``git worktree list --porcelain``; detached worktrees are skipped."""
    output = _git(top, "worktree", "list", "--porcelain")
    entries: dict[str, tuple[Path, str]] = {}
    path: Path | None = None
    head = ""
    branch: str | None = None
    for line in output.splitlines():
        if line.startswith("worktree "):
            if path is not None and head and branch:
                entries[head] = (path, branch)
            path = Path(line.removeprefix("worktree ").strip())
            head = ""
            branch = None
        elif line.startswith("HEAD "):
            head = line.removeprefix("HEAD ").strip()
        elif line.startswith("branch "):
            branch = line.removeprefix("branch ").strip()
    if path is not None and head and branch:
        entries[head] = (path, branch)
    return entries


def _source_state_root(source_path: Path) -> str:
    """The worktree's ``state_root`` from its manifest, defaulting when absent.

    Probes the new ``.asgs/config.yaml`` layout first, then the legacy root
    ``.asgs.yaml`` (layout PRD §8.3 dual-read), reading only the ``state_root``
    scalar.  An unreadable manifest falls back to the default, so the guard
    stays usable for legacy worktrees.
    """
    for manifest_rel in (Path(".asgs") / "config.yaml", ".asgs.yaml"):
        manifest_path = source_path / manifest_rel
        if not manifest_path.is_file():
            continue
        try:
            manifest = _parse_flat_yaml(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            manifest = {}
        candidate = manifest.get("state_root")
        if type(candidate) is str and candidate:
            return candidate
    return _DEFAULT_STATE_ROOT


def _runtime_document(source_path: Path, state_root: str) -> dict[str, object] | None:
    """The runtime manifest of a source worktree, or None when absent.

    ``{state_root}/runtime.yaml`` is the primary location (canonical
    ``.asgs/runtime.yaml``); the legacy root ``.runtime.yaml`` is the transition
    fallback.  An unreadable runtime file raises ``_GuardFailure`` (fail
    closed).
    """
    for runtime_rel in (Path(state_root) / _RUNTIME_REL, _RUNTIME_FILE):
        runtime_path = source_path / runtime_rel
        if not runtime_path.is_file():
            continue
        try:
            return _parse_flat_yaml(runtime_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError) as exc:
            raise _GuardFailure(
                f"cannot read the source runtime manifest {runtime_path}: {exc}"
            ) from exc
    return None


def _deque_document(source_path: Path, state_root: str) -> dict[str, object] | None:
    """The legacy deque document of a source worktree, or None when absent.

    ``{state_root}/local/todos/deque.yaml``.  An unreadable deque raises
    ``_GuardFailure`` (fail closed).
    """
    deque_path = source_path / state_root / _DEQUE_REL
    if not deque_path.is_file():
        return None
    try:
        return _parse_flat_yaml(deque_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        raise _GuardFailure(f"cannot read the source deque {deque_path}: {exc}") from exc


def _todo_revision(document: dict[str, object]) -> int:
    """The deque document revision; a missing revision reads as the fresh state."""
    revision = document.get("revision")
    if type(revision) is int:
        return revision
    return 1


def _source_todo_document(source_path: Path) -> dict[str, object] | None:
    """The deque document of a source worktree, or None when absent.

    Reads the runtime manifest's ``todo`` section and the legacy deque file;
    when both are present the one with the newer ``revision`` wins (the runtime
    section is the actively-written carrier after the relocation, but a legacy
    deque that outlives the migration keeps winning until the runtime revision
    catches up).  This keeps the ``finished_not_dumped`` gate exactly equivalent
    for pre- and post-migration worktrees.
    """
    state_root = _source_state_root(source_path)
    runtime_document = _runtime_document(source_path, state_root)
    runtime_todo = runtime_document.get("todo") if runtime_document is not None else None
    if type(runtime_todo) is not dict:
        runtime_todo = None
    deque_document = _deque_document(source_path, state_root)
    if runtime_todo is None and deque_document is None:
        return None
    if deque_document is None:
        return runtime_todo
    if runtime_todo is None:
        return deque_document
    if _todo_revision(runtime_todo) >= _todo_revision(deque_document):
        return runtime_todo
    return deque_document


def _dump_gate_violation(top: Path, refs: list[str]) -> tuple[str | None, list[str]]:
    """Return (diagnostic or None, notes) for the merge dump gate.

    Every merge source that resolves to a local worktree must show its
    finished trajectory dumped before the merge may proceed.  Sources
    without a matching worktree (remote merges, PRs) or without a deque
    document cannot be verified and produce a skip note instead.
    """
    worktree_by_head = _worktree_branches(top)
    notes: list[str] = []
    for ref in refs:
        matched = worktree_by_head.get(ref)
        if matched is None:
            notes.append(
                f"merge source {ref[:12]} has no matching local worktree; "
                "dump gate skipped (remote/PR merges cannot be verified here)"
            )
            continue
        source_path, source_branch = matched
        source_branch_name = source_branch.removeprefix("refs/heads/")
        deque = _source_todo_document(source_path)
        if deque is None:
            notes.append(
                f"source worktree '{source_branch_name}' has no local todo deque; dump gate skipped"
            )
            continue
        if deque.get("owner_branch") != source_branch_name:
            # The deque belongs to another branch entity: per-branch
            # granularity, not this merge's trajectory.
            continue
        finished = deque.get("finished_ids")
        if type(finished) is not list or not finished:
            continue
        if deque.get("dump_state") != "dumped":
            return (
                f"{_DUMP_DIAGNOSTIC}: branch '{source_branch_name}' has "
                "finished todo items that were not dumped as task exec_traj; "
                "dump the trajectory first (asgs_todo todo_dump_finished) "
                "before merging",
                notes,
            )
    return None, notes


def _guard(cwd: Path) -> int:
    """Run the guard from the worktree root; returns the hook exit code."""
    top = Path(_git(cwd, "rev-parse", "--show-toplevel").strip())

    try:
        branch_ref = _git(top, "symbolic-ref", "--quiet", "HEAD").strip()
    except subprocess.CalledProcessError:
        branch_ref = ""
    if not branch_ref:  # detached HEAD: no branch to protect
        print("pre-merge-todo-guard: detached HEAD; nothing to protect")
        return 0
    branch = branch_ref.removeprefix("refs/heads/")

    protected = _protected_branches()
    if branch not in protected:
        print(
            f"pre-merge-todo-guard: target branch '{branch}' is not protected "
            f"(protected: {', '.join(sorted(protected))}); skipping"
        )
        return 0

    refs = _merge_source_refs(top)
    if not refs:
        print("pre-merge-todo-guard: no merge in progress; skipping")
        return 0

    # Bare-file check: three-dot incoming diff plus the staged area (escapes
    # such as `git add -f`).  Default mode warns and lets the merge continue;
    # strict mode rejects.
    changed = sorted({path for ref in refs for path in _incoming_changed_paths(top, ref)})
    changed.extend(sorted(_staged_changed_paths(top)))
    blocked = [path for path in sorted(set(changed)) if matches_runtime_bare_file(path)]
    if blocked:
        print(
            f"pre-merge-todo-guard: warning: merging into protected branch "
            f"'{branch}' would bring runtime bare files (runtime policy "
            "manifests or todo queue data) into the repository; blocked paths:",
            file=sys.stderr,
        )
        for path in blocked:
            print(f"  - {path}", file=sys.stderr)
        print(
            "Runtime data enters the repository only as committed artifacts "
            "(the Task exec_traj field for todos). Exclude these paths before "
            "continuing ('git restore --staged' to unstage, or fix the merge "
            "source); the merge is not blocked in warning mode. Set "
            "ASGS_TODO_GUARD_STRICT=1 to reject.",
            file=sys.stderr,
        )
        if _strict_mode():
            print(
                f"{_BLOCK_DIAGNOSTIC}: merging into protected branch '{branch}' "
                "would bring runtime bare files (runtime policy manifests or "
                "todo queue data) into the repository; blocked paths:",
                file=sys.stderr,
            )
            for path in blocked:
                print(f"  - {path}", file=sys.stderr)
            print(
                "Runtime data enters the repository only as committed "
                "artifacts; the local store and the runtime policy manifests "
                "are git-ignored and this guard covers escapes such as 'git "
                "add -f'. Patterns: "
                f"{', '.join(_BARE_FILE_PATTERNS)}. Carve-out: historical v1 "
                "todo records and deletions are not affected.",
                file=sys.stderr,
            )
            return 1

    # Merge dump gate: finished items must be dumped before the merge.
    diagnostic, notes = _dump_gate_violation(top, refs)
    for note in notes:
        print(f"pre-merge-todo-guard: {note}")
    if diagnostic is not None:
        print(f"pre-merge-todo-guard: {diagnostic}", file=sys.stderr)
        return 1

    print(
        f"pre-merge-todo-guard: incoming diff ({len(changed)} path(s)) "
        "contains no runtime bare files; dump gate passed"
    )
    return 0


def main() -> int:
    try:
        return _guard(Path.cwd())
    except subprocess.CalledProcessError as exc:
        # Fail closed: the check could not be completed, so refuse the merge.
        detail = (exc.stderr or "").strip() or f"git command failed: {exc.cmd}"
        print(
            "pre-merge-todo-guard: cannot complete the todo checks; "
            f"merge refused (fail closed): {detail}",
            file=sys.stderr,
        )
        return 1
    except _GuardFailure as exc:
        print(
            "pre-merge-todo-guard: cannot complete the todo checks; "
            f"merge refused (fail closed): {exc}",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
