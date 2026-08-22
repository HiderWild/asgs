"""Minimal local persistence store (LocalStore) contracts.

Phase 2 Task 1: ``{state_root}/local/`` is a Git-ignored local persistence
area with atomic writes, cross-process advisory locking, a monotonic
revision, and repository-relative path safety.  No Git dependency.
"""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from asgs.errors import AsgsError, ErrorCode
from asgs.local_store import (
    CorruptLocalDataError,
    LocalStore,
    LocalStoreError,
    LocalStoreLockTimeout,
    local_store_lock,
)

_PAYLOAD_SIZE = 20_000
_ROUNDS = 5


def _payload(marker: str) -> dict[str, object]:
    """A JSON-like payload large enough that any torn write is observable."""
    return {"schema": "test-payload/v1", "id": marker, "blob": marker * _PAYLOAD_SIZE}


def _race_writer(root: str, rel: str, marker: str, rounds: int) -> None:
    """Write one large payload ``rounds`` times from a separate process."""
    store = LocalStore(Path(root))
    for _ in range(rounds):
        store.write_yaml(rel, _payload(marker))


def _create_directory_link(link: Path, target: Path) -> None:
    """Create the available directory-link type, or report the OS restriction."""
    try:
        link.symlink_to(target, target_is_directory=True)
    except (NotImplementedError, OSError) as symlink_error:
        if sys.platform != "win32":
            pytest.skip(f"directory symlinks are unavailable: {symlink_error}")

        junction = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=False,
            capture_output=True,
            text=True,
        )
        if junction.returncode != 0:
            pytest.skip(
                "directory links are unavailable: "
                f"symlink={symlink_error}; junction={junction.stderr.strip()}"
            )


# ---------------------------------------------------------------------------
# revision lifecycle
# ---------------------------------------------------------------------------


def test_initial_revision_is_zero(tmp_path: Path) -> None:
    """A brand-new local area reports revision zero without a state file."""
    store = LocalStore(tmp_path / "state")

    assert store.revision() == 0


def test_bump_revision_is_monotonic(tmp_path: Path) -> None:
    """Every explicit bump returns the next strictly-greater revision."""
    store = LocalStore(tmp_path / "state")

    assert store.bump_revision() == 1
    assert store.bump_revision() == 2
    assert store.bump_revision() == 3
    assert store.revision() == 3


def test_revision_persists_across_rebuild(tmp_path: Path) -> None:
    """A rebuilt LocalStore reads back the same monotonic revision."""
    store = LocalStore(tmp_path / "state")
    store.bump_revision()
    store.bump_revision()
    store.write_yaml("todos/a.yaml", _payload("A"))

    rebuilt = LocalStore(tmp_path / "state")

    assert rebuilt.revision() == store.revision()
    assert rebuilt.revision() > 2


# ---------------------------------------------------------------------------
# atomic write / replace / delete
# ---------------------------------------------------------------------------


def test_write_yaml_creates_file_with_correct_content(tmp_path: Path) -> None:
    """Writing a rel creates the nested file with parseable YAML content."""
    store = LocalStore(tmp_path / "state")
    data = _payload("A")

    store.write_yaml("todos/a.yaml", data)

    target = (tmp_path / "state" / "local" / "todos" / "a.yaml").resolve()
    assert target.exists()
    assert target.read_text(encoding="utf-8").strip().endswith("schema: test-payload/v1")
    assert store.read_yaml("todos/a.yaml") == data


def test_write_yaml_replaces_previous_content(tmp_path: Path) -> None:
    """Re-writing the same rel replaces, never appends, the previous content."""
    store = LocalStore(tmp_path / "state")
    store.write_yaml("todos/a.yaml", _payload("A"))
    replacement = _payload("B")

    store.write_yaml("todos/a.yaml", replacement)

    assert store.read_yaml("todos/a.yaml") == replacement
    assert store.read_yaml("todos/a.yaml") is not None
    assert store.read_yaml("todos/a.yaml")["id"] == "B"  # type: ignore[index]


def test_write_yaml_bumps_revision(tmp_path: Path) -> None:
    """Each mutation advances the revision so readers detect a change."""
    store = LocalStore(tmp_path / "state")

    store.write_yaml("todos/a.yaml", _payload("A"))
    before = store.revision()
    store.write_yaml("todos/a.yaml", _payload("B"))

    assert before > 0
    assert store.revision() == before + 1


def test_delete_removes_file_and_bumps_revision(tmp_path: Path) -> None:
    """Deleting an existing rel removes the file and advances the revision."""
    store = LocalStore(tmp_path / "state")
    store.write_yaml("todos/a.yaml", _payload("A"))
    before = store.revision()

    store.delete("todos/a.yaml")

    assert store.read_yaml("todos/a.yaml") is None
    assert not (tmp_path / "state" / "local" / "todos" / "a.yaml").exists()
    assert store.revision() == before + 1


def test_delete_missing_rel_is_a_noop(tmp_path: Path) -> None:
    """Deleting an absent rel succeeds without touching the revision."""
    store = LocalStore(tmp_path / "state")
    store.bump_revision()
    before = store.revision()

    store.delete("todos/never.yaml")

    assert store.revision() == before
    assert store.read_yaml("todos/never.yaml") is None


def test_read_yaml_missing_returns_none(tmp_path: Path) -> None:
    """Reading an absent rel returns None instead of raising."""
    store = LocalStore(tmp_path / "state")

    assert store.read_yaml("todos/absent.yaml") is None


def test_atomic_write_leaves_no_temp_files(tmp_path: Path) -> None:
    """Writes, replaces, and deletes never leave temporary files behind."""
    store = LocalStore(tmp_path / "state")
    store.write_yaml("todos/a.yaml", _payload("A"))
    store.write_yaml("todos/b.yaml", _payload("B"))
    store.write_yaml("todos/a.yaml", _payload("C"))
    store.delete("todos/b.yaml")

    leftovers = list((tmp_path / "state" / "local").rglob("*.tmp"))
    assert leftovers == []


def test_write_creates_nested_parent_directories(tmp_path: Path) -> None:
    """Nested rels create their parent directories, including approvals/."""
    store = LocalStore(tmp_path / "state")

    store.write_yaml("todos/x.yaml", _payload("X"))
    store.write_yaml("approvals/plan-a.yaml", {"schema": "approval/v1", "id": "plan-a"})

    assert (tmp_path / "state" / "local" / "todos" / "x.yaml").exists()
    assert (tmp_path / "state" / "local" / "approvals" / "plan-a.yaml").exists()


# ---------------------------------------------------------------------------
# corrupt data handling
# ---------------------------------------------------------------------------


def test_corrupt_yaml_read_raises_stable_error(tmp_path: Path) -> None:
    """Unparseable YAML raises a stable domain error, never silent None."""
    store = LocalStore(tmp_path / "state")
    target = tmp_path / "state" / "local" / "todos" / "bad.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("not: [valid: {yaml\n", encoding="utf-8")

    with pytest.raises(CorruptLocalDataError) as caught:
        store.read_yaml("todos/bad.yaml")

    assert isinstance(caught.value, LocalStoreError)
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {"rel": "todos/bad.yaml"}


def test_duplicate_yaml_keys_raise_stable_error(tmp_path: Path) -> None:
    """A local document with a repeated key is corrupt, never silent last-wins."""
    store = LocalStore(tmp_path / "state")
    target = tmp_path / "state" / "local" / "todos" / "dup.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("schema: test-payload/v1\nschema: other/v1\n", encoding="utf-8")

    with pytest.raises(CorruptLocalDataError) as caught:
        store.read_yaml("todos/dup.yaml")

    assert isinstance(caught.value, LocalStoreError)
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {"rel": "todos/dup.yaml"}


def test_corrupt_state_revision_raises_stable_error(tmp_path: Path) -> None:
    """A corrupt state.yaml surfaces as a stable error instead of zero."""
    store = LocalStore(tmp_path / "state")
    target = tmp_path / "state" / "local" / "state.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("not a yaml mapping [\n", encoding="utf-8")

    with pytest.raises(LocalStoreError):
        store.revision()


def test_read_yaml_returns_parsed_objects(tmp_path: Path) -> None:
    """A valid non-mapping file parses and is returned as-is."""
    store = LocalStore(tmp_path / "state")
    store.write_yaml("todos/scalar.yaml", {"value": ["a", 1, None]})

    parsed = store.read_yaml("todos/scalar.yaml")

    assert isinstance(parsed, Mapping)
    assert parsed["value"] == ["a", 1, None]


# ---------------------------------------------------------------------------
# path safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel",
    [
        "../escape",
        "todos/../escape",
        "a/../../escape",
        "/etc/passwd",
        "/abs",
        "C:/repo/x.yaml",
        r"C:\repo\x.yaml",
        "C:x.yaml",
        "//server/share/x",
        r"\\server\share\x",
        "",
        ".",
        "./x",
        "x/./y",
        "x/",
        "todos//x",
        "x\x00nul",
    ],
)
def test_path_escape_and_absolute_input_is_rejected(tmp_path: Path, rel: str) -> None:
    """Untrusted rel paths must stay portable and root-contained."""
    store = LocalStore(tmp_path / "state")

    with pytest.raises(AsgsError) as caught:
        store.write_yaml(rel, _payload("X"))

    assert caught.value.code is ErrorCode.INVALID_REPO_PATH
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize(
    "rel",
    [
        "CON",
        "NUL",
        "aux.md",
        "todos/COM1",
        "todos/COM1/log",
        "LPT9.txt",
        "todos/conin$",
        "todos/CONOUT$",
        "todos/COM\u00b9",
    ],
)
def test_windows_device_names_are_rejected(tmp_path: Path, rel: str) -> None:
    """Win32 reserved device names cannot be used as local store rels."""
    store = LocalStore(tmp_path / "state")

    with pytest.raises(AsgsError) as caught:
        store.write_yaml(rel, _payload("X"))

    assert caught.value.code is ErrorCode.INVALID_REPO_PATH
    assert not (tmp_path / "state").exists()


def test_directory_link_escape_is_rejected(tmp_path: Path) -> None:
    """A lexical rel cannot escape the local area through a directory link."""
    local_root = tmp_path / "state" / "local"
    external = tmp_path / "external"
    local_root.mkdir(parents=True)
    external.mkdir()
    _create_directory_link(local_root / "link", external)
    store = LocalStore(tmp_path / "state")

    with pytest.raises(AsgsError) as caught:
        store.write_yaml("link/escape.yaml", _payload("X"))

    assert caught.value.code is ErrorCode.INVALID_REPO_PATH
    assert not (external / "escape.yaml").exists()


def test_backslash_rel_is_normalized_to_portable_separator(tmp_path: Path) -> None:
    """Portable rels written with Windows separators stay inside the root."""
    store = LocalStore(tmp_path / "state")

    store.write_yaml(r"todos\a.yaml", _payload("A"))

    assert (tmp_path / "state" / "local" / "todos" / "a.yaml").exists()


# ---------------------------------------------------------------------------
# concurrency
# ---------------------------------------------------------------------------


def test_concurrent_thread_writes_are_serialized(tmp_path: Path) -> None:
    """Threads racing one rel are serialized: content intact, no lost updates."""
    store = LocalStore(tmp_path / "state")
    rel = "todos/shared.yaml"
    markers = ("t0", "t1", "t2", "t3")
    barrier = threading.Barrier(len(markers))

    def writer(marker: str) -> None:
        barrier.wait()
        for _ in range(_ROUNDS):
            store.write_yaml(rel, _payload(marker))

    threads = [threading.Thread(target=writer, args=(marker,)) for marker in markers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    final = store.read_yaml(rel)
    assert isinstance(final, Mapping)
    assert final["id"] in markers
    assert final["blob"] == f"{final['id']}" * _PAYLOAD_SIZE
    assert store.revision() == len(markers) * _ROUNDS


def test_concurrent_process_writes_are_serialized(tmp_path: Path) -> None:
    """Processes racing one rel are serialized: no torn content, no lost updates."""
    root = tmp_path / "state"
    rel = "todos/shared.yaml"
    markers = ("p0", "p1", "p2", "p3")

    with ProcessPoolExecutor(max_workers=len(markers)) as executor:
        futures = [
            executor.submit(_race_writer, str(root), rel, marker, _ROUNDS) for marker in markers
        ]
        for future in futures:
            future.result(timeout=120)

    store = LocalStore(root)
    final = store.read_yaml(rel)
    assert isinstance(final, Mapping)
    assert final["id"] in markers
    assert final["blob"] == f"{final['id']}" * _PAYLOAD_SIZE
    assert store.revision() == len(markers) * _ROUNDS


def test_local_store_lock_timeout_raises_stable_error(tmp_path: Path) -> None:
    """A contended lock surfaces a stable timeout error, not a hang."""
    root = tmp_path / "state"

    with local_store_lock(root, timeout=2.0):
        with pytest.raises(LocalStoreLockTimeout):
            with local_store_lock(root, timeout=0.05):
                pytest.fail("a contended lock must not enter its critical section")
