"""``git worktree list --porcelain`` enumeration contracts (Plan C T1).

The enumerator is the read-only L0 identification layer of the
cross-worktree plan: porcelain parsing is a pure function, the git
subprocess wrapper reuses the committed-snapshot runner, and every
status boundary (detached, locked with/without reason, prunable,
unborn HEAD, non-ASCII paths, worktrees outside the repository,
multiple flags per block) is asserted against real temporary
repositories built under ``tmp_path``.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from asgs.errors import AsgsError, ErrorCode
from asgs.worktree.enumeration import WorktreeEnumerator, WorktreeProbe, parse_porcelain


def _git(root: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=root,
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="strict",
        text=True,
    )
    return completed.stdout


def _init_repo(root: Path) -> None:
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "tests@example.invalid")
    _git(root, "config", "user.name", "ASGS tests")
    (root / "tracked.txt").write_text("content\n", encoding="utf-8", newline="")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "fixture commit")


def _add_worktree(root: Path, path: Path, *arguments: str) -> None:
    _git(root, "worktree", "add", "-q", *arguments, str(path))


def _probe_for(probes: tuple[WorktreeProbe, ...], path: Path) -> WorktreeProbe:
    resolved = path.resolve()
    for probe in probes:
        if probe.path == resolved:
            return probe
    raise AssertionError(f"no probe for {resolved}: {probes}")


def _is_sha_hex(value: str | None) -> bool:
    return value is not None and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def test_main_and_linked_branch_worktrees(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_repo(root)
    linked = tmp_path / "linked"
    _add_worktree(root, linked, "-b", "feature/one")

    probes = WorktreeEnumerator().enumerate(root)

    assert len(probes) == 2
    main = _probe_for(probes, root)
    branch = _probe_for(probes, linked)
    assert main.branch == "main"
    assert branch.branch == "feature/one"
    for probe in probes:
        assert probe.path is not None and probe.path.is_absolute()
        assert _is_sha_hex(probe.head_commit_id)
        assert probe.unborn is False
        assert probe.detached is False
        assert probe.locked is False
        assert probe.prunable is False
        assert probe.error is None


def test_detached_worktree(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_repo(root)
    detached = tmp_path / "detached"
    _add_worktree(root, detached, "--detach")

    probe = _probe_for(WorktreeEnumerator().enumerate(root), detached)

    assert probe.detached is True
    assert probe.branch is None
    assert _is_sha_hex(probe.head_commit_id)
    assert probe.error is None


def test_locked_with_reason(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_repo(root)
    linked = tmp_path / "linked"
    _add_worktree(root, linked, "-b", "feature/one")
    _git(root, "worktree", "lock", "--reason", "hold for review", str(linked))

    probe = _probe_for(WorktreeEnumerator().enumerate(root), linked)

    assert probe.locked is True
    assert probe.locked_reason == "hold for review"
    assert probe.error is None


def test_locked_without_reason(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_repo(root)
    linked = tmp_path / "linked"
    _add_worktree(root, linked, "-b", "feature/one")
    _git(root, "worktree", "lock", str(linked))

    probe = _probe_for(WorktreeEnumerator().enumerate(root), linked)

    assert probe.locked is True
    assert probe.locked_reason is None
    assert probe.error is None


def test_prunable_entry_marked_not_removed(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_repo(root)
    linked = tmp_path / "linked"
    _add_worktree(root, linked, "-b", "feature/one")
    shutil.rmtree(linked)

    probe = _probe_for(WorktreeEnumerator().enumerate(root), linked)

    assert probe.prunable is True
    assert probe.prunable_reason is not None
    assert "non-existent" in probe.prunable_reason
    assert probe.path == linked.resolve()  # path still taken from porcelain
    assert probe.error is None


def test_detached_and_prunable_coexist_in_one_block(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_repo(root)
    detached = tmp_path / "detached"
    _add_worktree(root, detached, "--detach")
    shutil.rmtree(detached)

    probe = _probe_for(WorktreeEnumerator().enumerate(root), detached)

    assert probe.detached is True
    assert probe.prunable is True
    assert probe.branch is None
    assert probe.error is None


def test_unborn_head_repository(tmp_path: Path) -> None:
    root = tmp_path / "unborn"
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "unborn")

    probes = WorktreeEnumerator().enumerate(root)

    assert len(probes) == 1
    probe = probes[0]
    assert probe.unborn is True
    assert probe.head_commit_id is None
    assert probe.branch == "unborn"
    assert probe.detached is False
    assert probe.error is None


def test_non_ascii_path_and_branch(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_repo(root)
    non_ascii = tmp_path / "wt-中文"
    _add_worktree(root, non_ascii, "-b", "feat/中文-测试")

    probe = _probe_for(WorktreeEnumerator().enumerate(root), non_ascii)

    assert probe.path == non_ascii.resolve()
    assert probe.branch == "feat/中文-测试"
    assert probe.error is None


def test_worktree_outside_repository_directory(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _init_repo(root)
    outside = tmp_path / "elsewhere" / "outside"
    _add_worktree(root, outside, "-b", "outside-branch")

    probe = _probe_for(WorktreeEnumerator().enumerate(root), outside)

    assert probe.path == outside.resolve()
    assert probe.branch == "outside-branch"
    assert probe.error is None


def test_parse_porcelain_isolates_block_missing_head(tmp_path: Path) -> None:
    raw = (
        b"worktree C:/repo\n"
        b"HEAD 1111111111111111111111111111111111111111\n"
        b"branch refs/heads/main\n"
        b"\n"
        b"worktree C:/broken\n"
        b"branch refs/heads/broken\n"
        b"\n"
        b"worktree C:/ok\n"
        b"HEAD 2222222222222222222222222222222222222222\n"
        b"detached\n"
    )

    probes = parse_porcelain(raw)

    assert len(probes) == 3
    assert probes[0].error is None
    assert probes[0].path == Path("C:/repo")
    assert probes[1].error is not None
    assert probes[1].path is None
    assert probes[1].head_commit_id is None
    assert "HEAD" in probes[1].error
    assert probes[2].error is None
    assert probes[2].path == Path("C:/ok")
    assert probes[2].detached is True


def test_parse_porcelain_isolates_invalid_sha(tmp_path: Path) -> None:
    raw = (
        b"worktree C:/bad-sha\n"
        b"HEAD not-a-sha\n"
        b"\n"
        b"worktree C:/good\n"
        b"HEAD 3333333333333333333333333333333333333333\n"
        b"branch refs/heads/ok\n"
    )

    probes = parse_porcelain(raw)

    assert probes[0].error is not None
    assert probes[0].head_commit_id is None
    assert probes[0].path is None
    assert probes[1].error is None
    assert probes[1].branch == "ok"


def test_parse_porcelain_rejects_block_without_worktree_line() -> None:
    raw = b"HEAD 4444444444444444444444444444444444444444\nbranch refs/heads/main\n"

    probe = parse_porcelain(raw)[0]

    assert probe.error is not None
    assert probe.path is None


def test_parse_porcelain_rejects_unknown_field() -> None:
    raw = (
        b"worktree C:/unknown\n"
        b"HEAD 5555555555555555555555555555555555555555\n"
        b"branch refs/heads/main\n"
        b"bogus-field value\n"
    )

    probe = parse_porcelain(raw)[0]

    assert probe.error is not None
    assert probe.path is None


def test_parse_porcelain_all_zero_head_is_unborn() -> None:
    raw = (
        b"worktree C:/fresh\n"
        b"HEAD 0000000000000000000000000000000000000000\n"
        b"branch refs/heads/main\n"
    )

    probe = parse_porcelain(raw)[0]

    assert probe.unborn is True
    assert probe.head_commit_id is None
    assert probe.branch == "main"
    assert probe.error is None


def test_parse_porcelain_multiple_flags_in_one_block() -> None:
    raw = (
        b"worktree C:/multi\n"
        b"HEAD 6666666666666666666666666666666666666666\n"
        b"detached\n"
        b"locked hold\n"
        b"prunable gitdir file points to non-existent location\n"
    )

    probe = parse_porcelain(raw)[0]

    assert probe.detached is True
    assert probe.locked is True
    assert probe.locked_reason == "hold"
    assert probe.prunable is True
    assert "non-existent" in (probe.prunable_reason or "")
    assert probe.error is None


def test_parse_porcelain_empty_and_blank_only_input() -> None:
    assert parse_porcelain(b"") == ()
    assert parse_porcelain(b"\n\n\n") == ()


def test_parse_porcelain_is_deterministic() -> None:
    raw = (
        b"worktree C:/repo\n"
        b"HEAD 7777777777777777777777777777777777777777\n"
        b"branch refs/heads/main\n"
        b"\n"
        b"worktree C:/det\n"
        b"HEAD 8888888888888888888888888888888888888888\n"
        b"detached\n"
        b"locked\n"
    )

    assert parse_porcelain(raw) == parse_porcelain(raw)


def test_enumerate_outside_repository_raises(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    with pytest.raises(AsgsError) as captured:
        WorktreeEnumerator().enumerate(plain)

    assert captured.value.code == ErrorCode.GIT_SNAPSHOT_READ_FAILED
    assert captured.value.details == {"root": str(plain), "operation": "list_worktrees"}


def test_enumerate_wraps_git_subprocess_failure(tmp_path: Path) -> None:
    def failing_git(_root: Path, *_arguments: str) -> bytes:
        raise subprocess.CalledProcessError(128, ["git", "worktree", "list"])

    with pytest.raises(AsgsError) as captured:
        WorktreeEnumerator(run_git=failing_git).enumerate(tmp_path)

    assert captured.value.code == ErrorCode.GIT_SNAPSHOT_READ_FAILED
    assert captured.value.details == {"root": str(tmp_path), "operation": "list_worktrees"}
