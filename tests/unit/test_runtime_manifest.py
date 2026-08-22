"""Worktree runtime manifest contracts (write-addressing T2, runtime v2).

The runtime manifest is the worktree-local carrier of runtime policy data:
``branch_mode`` (``explore`` | ``plan`` | ``execute``, default ``explore``)
lives here rather than in the committed ``.asgs.yaml`` (revision 6).  It is
gitignored and never enters the commit history; parsing mirrors
``asgs/project.py``'s ``parse_project_manifest_bytes`` shape, and a missing
file means "no runtime policy declared" (consumers default to ``explore``,
fail-closed) while a malformed file is an isolated ``INVALID_PROJECT`` error.

The manifest lives at ``{state_root}/runtime.yaml`` (canonical
``.asgs/runtime.yaml``); the legacy root ``.runtime.yaml`` stays readable as
the transition fallback (layout PRD §8.3).  Schema v2 adds the optional
``todo`` section carrying the todo/finished deque state; v1 (``branch_mode``
only) stays readable and cannot carry a ``todo`` section.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from asgs.errors import AsgsError, ErrorCode
from asgs.runtime import (
    parse_runtime_manifest_bytes,
    read_runtime_manifest,
)

_ROOT = Path(__file__).parents[2]

_V1_EXECUTE = b"runtime_schema: asgs-runtime/v1\nbranch_mode: execute\n"
_V2_EMPTY_TODO = (
    b"branch_mode: execute\n"
    b"runtime_schema: asgs-runtime/v2\n"
    b"todo:\n"
    b"  add_forbidden: false\n"
    b"  dumped_task_id: null\n"
    b"  dump_state: none\n"
    b"  finished_ids: []\n"
    b"  head_index: 0\n"
    b"  op_forbidden: false\n"
    b"  ordered_ids: []\n"
    b"  owner_branch: null\n"
    b"  revision: 1\n"
)


def test_parse_accepts_explicit_branch_mode() -> None:
    manifest = parse_runtime_manifest_bytes(
        b"runtime_schema: asgs-runtime/v1\nbranch_mode: plan\n", repo_path=".runtime.yaml"
    )
    assert manifest.runtime_schema == "asgs-runtime/v1"
    assert manifest.branch_mode == "plan"
    assert manifest.todo is None


def test_parse_defaults_missing_branch_mode_to_explore() -> None:
    manifest = parse_runtime_manifest_bytes(
        b"runtime_schema: asgs-runtime/v1\n", repo_path=".runtime.yaml"
    )
    assert manifest.branch_mode == "explore"


@pytest.mark.parametrize("bad_mode", ["explore2", "execute-now", "read", "EXECUTE", "5"])
def test_parse_rejects_unknown_branch_mode(bad_mode: str) -> None:
    with pytest.raises(AsgsError) as raised:
        parse_runtime_manifest_bytes(
            f"runtime_schema: asgs-runtime/v1\nbranch_mode: {bad_mode}\n".encode("utf-8"),
            repo_path=".runtime.yaml",
        )
    assert raised.value.code is ErrorCode.INVALID_PROJECT


def test_parse_accepts_schema_v2() -> None:
    manifest = parse_runtime_manifest_bytes(
        b"runtime_schema: asgs-runtime/v2\nbranch_mode: explore\n", repo_path=".asgs/runtime.yaml"
    )
    assert manifest.runtime_schema == "asgs-runtime/v2"
    assert manifest.todo is None  # the section is optional


def test_parse_rejects_unknown_schema() -> None:
    with pytest.raises(AsgsError) as raised:
        parse_runtime_manifest_bytes(
            b"runtime_schema: asgs-runtime/v3\nbranch_mode: explore\n", repo_path=".runtime.yaml"
        )
    assert raised.value.code is ErrorCode.INVALID_PROJECT


def test_parse_rejects_extra_fields() -> None:
    """The schema is closed: future runtime fields are added deliberately, not
    smuggled in under a wrong schema revision."""
    with pytest.raises(AsgsError) as raised:
        parse_runtime_manifest_bytes(
            b"runtime_schema: asgs-runtime/v1\nbranch_mode: explore\ntodo: keep\n",
            repo_path=".runtime.yaml",
        )
    assert raised.value.code is ErrorCode.INVALID_PROJECT


def test_parse_rejects_v1_with_todo_section() -> None:
    """A v1 manifest cannot carry a ``todo`` section: new fields enter only
    with a schema revision bump."""
    with pytest.raises(AsgsError) as raised:
        parse_runtime_manifest_bytes(
            b"runtime_schema: asgs-runtime/v1\ntodo:\n  finished_ids: []\n",
            repo_path=".runtime.yaml",
        )
    assert raised.value.code is ErrorCode.INVALID_PROJECT


def test_parse_v2_todo_section_round_trip() -> None:
    manifest = parse_runtime_manifest_bytes(_V2_EMPTY_TODO, repo_path=".asgs/runtime.yaml")
    assert manifest.branch_mode == "execute"
    assert manifest.todo is not None
    assert manifest.todo.ordered_ids == ()
    assert manifest.todo.head_index == 0
    assert manifest.todo.owner_branch is None
    assert manifest.todo.finished_ids == ()
    assert manifest.todo.add_forbidden is False
    assert manifest.todo.op_forbidden is False
    assert manifest.todo.dump_state == "none"
    assert manifest.todo.dumped_task_id is None
    assert manifest.todo.revision == 1


def test_parse_v2_todo_section_carries_finished_state() -> None:
    manifest = parse_runtime_manifest_bytes(
        b"runtime_schema: asgs-runtime/v2\n"
        b"branch_mode: plan\n"
        b"todo:\n"
        b"  ordered_ids:\n"
        b"  - t-2\n"
        b"  head_index: 0\n"
        b"  revision: 4\n"
        b"  owner_branch: feature\n"
        b"  finished_ids:\n"
        b"  - t-1\n"
        b"  add_forbidden: true\n"
        b"  op_forbidden: true\n"
        b"  dump_state: dumped\n"
        b"  dumped_task_id: task.example\n",
        repo_path=".asgs/runtime.yaml",
    )
    assert manifest.todo is not None
    assert manifest.todo.ordered_ids == ("t-2",)
    assert manifest.todo.finished_ids == ("t-1",)
    assert manifest.todo.owner_branch == "feature"
    assert manifest.todo.dump_state == "dumped"
    assert manifest.todo.dumped_task_id == "task.example"
    assert manifest.todo.add_forbidden is True
    assert manifest.todo.op_forbidden is True


def test_parse_rejects_duplicate_todo_ids() -> None:
    with pytest.raises(AsgsError) as raised:
        parse_runtime_manifest_bytes(
            b"runtime_schema: asgs-runtime/v2\n"
            b"todo:\n"
            b"  ordered_ids:\n"
            b"  - t-1\n"
            b"  - t-1\n",
            repo_path=".asgs/runtime.yaml",
        )
    assert raised.value.code is ErrorCode.INVALID_PROJECT


def test_parse_rejects_dumped_todo_without_task_id() -> None:
    with pytest.raises(AsgsError) as raised:
        parse_runtime_manifest_bytes(
            b"runtime_schema: asgs-runtime/v2\n"
            b"todo:\n"
            b"  dump_state: dumped\n"
            b"  dumped_task_id: null\n",
            repo_path=".asgs/runtime.yaml",
        )
    assert raised.value.code is ErrorCode.INVALID_PROJECT


def test_parse_rejects_malformed_yaml() -> None:
    with pytest.raises(AsgsError) as raised:
        parse_runtime_manifest_bytes(b"runtime_schema: [", repo_path=".runtime.yaml")
    assert raised.value.code is ErrorCode.INVALID_PROJECT


def test_parse_rejects_duplicate_mapping_keys() -> None:
    """A runtime manifest with a repeated key fails loudly instead of last-wins."""
    with pytest.raises(AsgsError) as raised:
        parse_runtime_manifest_bytes(
            b"runtime_schema: asgs-runtime/v1\n"
            b"runtime_schema: asgs-runtime/v1\n"
            b"branch_mode: execute\n",
            repo_path=".runtime.yaml",
        )
    assert raised.value.code is ErrorCode.INVALID_PROJECT


def test_parse_does_not_read_a_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Snapshot parsing stays independent from filesystem paths."""
    monkeypatch.setattr(Path, "read_bytes", lambda _self: pytest.fail("filesystem read"))
    manifest = parse_runtime_manifest_bytes(
        _V2_EMPTY_TODO, repo_path=".asgs/runtime.yaml"
    )
    assert manifest.branch_mode == "execute"
    assert manifest.todo is not None


def test_read_missing_runtime_manifest_returns_none(tmp_path: Path) -> None:
    assert read_runtime_manifest(tmp_path) is None


def test_read_parses_runtime_at_state_root(tmp_path: Path) -> None:
    (tmp_path / ".asgs").mkdir()
    (tmp_path / ".asgs" / "runtime.yaml").write_text(_V2_EMPTY_TODO.decode("utf-8"), encoding="utf-8")
    manifest = read_runtime_manifest(tmp_path)
    assert manifest is not None
    assert manifest.branch_mode == "execute"
    assert manifest.todo is not None


def test_read_uses_explicit_state_root(tmp_path: Path) -> None:
    (tmp_path / ".state").mkdir()
    (tmp_path / ".state" / "runtime.yaml").write_text(
        "runtime_schema: asgs-runtime/v2\nbranch_mode: plan\n", encoding="utf-8"
    )
    manifest = read_runtime_manifest(tmp_path, state_root=".state")
    assert manifest is not None
    assert manifest.branch_mode == "plan"


def test_read_falls_back_to_legacy_root_runtime_yaml(tmp_path: Path) -> None:
    """A worktree created before the relocation keeps its root ``.runtime.yaml``
    readable (dual-read, layout PRD §8.3)."""
    (tmp_path / ".runtime.yaml").write_text(_V1_EXECUTE.decode("utf-8"), encoding="utf-8")
    manifest = read_runtime_manifest(tmp_path)
    assert manifest is not None
    assert manifest.branch_mode == "execute"
    assert manifest.todo is None


def test_read_primary_preferred_over_fallback(tmp_path: Path) -> None:
    """When both locations exist the state-root manifest wins."""
    (tmp_path / ".asgs").mkdir()
    (tmp_path / ".asgs" / "runtime.yaml").write_text(
        "runtime_schema: asgs-runtime/v2\nbranch_mode: execute\n", encoding="utf-8"
    )
    (tmp_path / ".runtime.yaml").write_text(
        "runtime_schema: asgs-runtime/v1\nbranch_mode: plan\n", encoding="utf-8"
    )
    manifest = read_runtime_manifest(tmp_path)
    assert manifest is not None
    assert manifest.branch_mode == "execute"


def test_read_unreadable_file_raises_invalid_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".runtime.yaml").write_text("runtime_schema: asgs-runtime/v1\n", encoding="utf-8")

    def fail_read_bytes(self: Path) -> bytes:
        raise PermissionError("access denied")

    monkeypatch.setattr(Path, "read_bytes", fail_read_bytes)

    with pytest.raises(AsgsError) as raised:
        read_runtime_manifest(tmp_path)
    assert raised.value.code is ErrorCode.INVALID_PROJECT


def test_runtime_yaml_is_gitignored() -> None:
    """The structural defense exists: both the relocated ``.asgs/runtime.yaml``
    and the legacy root ``.runtime.yaml`` are ignored by git and cannot enter a
    commit without ``git add -f``."""
    gitignore = (_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ".asgs/runtime.yaml" in gitignore
    assert ".runtime.yaml" in gitignore
    for relative in (".asgs/runtime.yaml", ".runtime.yaml", "docs/.runtime.yaml"):
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", relative],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert ignored.returncode == 0, relative
