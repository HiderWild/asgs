"""Repository membership and open-time path safety contracts (gateway T2).

Covers the three-step membership build (fixed-root project id, common-dir
equality, porcelain enumeration with per-entry recheck), the exclusion set
(git directories, literal ``.git`` entries, nested repository boundaries
such as submodules, state root in write mode), realpath bounds against
symlink/junction escape, the post-open TOCTOU recheck, member-set expiry
semantics (fail-closed on growth, fail-open on removal) and the repository
layout matrix (main, linked, submodule, bare + worktree).  Real repositories
are built under ``tmp_path``; every test is self-cleaning.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Callable
from uuid import UUID, uuid4

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.file_gateway.membership import MemberSet, build_member_set, validate_and_open
from asgs.project import ProjectContext, load_project_context
from asgs.workspaces import WorkspaceCatalog
from tests.conftest import PROJECT_MANIFEST

_PROJECT_A = UUID(PROJECT_MANIFEST["project_id"])


def _rp(path: Path) -> Path:
    """Canonicalize like the gateway does: realpath, symlinks/junctions followed."""
    return Path(os.path.realpath(path))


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


def _write_manifest(root: Path, *, project_id: UUID, state_root: str = ".agent-state") -> None:
    manifest = {**PROJECT_MANIFEST, "project_id": str(project_id), "state_root": state_root}
    (root / ".asgs.yaml").write_text(yaml.safe_dump(manifest, sort_keys=True), encoding="utf-8")


def _make_repo(
    root: Path, *, project_id: UUID = _PROJECT_A, state_root: str = ".agent-state"
) -> Path:
    """Create a committed ASGS repository (manifest + state root + one file)."""
    root.mkdir()
    _write_manifest(root, project_id=project_id, state_root=state_root)
    (root / state_root).mkdir()
    (root / "a.txt").write_text("alpha\n", encoding="utf-8", newline="")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "tests@example.invalid")
    _git(root, "config", "user.name", "ASGS tests")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "fixture")
    return root


def _make_plain_repo(root: Path) -> Path:
    """Create a committed plain (non-ASGS) git repository."""
    root.mkdir()
    (root / "s.txt").write_text("sub\n", encoding="utf-8", newline="")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "tests@example.invalid")
    _git(root, "config", "user.name", "ASGS tests")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "fixture")
    return root


def _add_linked(main_root: Path, linked: Path, *, project_id: UUID) -> Path:
    """Add a linked worktree and give it the project manifest for cataloguing."""
    _git(main_root, "worktree", "add", "-q", str(linked))
    _write_manifest(linked, project_id=project_id)
    return linked


@dataclass(frozen=True)
class Env:
    """One main-worktree environment: repo, catalog, fixed root and member set."""

    main: Path
    catalog: WorkspaceCatalog
    catalog_path: Path
    fixed_root: ProjectContext
    member_set: MemberSet


@pytest.fixture
def env(tmp_path: Path) -> Env:
    main = _make_repo(tmp_path / "repo")
    catalog_path = tmp_path / "catalog.yaml"
    catalog = WorkspaceCatalog(catalog_path)
    catalog.attach(main)
    fixed_root = load_project_context(main)
    return Env(
        main=main,
        catalog=catalog,
        catalog_path=catalog_path,
        fixed_root=fixed_root,
        member_set=build_member_set(worktree_root=main, fixed_root=fixed_root, catalog=catalog),
    )


def _assert_invalid_repo_path(exc: pytest.ExceptionInfo[AsgsError]) -> None:
    assert exc.value.code is ErrorCode.INVALID_REPO_PATH


# ---------------------------------------------------------------------------
# build_member_set: membership steps
# ---------------------------------------------------------------------------


def test_build_member_set_single_worktree(env: Env) -> None:
    member_set = env.member_set
    assert member_set.roots == (_rp(env.main),)
    assert member_set.common_dir == _rp(env.main / ".git")
    assert member_set.git_dirs == (_rp(env.main / ".git"),)
    assert member_set.state_root == _rp(env.main / ".agent-state")


def test_build_member_set_linked_worktree(tmp_path: Path, env: Env) -> None:
    linked = _add_linked(env.main, tmp_path / "linked", project_id=_PROJECT_A)
    env.catalog.attach(linked)
    member_set = build_member_set(
        worktree_root=linked, fixed_root=env.fixed_root, catalog=env.catalog
    )

    assert set(member_set.roots) == {_rp(env.main), _rp(linked)}
    # the unique invariant of "same repository": common dir equal to the main worktree's
    assert member_set.common_dir == _rp(env.main / ".git")
    assert set(member_set.git_dirs) == {
        _rp(env.main / ".git"),
        _rp(env.main / ".git" / "worktrees" / "linked"),
    }
    # both member roots are addressable: linked paths validate from the linked root
    fd, resolved = validate_and_open(member_set, linked, "a.txt", "read")
    assert resolved == _rp(linked / "a.txt")
    os.close(fd)
    fd, _ = validate_and_open(member_set, env.main, "a.txt", "read")
    os.close(fd)


def test_cross_repo_worktree_rejected(tmp_path: Path, env: Env) -> None:
    """A worktree of another project is unaddressable from the fixed root."""
    other = _make_repo(tmp_path / "other", project_id=uuid4())
    env.catalog.attach(other)
    with pytest.raises(AsgsError) as exc:
        build_member_set(worktree_root=other, fixed_root=env.fixed_root, catalog=env.catalog)
    assert exc.value.code in (ErrorCode.WORKSPACE_NOT_FOUND, ErrorCode.INVALID_WORKSPACE)


def test_uncatalogued_worktree_rejected(tmp_path: Path, env: Env) -> None:
    """A repository never attached to the catalog is not a workspace at all."""
    unknown = _make_repo(tmp_path / "unknown", project_id=_PROJECT_A)
    with pytest.raises(AsgsError) as exc:
        build_member_set(worktree_root=unknown, fixed_root=env.fixed_root, catalog=env.catalog)
    assert exc.value.code is ErrorCode.WORKSPACE_NOT_FOUND


def test_common_dir_mismatch_rejected(tmp_path: Path) -> None:
    """A catalogued root whose repository is not the fixed root's fails step 2."""
    other_repo = _make_repo(tmp_path / "other", project_id=uuid4())
    other_linked = tmp_path / "other-linked"
    _git(other_repo, "worktree", "add", "-q", str(other_linked))
    # forge the fixed project's manifest so the catalog entry claims the fixed project
    _write_manifest(other_linked, project_id=_PROJECT_A)
    catalog = WorkspaceCatalog(tmp_path / "catalog.yaml")
    catalog.attach(other_linked)
    fixed_root = load_project_context(_make_repo(tmp_path / "repo"))

    with pytest.raises(AsgsError) as exc:
        build_member_set(worktree_root=other_linked, fixed_root=fixed_root, catalog=catalog)
    assert exc.value.code is ErrorCode.INVALID_WORKSPACE


def test_tampered_gitdir_pointer_fails_closed(tmp_path: Path, env: Env) -> None:
    """A broken linked-worktree gitdir pointer fails the whole membership build."""
    linked = _add_linked(env.main, tmp_path / "linked", project_id=_PROJECT_A)
    env.catalog.attach(linked)
    (linked / ".git").unlink()  # git -C linked can no longer resolve the repository

    with pytest.raises(AsgsError) as exc:
        build_member_set(worktree_root=env.main, fixed_root=env.fixed_root, catalog=env.catalog)
    assert exc.value.code is ErrorCode.INVALID_REPO_PATH


# ---------------------------------------------------------------------------
# validate_and_open: input forms
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel_path",
    [
        "..",
        "../outside.txt",
        "a/..",
        "a/../b.txt",
        "a/../../outside.txt",
        "a//b.txt",
        "a/",
        "a//",
        "/abs.txt",
        "C:/abs.txt",
        "//server/share",
        "a\\..\\b",
        "a\x00b",
        "a/./b.txt",
        "con",
        "nul",
        "aux",
        "con.txt",
        "nul/x",
        "prn",
        "COM1",
        "lpt9",
        "a<b",
        "a>b",
        'a"b',
        "a|b",
        "a?b",
        "a*b",
        "a:b",
        "trailing. ",
        "trailing ",
    ],
)
def test_invalid_input_forms_rejected(env: Env, rel_path: str) -> None:
    with pytest.raises(AsgsError) as exc:
        validate_and_open(env.member_set, env.main, rel_path, "read")
    _assert_invalid_repo_path(exc)
    with pytest.raises(AsgsError) as exc:
        validate_and_open(env.member_set, env.main, rel_path, "write")
    _assert_invalid_repo_path(exc)


# ---------------------------------------------------------------------------
# validate_and_open: realpath bounds against symlink/junction escape
# ---------------------------------------------------------------------------


def test_junction_escape_rejected(
    tmp_path: Path,
    env: Env,
    replace_with_directory_link: Callable[[Path, Path], Callable[[], None]],
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file.txt").write_text("secret\n", encoding="utf-8")
    target_dir = env.main / "subdir"
    target_dir.mkdir()
    restore = replace_with_directory_link(target_dir, outside)
    try:
        # realpath follows the junction: the path resolves outside every member root
        assert _rp(env.main / "subdir" / "file.txt") == _rp(outside / "file.txt")
        with pytest.raises(AsgsError) as exc:
            validate_and_open(env.member_set, env.main, "subdir/file.txt", "read")
        _assert_invalid_repo_path(exc)
        with pytest.raises(AsgsError) as exc:
            validate_and_open(env.member_set, env.main, "subdir/file.txt", "write")
        _assert_invalid_repo_path(exc)
    finally:
        restore()


def test_junction_to_inside_allowed(
    tmp_path: Path,
    env: Env,
    replace_with_directory_link: Callable[[Path, Path], Callable[[], None]],
) -> None:
    real_dir = env.main / "real-dir"
    real_dir.mkdir()
    (real_dir / "f.txt").write_text("content\n", encoding="utf-8", newline="")
    link_dir = env.main / "link-dir"
    link_dir.mkdir()
    restore = replace_with_directory_link(link_dir, real_dir)
    try:
        fd, resolved = validate_and_open(env.member_set, env.main, "link-dir/f.txt", "read")
        assert resolved == _rp(real_dir / "f.txt")
        assert os.read(fd, 100) == b"content\n"
        os.close(fd)
        # a write through the in-repo junction lands in the real target directory
        fd, _ = validate_and_open(env.member_set, env.main, "link-dir/new.txt", "write")
        os.close(fd)
        assert (real_dir / "new.txt").exists()
    finally:
        restore()


def test_file_symlink_escape_rejected(tmp_path: Path, env: Env) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    link = env.main / "escape.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("file symlinks unavailable on this platform")
    assert _rp(link) == _rp(outside)
    with pytest.raises(AsgsError) as exc:
        validate_and_open(env.member_set, env.main, "escape.txt", "read")
    _assert_invalid_repo_path(exc)
    with pytest.raises(AsgsError) as exc:
        validate_and_open(env.member_set, env.main, "escape.txt", "write")
    _assert_invalid_repo_path(exc)


def test_realpath_follows_while_310_resolve_diverges(
    tmp_path: Path,
    env: Env,
    replace_with_directory_link: Callable[[Path, Path], Callable[[], None]],
) -> None:
    """Pin bpo-34365: the gateway's realpath bound follows links on every Python.

    ``os.path.realpath`` follows the junction (escape is rejected); on 3.10
    ``Path.resolve(strict=False)`` does not follow (bpo-34365, fixed in 3.11),
    which is exactly why membership never uses ``Path.resolve``.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file.txt").write_text("secret\n", encoding="utf-8")
    target_dir = env.main / "subdir"
    target_dir.mkdir()
    restore = replace_with_directory_link(target_dir, outside)  # type: ignore[operator]
    try:
        followed = _rp(env.main / "subdir" / "file.txt")
        assert followed == _rp(outside / "file.txt")  # realpath follows: escape
        if sys.version_info < (3, 11):
            assert (env.main / "subdir" / "file.txt").resolve(strict=False) != followed
        else:
            assert (env.main / "subdir" / "file.txt").resolve(strict=False) == followed
        with pytest.raises(AsgsError) as exc:
            validate_and_open(env.member_set, env.main, "subdir/file.txt", "read")
        _assert_invalid_repo_path(exc)
    finally:
        restore()


# ---------------------------------------------------------------------------
# validate_and_open: exclusion set
# ---------------------------------------------------------------------------


def test_git_dir_subtree_excluded(env: Env) -> None:
    for rel_path in (".git", ".git/config", ".git/objects/pack", ".git/refs/heads/main"):
        with pytest.raises(AsgsError) as exc:
            validate_and_open(env.member_set, env.main, rel_path, "read")
        _assert_invalid_repo_path(exc)
        with pytest.raises(AsgsError) as exc:
            validate_and_open(env.member_set, env.main, rel_path, "write")
        _assert_invalid_repo_path(exc)


def test_linked_worktree_gitfile_excluded(tmp_path: Path, env: Env) -> None:
    linked = _add_linked(env.main, tmp_path / "linked", project_id=_PROJECT_A)
    env.catalog.attach(linked)
    member_set = build_member_set(
        worktree_root=env.main, fixed_root=env.fixed_root, catalog=env.catalog
    )
    # the linked worktree's literal .git entry is a file containing a gitdir pointer
    assert (linked / ".git").is_file()
    with pytest.raises(AsgsError) as exc:
        validate_and_open(member_set, linked, ".git", "read")
    _assert_invalid_repo_path(exc)
    with pytest.raises(AsgsError) as exc:
        validate_and_open(member_set, linked, ".git", "write")
    _assert_invalid_repo_path(exc)


def test_linked_gitdir_subtree_excluded(tmp_path: Path, env: Env) -> None:
    linked = _add_linked(env.main, tmp_path / "linked", project_id=_PROJECT_A)
    env.catalog.attach(linked)
    member_set = build_member_set(
        worktree_root=env.main, fixed_root=env.fixed_root, catalog=env.catalog
    )
    gitdir_file = env.main / ".git" / "worktrees" / "linked" / "gitdir"
    assert gitdir_file.is_file()
    rel_path = str(gitdir_file.relative_to(env.main)).replace("\\", "/")
    with pytest.raises(AsgsError) as exc:
        validate_and_open(member_set, env.main, rel_path, "read")
    _assert_invalid_repo_path(exc)
    with pytest.raises(AsgsError) as exc:
        validate_and_open(member_set, env.main, rel_path, "write")
    _assert_invalid_repo_path(exc)


def test_state_root_write_excluded_read_allowed(env: Env) -> None:
    records = env.main / ".agent-state" / "records"
    records.mkdir(parents=True)
    (records / "note.txt").write_text("record\n", encoding="utf-8", newline="")
    assert env.member_set.state_root == _rp(env.main / ".agent-state")

    with pytest.raises(AsgsError) as exc:
        validate_and_open(env.member_set, env.main, ".agent-state/records/note.txt", "write")
    _assert_invalid_repo_path(exc)
    with pytest.raises(AsgsError) as exc:
        validate_and_open(env.member_set, env.main, ".agent-state/new.txt", "write")
    _assert_invalid_repo_path(exc)
    # read mode is allowed through the state root
    fd, resolved = validate_and_open(
        env.member_set, env.main, ".agent-state/records/note.txt", "read"
    )
    assert resolved == _rp(records / "note.txt")
    assert os.read(fd, 100) == b"record\n"
    os.close(fd)


def test_state_root_comes_from_manifest_not_hardcoded(tmp_path: Path) -> None:
    main = _make_repo(tmp_path / "repo", state_root=".state")
    (main / ".state" / "records").mkdir(parents=True)
    (main / ".state" / "records" / "r.txt").write_text("x\n", encoding="utf-8")
    (main / ".agent-state").mkdir()
    (main / ".agent-state" / "f.txt").write_text("y\n", encoding="utf-8")
    catalog = WorkspaceCatalog(tmp_path / "catalog.yaml")
    catalog.attach(main)
    fixed_root = load_project_context(main)
    member_set = build_member_set(worktree_root=main, fixed_root=fixed_root, catalog=catalog)

    assert member_set.state_root == _rp(main / ".state")
    with pytest.raises(AsgsError) as exc:
        validate_and_open(member_set, main, ".state/records/r.txt", "write")
    _assert_invalid_repo_path(exc)
    fd, _ = validate_and_open(member_set, main, ".state/records/r.txt", "read")
    os.close(fd)
    # the unconfigured .agent-state is not excluded
    fd, _ = validate_and_open(member_set, main, ".agent-state/f.txt", "write")
    os.close(fd)


def test_submodule_not_a_member_and_paths_rejected(tmp_path: Path) -> None:
    main = _make_repo(tmp_path / "repo")
    submodule_source = _make_plain_repo(tmp_path / "subsrc")
    _git(
        main,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(submodule_source),
        "sub",
    )
    catalog = WorkspaceCatalog(tmp_path / "catalog.yaml")
    catalog.attach(main)
    fixed_root = load_project_context(main)
    member_set = build_member_set(worktree_root=main, fixed_root=fixed_root, catalog=catalog)

    # the submodule is an independent repository (its own common dir): not enumerated
    assert member_set.roots == (_rp(main),)
    assert (main / "sub" / ".git").is_file()
    with pytest.raises(AsgsError) as exc:
        validate_and_open(member_set, main, "sub/s.txt", "read")
    _assert_invalid_repo_path(exc)
    with pytest.raises(AsgsError) as exc:
        validate_and_open(member_set, main, "sub/s.txt", "write")
    _assert_invalid_repo_path(exc)
    with pytest.raises(AsgsError) as exc:
        validate_and_open(member_set, main, "sub/.git", "read")
    _assert_invalid_repo_path(exc)
    # ordinary member paths are unaffected
    fd, _ = validate_and_open(member_set, main, "a.txt", "read")
    os.close(fd)


def test_embedded_repo_boundary_rejected(env: Env) -> None:
    embedded = env.main / "embedded"
    embedded.mkdir()
    _git(embedded, "init", "-q")
    _git(embedded, "config", "user.email", "tests@example.invalid")
    _git(embedded, "config", "user.name", "ASGS tests")
    (embedded / "e.txt").write_text("e\n", encoding="utf-8")
    _git(embedded, "add", ".")
    _git(embedded, "commit", "-qm", "embedded")

    with pytest.raises(AsgsError) as exc:
        validate_and_open(env.member_set, env.main, "embedded/e.txt", "read")
    _assert_invalid_repo_path(exc)
    with pytest.raises(AsgsError) as exc:
        validate_and_open(env.member_set, env.main, "embedded/.git/config", "read")
    _assert_invalid_repo_path(exc)


# ---------------------------------------------------------------------------
# validate_and_open: open semantics
# ---------------------------------------------------------------------------


def test_read_existing_file(env: Env) -> None:
    fd, resolved = validate_and_open(env.member_set, env.main, "a.txt", "read")
    assert resolved == _rp(env.main / "a.txt")
    assert os.read(fd, 100) == b"alpha\n"
    os.close(fd)


def test_read_missing_file_not_found(env: Env) -> None:
    with pytest.raises(AsgsError) as exc:
        validate_and_open(env.member_set, env.main, "missing.txt", "read")
    assert exc.value.code is ErrorCode.FILE_NOT_FOUND
    assert exc.value.details["path"] == "missing.txt"
    assert not (env.main / "missing.txt").exists()  # read never creates


def test_write_creates_file(env: Env) -> None:
    fd, resolved = validate_and_open(env.member_set, env.main, "new.txt", "write")
    assert resolved == _rp(env.main / "new.txt")
    assert (env.main / "new.txt").exists()
    assert os.fstat(fd).st_size == 0  # created empty (truncate semantics)
    os.write(fd, b"fresh\n")
    os.close(fd)
    assert (env.main / "new.txt").read_bytes() == b"fresh\n"


def test_write_truncates_existing(env: Env) -> None:
    target = env.main / "trunc.txt"
    target.write_text("0123456789\n", encoding="utf-8")
    fd, _ = validate_and_open(env.member_set, env.main, "trunc.txt", "write")
    assert os.fstat(fd).st_size == 0  # open truncates immediately
    os.write(fd, b"new\n")
    os.close(fd)
    assert target.read_bytes() == b"new\n"


def test_write_missing_parent_not_found(env: Env) -> None:
    with pytest.raises(AsgsError) as exc:
        validate_and_open(env.member_set, env.main, "missing/sub/file.txt", "write")
    assert exc.value.code is ErrorCode.FILE_NOT_FOUND
    # details name the deepest missing parent directory
    assert exc.value.details["missing_parent"] == str(_rp(env.main / "missing"))
    assert not (env.main / "missing").exists()  # parent directories are never created


# ---------------------------------------------------------------------------
# TOCTOU: post-open recheck
# ---------------------------------------------------------------------------


def test_open_then_swap_chain_next_open_rejected(
    tmp_path: Path, env: Env, replace_with_directory_link: object
) -> None:
    target_dir = env.main / "subdir"
    target_dir.mkdir()
    (target_dir / "file.txt").write_text("ok\n", encoding="utf-8")
    fd, _ = validate_and_open(env.member_set, env.main, "subdir/file.txt", "read")
    os.close(fd)

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file.txt").write_text("secret\n", encoding="utf-8")
    restore = replace_with_directory_link(target_dir, outside)  # type: ignore[operator]
    try:
        with pytest.raises(AsgsError) as exc:
            validate_and_open(env.member_set, env.main, "subdir/file.txt", "read")
        _assert_invalid_repo_path(exc)
    finally:
        restore()


def test_post_open_recheck_rejects_swapped_resolution_and_closes_fd(
    tmp_path: Path, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chain swap between validation and the post-open recheck closes the fd."""
    (env.main / "subdir").mkdir()
    (env.main / "subdir" / "file.txt").write_text("ok\n", encoding="utf-8")
    outside = _rp(tmp_path / "outside")
    # captured before patching: these realpath calls must not hit the fake
    expected_returns = [str(_rp(env.main / "subdir" / "file.txt")), str(outside)]

    real_realpath = os.path.realpath
    calls: list[Path] = []
    returned: list[str] = []

    def fake_realpath(path: object) -> str:
        resolved = Path(real_realpath(path))
        calls.append(resolved)
        result = str(outside) if len(calls) == 2 else str(resolved)
        returned.append(result)
        return result

    monkeypatch.setattr(os.path, "realpath", fake_realpath)
    opened: list[int] = []
    closed: list[int] = []
    real_open = os.open
    real_close = os.close

    def fake_open(path: object, flags: int, *args: object) -> int:
        fd = real_open(path, flags, *args)  # type: ignore[arg-type]
        opened.append(fd)
        return fd

    def fake_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(os, "open", fake_open)
    monkeypatch.setattr(os, "close", fake_close)

    with pytest.raises(AsgsError) as exc:
        validate_and_open(env.member_set, env.main, "subdir/file.txt", "read")
    _assert_invalid_repo_path(exc)
    # the recheck resolved a second time after the open, and that resolution escaped
    assert len(calls) == 2
    assert returned == expected_returns
    assert len(opened) == 1 and closed == opened  # the opened fd was explicitly closed


def test_stat_ino_mismatch_rejected_and_fd_closed(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    (env.main / "subdir").mkdir()
    (env.main / "subdir" / "file.txt").write_text("ok\n", encoding="utf-8")
    real_stat = os.stat

    def fake_stat(path: object, follow_symlinks: bool = True) -> os.stat_result:
        st = real_stat(path, follow_symlinks=follow_symlinks)
        return os.stat_result(
            (
                st.st_mode,
                st.st_ino + 1,  # different inode: the path now names a different file
                st.st_dev,
                st.st_nlink,
                st.st_uid,
                st.st_gid,
                st.st_size,
                st.st_atime,
                st.st_mtime,
                st.st_ctime,
            )
        )

    monkeypatch.setattr(os, "stat", fake_stat)
    closed: list[int] = []
    real_close = os.close
    monkeypatch.setattr(os, "close", lambda fd: (closed.append(fd), real_close(fd))[-1])

    with pytest.raises(AsgsError) as exc:
        validate_and_open(env.member_set, env.main, "subdir/file.txt", "read")
    _assert_invalid_repo_path(exc)
    assert len(closed) == 1


def test_recheck_resolves_after_open_with_fresh_realpath(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recheck runs a second realpath resolution strictly after the open."""
    events: list[str] = []
    real_realpath = os.path.realpath
    real_open = os.open

    def fake_realpath(path: object) -> str:
        events.append("realpath")
        return real_realpath(path)

    def fake_open(path: object, flags: int, *args: object) -> int:
        events.append("open")
        return real_open(path, flags, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(os.path, "realpath", fake_realpath)
    monkeypatch.setattr(os, "open", fake_open)

    fd, _ = validate_and_open(env.member_set, env.main, "a.txt", "read")
    os.close(fd)
    assert events == ["realpath", "open", "realpath"]


# ---------------------------------------------------------------------------
# member-set expiry semantics
# ---------------------------------------------------------------------------


def test_fail_closed_new_worktree_rejected_then_rebuild_allows(tmp_path: Path, env: Env) -> None:
    """A worktree added after enumeration is refused until the set is rebuilt."""
    new_wt = _add_linked(env.main, tmp_path / "new-wt", project_id=_PROJECT_A)
    (new_wt / "new.txt").write_text("fresh\n", encoding="utf-8", newline="")

    with pytest.raises(AsgsError) as exc:
        validate_and_open(env.member_set, new_wt, "new.txt", "read")
    _assert_invalid_repo_path(exc)
    assert "re-enumerate" in str(exc.value)

    env.catalog.attach(new_wt)
    rebuilt = build_member_set(worktree_root=new_wt, fixed_root=env.fixed_root, catalog=env.catalog)
    assert _rp(new_wt) in rebuilt.roots
    fd, _ = validate_and_open(rebuilt, new_wt, "new.txt", "read")
    assert os.read(fd, 100) == b"fresh\n"
    os.close(fd)


def test_fail_open_removed_worktree_still_openable(tmp_path: Path, env: Env) -> None:
    """Removing a worktree does not mis-kill paths that still exist on disk."""
    linked = _add_linked(env.main, tmp_path / "linked", project_id=_PROJECT_A)
    env.catalog.attach(linked)
    (linked / "own.txt").write_text("own\n", encoding="utf-8", newline="")
    stale = build_member_set(worktree_root=env.main, fixed_root=env.fixed_root, catalog=env.catalog)
    assert _rp(linked) in stale.roots

    # remove the worktree bookkeeping while the directory and files remain on disk
    shutil.move(env.main / ".git" / "worktrees" / "linked", tmp_path / "gone")
    _git(env.main, "worktree", "prune")
    assert _rp(linked) not in set(
        build_member_set(
            worktree_root=env.main, fixed_root=env.fixed_root, catalog=env.catalog
        ).roots
    )

    # the stale snapshot still serves the on-disk path (fail-open)
    fd, _ = validate_and_open(stale, linked, "own.txt", "read")
    assert os.read(fd, 100) == b"own\n"
    os.close(fd)


# ---------------------------------------------------------------------------
# layout matrix (spec §8.1: must be verified against real repositories)
# ---------------------------------------------------------------------------


def test_layout_matrix_bare_repo_worktree(
    tmp_path: Path,
    replace_with_directory_link: Callable[[Path, Path], Callable[[], None]],
) -> None:
    """Bare repository + worktree: the bare dir is enumerated and excluded via common dir."""
    seed = _make_repo(tmp_path / "seed")
    bare = tmp_path / "bare.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    wt = tmp_path / "wt"
    _git(bare, "worktree", "add", "-q", str(wt))
    _write_manifest(wt, project_id=_PROJECT_A)
    catalog = WorkspaceCatalog(tmp_path / "catalog.yaml")
    catalog.attach(wt)
    fixed_root = load_project_context(wt)
    member_set = build_member_set(worktree_root=wt, fixed_root=fixed_root, catalog=catalog)

    # the bare repository itself is a porcelain entry (worktree <path> + bare) and a member root
    assert _rp(bare) in member_set.roots
    assert _rp(wt) in member_set.roots
    assert member_set.common_dir == _rp(bare)

    # worktree paths are addressable
    fd, _ = validate_and_open(member_set, wt, "a.txt", "read")
    os.close(fd)
    # the bare repository subtree is excluded as the common git directory
    link_dir = wt / "bare-link"
    link_dir.mkdir()
    restore = replace_with_directory_link(link_dir, bare)
    try:
        with pytest.raises(AsgsError) as exc:
            validate_and_open(member_set, wt, "bare-link/refs/heads/main", "read")
        _assert_invalid_repo_path(exc)
    finally:
        restore()


# ---------------------------------------------------------------------------
# no side effects
# ---------------------------------------------------------------------------


def test_membership_and_read_have_no_side_effects(env: Env) -> None:
    catalog_before = env.catalog_path.read_bytes()
    status_before = _git(env.main, "status", "--porcelain")

    member_set = build_member_set(
        worktree_root=env.main, fixed_root=env.fixed_root, catalog=env.catalog
    )
    fd, _ = validate_and_open(member_set, env.main, "a.txt", "read")
    os.close(fd)

    assert _git(env.main, "status", "--porcelain") == status_before
    assert env.catalog_path.read_bytes() == catalog_before


def test_state_root_unresolvable_disables_write_exclusion(tmp_path: Path) -> None:
    """Missing manifest: state root is None and write mode is not excluded (plan §8-5)."""
    main = _make_repo(tmp_path / "repo")
    catalog = WorkspaceCatalog(tmp_path / "catalog.yaml")
    catalog.attach(main)
    fixed_root = load_project_context(main)
    assert build_member_set(
        worktree_root=main, fixed_root=fixed_root, catalog=catalog
    ).state_root == _rp(main / ".agent-state")

    (main / ".asgs.yaml").unlink()
    member_set = build_member_set(worktree_root=main, fixed_root=fixed_root, catalog=catalog)
    assert member_set.state_root is None

    (main / ".agent-state" / "note.txt").write_text("x\n", encoding="utf-8")
    fd, _ = validate_and_open(member_set, main, ".agent-state/note.txt", "write")
    os.close(fd)
