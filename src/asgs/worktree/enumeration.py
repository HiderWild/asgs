"""Enumerate every worktree of one repository from ``git worktree list --porcelain``.

``parse_porcelain`` is a pure function over the raw porcelain bytes and is
fully unit-testable without git; ``WorktreeEnumerator`` adds one bounded
git subprocess and hands its stdout to the parser.  Parsing is isolated per
porcelain block: a malformed record becomes a probe with only ``error`` set
and never fails the rest of the list (the per-item error isolation shape
of ``VisualizationServiceV2.repositories``).

Probes are read-only observations: prunable entries whose directories no
longer exist are still listed (path taken from porcelain), nothing is
pruned, and nothing is filtered out.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import subprocess

from asgs.visualization.git_snapshot import GitRunner, _run_git, _snapshot_read_failure

_WORKTREE_PREFIX = "worktree "
_HEAD_PREFIX = "HEAD "
_BRANCH_PREFIX = "branch refs/heads/"
_LOCKED_PREFIX = "locked "
_PRUNABLE_PREFIX = "prunable "
_ZEROS_40 = "0" * 40
_ZEROS_64 = "0" * 64
_SHA_HEX = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


@dataclass(frozen=True)
class WorktreeProbe:
    """One parsed porcelain record; a failed record carries only ``error``."""

    path: Path | None = None  # worktree root, absolute (from porcelain)
    head_commit_id: str | None = None  # None when unborn or not read
    unborn: bool = False  # HEAD line is all zeros
    detached: bool = False
    branch: str | None = None  # branch line without the ``refs/heads/`` prefix
    locked: bool = False
    locked_reason: str | None = None  # bare ``locked`` line -> None
    prunable: bool = False
    prunable_reason: str | None = None
    error: str | None = None  # block-level parse failure reason


def _parse_block(text: str) -> WorktreeProbe:
    """Parse one porcelain block (blank-line separated record) or raise ValueError."""
    lines = text.splitlines()
    if not lines or not lines[0].startswith(_WORKTREE_PREFIX):
        raise ValueError("block does not start with a worktree path line")
    path_text = lines[0][len(_WORKTREE_PREFIX) :]
    if not path_text:
        raise ValueError("worktree path line is empty")
    path = Path(path_text)
    head_commit_id: str | None = None
    unborn = False
    detached = False
    branch: str | None = None
    locked = False
    locked_reason: str | None = None
    prunable = False
    prunable_reason: str | None = None
    for line in lines[1:]:
        if line == "detached":
            detached = True
        elif line == "locked":
            locked = True
            locked_reason = None
        elif line.startswith(_LOCKED_PREFIX):
            locked = True
            locked_reason = line[len(_LOCKED_PREFIX) :]
        elif line == "prunable":
            prunable = True
            prunable_reason = None
        elif line.startswith(_PRUNABLE_PREFIX):
            prunable = True
            prunable_reason = line[len(_PRUNABLE_PREFIX) :]
        elif line.startswith(_HEAD_PREFIX):
            sha = line[len(_HEAD_PREFIX) :]
            if sha in {_ZEROS_40, _ZEROS_64}:
                unborn = True
            elif _SHA_HEX.fullmatch(sha) is not None:
                head_commit_id = sha
            else:
                raise ValueError(f"malformed HEAD sha: {sha!r}")
        elif line.startswith(_BRANCH_PREFIX):
            name = line[len(_BRANCH_PREFIX) :]
            if not name:
                raise ValueError("branch line without a name")
            branch = name
        else:
            raise ValueError(f"unexpected porcelain field: {line!r}")
    if head_commit_id is None and not unborn:
        raise ValueError("block is missing a HEAD line")
    return WorktreeProbe(
        path=path,
        head_commit_id=head_commit_id,
        unborn=unborn,
        detached=detached,
        branch=branch,
        locked=locked,
        locked_reason=locked_reason,
        prunable=prunable,
        prunable_reason=prunable_reason,
    )


def parse_porcelain(raw: bytes) -> tuple[WorktreeProbe, ...]:
    """Parse ``git worktree list --porcelain`` bytes into one probe per block.

    Blocks are blank-line separated.  Each block is parsed independently:
    a block that is not valid UTF-8 or that fails ``_parse_block`` becomes
    a probe with only ``error`` set, and the remaining blocks are
    unaffected.  Empty input yields no probes.
    """
    probes: list[WorktreeProbe] = []
    for block in raw.split(b"\n\n"):
        if not block.strip():
            continue
        try:
            probes.append(_parse_block(block.decode("utf-8")))
        except (UnicodeDecodeError, ValueError) as error:
            probes.append(WorktreeProbe(error=str(error)))
    return tuple(probes)


class WorktreeEnumerator:
    """Run ``git worktree list --porcelain`` once and parse its output."""

    def __init__(self, *, run_git: GitRunner = _run_git) -> None:
        self._run_git = run_git

    def enumerate(self, root: Path) -> tuple[WorktreeProbe, ...]:
        """List every worktree of the repository at ``root``.

        The git subprocess itself failing (timeout, not a repository) raises
        ``AsgsError(GIT_SNAPSHOT_READ_FAILED, operation="list_worktrees")``
        with the same semantics as the committed snapshot loader; per-record
        parse failures are isolated into the probe's ``error`` field.
        """
        try:
            output = self._run_git(root, "worktree", "list", "--porcelain")
            if type(output) is not bytes:
                raise TypeError("Git runner must return bytes")
        except (
            OSError,
            TypeError,
            subprocess.SubprocessError,
        ):
            raise _snapshot_read_failure(root, "list_worktrees") from None
        return parse_porcelain(output)


__all__ = ["WorktreeEnumerator", "WorktreeProbe", "parse_porcelain"]
