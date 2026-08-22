"""Branch-scoped local Todo deque contracts (Todo entity revision).

``deque.yaml`` moves to schema v3: the seal entity is retired (the
``seal_state`` / ``sealed_at`` / ``sealed_by_agent_profile_id`` trio is
removed), the document gains the pure-append ``finished_ids`` list and the
``add_forbidden`` / ``op_forbidden`` gate flags, and ``dump_state`` /
``dumped_task_id`` stay as the merge gate and idempotency basis.  v1 files
(no owner) and v2 files (seal metadata) keep reading — a v2 sealed deque
reads as an open deque with whatever items remain — and every write upgrades
to v3.  The per-branch capacity invariant (at most one active todo) is
removed: "modify = dequeue then enqueue" needs multiple active items to
coexist.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import subprocess

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.errors import ErrorCode
from asgs.local_store import LocalStore
from asgs.local_store.todo_deque import (
    CorruptTodoDequeError,
    LocalTodo,
    TodoDeque,
    TodoDequeError,
)
from asgs.project import ProjectContext, load_project_context
from asgs.todo.service import (
    BranchDequeView,
    branch_deque,
    branch_dequeue_todo,
    branch_enqueue_todo,
    finish_todo,
)
from tests.conftest import create_git_project

_NOW = "2026-08-13T12:00:00Z"

_MANIFEST = """schema: asgs-project/v1
project_id: 3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517
project_name: branch-todo
state_root: .agent-state
engine_version: 0.2.0
registry_revision: 1
"""


def _todo(record_id: str, **overrides: object) -> LocalTodo:
    data: dict[str, object] = {
        "id": record_id,
        "type": "Todo",
        "summary": f"Todo {record_id}",
        "status": "pending",
        "priority": "medium",
        "module_id": "module.alpha",
        "order_index": 0,
        "created_at": _NOW,
        "updated_at": _NOW,
    }
    data.update(overrides)
    return LocalTodo.from_data(data)


def _store(tmp_path: Path) -> LocalStore:
    return LocalStore(tmp_path / "state")


def _context(tmp_path: Path) -> ProjectContext:
    root = tmp_path / "project"
    (root / ".agent-state").mkdir(parents=True)
    (root / ".asgs.yaml").write_text(_MANIFEST, encoding="utf-8", newline="")
    return load_project_context(root)


# ---------------------------------------------------------------------------
# deque v3 write/read round-trip
# ---------------------------------------------------------------------------


def test_deque_v3_round_trip_persists_branch_finished_and_gate_flags(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    deque = TodoDeque(store)
    deque.set_owner_branch("feature/x")
    deque.enqueue(_todo("todo.a"))

    document = store.read_yaml("todos/deque.yaml")
    assert isinstance(document, Mapping)
    assert document["schema"] == "asgs-local-todo-deque/v3"
    assert document["owner_branch"] == "feature/x"
    assert document["finished_ids"] == []
    assert document["add_forbidden"] is False
    assert document["op_forbidden"] is False
    assert document["dump_state"] == "none"
    assert document["dumped_task_id"] is None
    assert isinstance(document["revision"], int)
    # The retired seal trio is not written.
    assert "seal_state" not in document
    assert "sealed_at" not in document
    assert "sealed_by_agent_profile_id" not in document

    rebuilt = TodoDeque(store)
    state = rebuilt.state()
    assert state.owner_branch == "feature/x"
    assert state.finished_ids == ()
    assert state.add_forbidden is False
    assert state.op_forbidden is False
    assert state.dump_state == "none"
    assert state.revision == document["revision"]
    assert rebuilt.head().id == "todo.a"


def test_deque_revision_bumps_on_every_document_write(tmp_path: Path) -> None:
    store = _store(tmp_path)
    deque = TodoDeque(store)
    deque.enqueue(_todo("todo.a"))
    first = deque.state().revision
    deque.enqueue(_todo("todo.b"))
    second = deque.state().revision
    deque.finish("todo.a")
    third = deque.state().revision

    assert first == 2
    assert second == first + 1
    assert third == second + 1  # finish appends in one document write


# ---------------------------------------------------------------------------
# v1/v2 read compatibility
# ---------------------------------------------------------------------------


def test_v1_deque_yaml_reads_with_defaults_and_upgrades_on_write(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.write_yaml(
        "todos/deque.yaml",
        {"schema": "asgs-local-todo-deque/v1", "ordered_ids": ["todo.a"], "head_index": 0},
    )
    store.write_yaml("todos/todo.a.yaml", _todo("todo.a").to_data())

    deque = TodoDeque(store)
    state = deque.state()

    assert [item.id for item in deque.all()] == ["todo.a"]
    assert state.owner_branch is None  # v1 has no owner: workspace/migration form
    assert state.finished_ids == ()
    assert state.add_forbidden is False
    assert state.op_forbidden is False
    assert state.dump_state == "none"
    assert state.revision == 1

    deque.enqueue(_todo("todo.b"))

    document = store.read_yaml("todos/deque.yaml")
    assert isinstance(document, Mapping)
    assert document["schema"] == "asgs-local-todo-deque/v3"
    assert document["owner_branch"] is None
    assert document["revision"] == 2


def test_v2_deque_yaml_reads_as_open_with_seal_metadata_ignored(tmp_path: Path) -> None:
    # A v2 sealed deque reads as an open deque with whatever items remain:
    # the new dump hard condition (todo empty) makes the old sealed state
    # unrepresentable, and the trajectory data already lives in the dump
    # receipt and the Task record — no migration, just read-compat + upgrade.
    store = _store(tmp_path)
    store.write_yaml(
        "todos/deque.yaml",
        {
            "schema": "asgs-local-todo-deque/v2",
            "ordered_ids": ["todo.a"],
            "head_index": 0,
            "revision": 3,
            "owner_branch": "feature/x",
            "seal_state": "sealed",
            "sealed_at": "2026-08-13T12:00:00Z",
            "sealed_by_agent_profile_id": "profile.one",
            "dump_state": "none",
            "dumped_task_id": None,
        },
    )
    store.write_yaml("todos/todo.a.yaml", _todo("todo.a").to_data())

    deque = TodoDeque(store)
    state = deque.state()

    assert "seal_state" not in state.__dataclass_fields__  # seal trio is gone
    assert state.owner_branch == "feature/x"
    assert state.finished_ids == ()
    assert state.add_forbidden is False
    assert state.op_forbidden is False
    assert state.dump_state == "none"
    assert [item.id for item in deque.all()] == ["todo.a"]  # sealed v2 reads as open

    deque.enqueue(_todo("todo.b"))

    document = store.read_yaml("todos/deque.yaml")
    assert isinstance(document, Mapping)
    assert document["schema"] == "asgs-local-todo-deque/v3"
    assert "seal_state" not in document
    assert document["finished_ids"] == []
    assert document["add_forbidden"] is False


def test_v2_dumped_deque_keeps_the_dump_mark(tmp_path: Path) -> None:
    # dump_state/dumped_task_id are the merge gate and idempotency basis and
    # survive the schema upgrade.
    store = _store(tmp_path)
    store.write_yaml(
        "todos/deque.yaml",
        {
            "schema": "asgs-local-todo-deque/v2",
            "ordered_ids": [],
            "head_index": 0,
            "revision": 4,
            "owner_branch": "feature/x",
            "seal_state": "sealed",
            "sealed_at": "2026-08-13T12:00:00Z",
            "sealed_by_agent_profile_id": None,
            "dump_state": "dumped",
            "dumped_task_id": "task.one",
        },
    )

    state = TodoDeque(store).state()

    assert state.dump_state == "dumped"
    assert state.dumped_task_id == "task.one"
    assert state.add_forbidden is False  # v2 had no gate flags; defaults are false


def test_unknown_deque_schema_is_still_corrupt(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.write_yaml(
        "todos/deque.yaml",
        {"schema": "asgs-local-todo-deque/v9", "ordered_ids": [], "head_index": 0},
    )

    with pytest.raises(CorruptTodoDequeError):
        TodoDeque(store).state()


# ---------------------------------------------------------------------------
# dump mark and gate flags
# ---------------------------------------------------------------------------


def test_mark_dumped_records_the_dump_and_is_self_checked(tmp_path: Path) -> None:
    store = _store(tmp_path)
    deque = TodoDeque(store)
    deque.enqueue(_todo("todo.a"))

    deque.mark_dumped("task.one")

    state = deque.state()
    assert state.dump_state == "dumped"
    assert state.dumped_task_id == "task.one"
    assert state.add_forbidden is True
    assert state.op_forbidden is True


def test_corrupt_dumped_deque_without_dumped_task_id_is_stable_error(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.write_yaml(
        "todos/deque.yaml",
        {
            "schema": "asgs-local-todo-deque/v3",
            "ordered_ids": [],
            "head_index": 0,
            "revision": 3,
            "owner_branch": "feature/x",
            "finished_ids": [],
            "add_forbidden": False,
            "op_forbidden": False,
            "dump_state": "dumped",
            "dumped_task_id": None,
        },
    )

    with pytest.raises(CorruptTodoDequeError):
        TodoDeque(store).state()


# ---------------------------------------------------------------------------
# branch deque service: multi-active deque, frozen gates, finish/delete
# ---------------------------------------------------------------------------


def test_branch_enqueue_allows_multiple_active_todos(tmp_path: Path) -> None:
    # The capacity rule (active <= 1) was removed: "modify = dequeue then
    # enqueue" and item splitting require multiple active items to coexist.
    context = _context(tmp_path)
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.a"))
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.b"))

    assert [item.id for item in TodoDeque(LocalStore(context.state_root)).all()] == [
        "todo.a",
        "todo.b",
    ]


def test_branch_enqueue_adopts_an_unowned_deque_as_the_branch(tmp_path: Path) -> None:
    context = _context(tmp_path)
    store = LocalStore(context.state_root)
    TodoDeque(store).enqueue(_todo("todo.a"))  # workspace form, one active todo

    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.b"))

    assert [item.id for item in TodoDeque(store).all()] == ["todo.a", "todo.b"]
    assert TodoDeque(store).state().owner_branch == "feature/x"


def test_branch_enqueue_rejects_a_frozen_deque(tmp_path: Path) -> None:
    context = _context(tmp_path)
    store = LocalStore(context.state_root)
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.a"))
    TodoDeque(store).mark_dumped("task.one")

    with pytest.raises(TodoDequeError) as caught:
        branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.b"))
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert "undo_finished" in str(caught.value)


def test_finish_todo_moves_an_active_item_to_the_trajectory(tmp_path: Path) -> None:
    context = _context(tmp_path)
    store = LocalStore(context.state_root)
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.a"))
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.b"))

    finished = finish_todo(context, branch="feature/x", todo_id="todo.a")

    assert finished.id == "todo.a"
    state = TodoDeque(store).state()
    assert state.ordered_ids == ("todo.b",)
    assert state.finished_ids == ("todo.a",)
    assert store.read_yaml("todos/finished/todo.a.yaml") is not None


def test_finish_todo_rejects_absent_or_frozen_items(tmp_path: Path) -> None:
    context = _context(tmp_path)
    store = LocalStore(context.state_root)
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.a"))
    finish_todo(context, branch="feature/x", todo_id="todo.a")

    with pytest.raises(TodoDequeError) as caught:
        finish_todo(context, branch="feature/x", todo_id="todo.a")
    assert caught.value.code is ErrorCode.RECORD_NOT_FOUND

    TodoDeque(store).mark_dumped("task.one")
    with pytest.raises(TodoDequeError) as caught:
        finish_todo(context, branch="feature/x", todo_id="todo.zz")
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_branch_dequeue_todo_deletes_an_active_item_whole(tmp_path: Path) -> None:
    context = _context(tmp_path)
    store = LocalStore(context.state_root)
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.a"))
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.b"))

    removed = branch_dequeue_todo(context, branch="feature/x", todo_id="todo.a")

    assert removed is not None
    assert removed.id == "todo.a"
    assert [item.id for item in TodoDeque(store).all()] == ["todo.b"]
    assert store.read_yaml("todos/todo.a.yaml") is None


def test_branch_dequeue_todo_absent_returns_none_and_frozen_rejects(tmp_path: Path) -> None:
    context = _context(tmp_path)
    store = LocalStore(context.state_root)
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.a"))

    assert branch_dequeue_todo(context, branch="feature/x", todo_id="todo.zz") is None

    TodoDeque(store).mark_dumped("task.one")
    with pytest.raises(TodoDequeError) as caught:
        branch_dequeue_todo(context, branch="feature/x", todo_id="todo.a")
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_split_path_dequeues_one_and_enqueues_many(tmp_path: Path) -> None:
    # "Item too big": dequeue one, enqueue several, finish all of them.
    context = _context(tmp_path)
    store = LocalStore(context.state_root)
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.big"))

    branch_dequeue_todo(context, branch="feature/x", todo_id="todo.big")
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.part.1"))
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.part.2"))
    finish_todo(context, branch="feature/x", todo_id="todo.part.1")
    finish_todo(context, branch="feature/x", todo_id="todo.part.2")

    state = TodoDeque(store).state()
    assert state.ordered_ids == ()
    assert state.finished_ids == ("todo.part.1", "todo.part.2")


def test_branch_deque_view_lists_todos_finished_and_gates(tmp_path: Path) -> None:
    context = _context(tmp_path)
    store = LocalStore(context.state_root)
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.a", status="active"))
    branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.b"))
    finish_todo(context, branch="feature/x", todo_id="todo.a")

    view = branch_deque(context, branch="feature/x")

    assert isinstance(view, BranchDequeView)
    assert view.branch == "feature/x"
    assert view.owner_branch == "feature/x"
    assert view.dump_state == "none"
    assert view.dumped_task_id is None
    assert view.add_forbidden is False
    assert view.op_forbidden is False
    assert [item.id for item in view.todos] == ["todo.b"]
    assert [item.id for item in view.finished] == ["todo.a"]
    assert view.finished[0].status == "active"

    TodoDeque(store).mark_dumped("task.one")
    dumped = branch_deque(context, branch="feature/x")
    assert dumped.dump_state == "dumped"
    assert dumped.dumped_task_id == "task.one"
    assert dumped.add_forbidden is True
    assert dumped.op_forbidden is True
    assert dumped.deque_revision > view.deque_revision


def test_branch_operations_reject_a_deque_owned_by_another_branch(tmp_path: Path) -> None:
    context = _context(tmp_path)
    store = LocalStore(context.state_root)
    deque = TodoDeque(store)
    deque.set_owner_branch("other/x")
    deque.enqueue(_todo("todo.a"))

    with pytest.raises(TodoDequeError) as caught:
        branch_deque(context, branch="feature/x")
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    with pytest.raises(TodoDequeError) as caught:
        finish_todo(context, branch="feature/x", todo_id="todo.a")
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    with pytest.raises(TodoDequeError) as caught:
        branch_dequeue_todo(context, branch="feature/x", todo_id="todo.a")
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    with pytest.raises(TodoDequeError) as caught:
        branch_enqueue_todo(context, branch="feature/x", todo=_todo("todo.b"))
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_branch_service_validates_argument_types(tmp_path: Path) -> None:
    context = _context(tmp_path)
    with pytest.raises(TypeError):
        branch_deque(context, branch="")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        branch_enqueue_todo(context, branch="feature/x", todo="not-a-todo")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        finish_todo(context, branch="feature/x", todo_id="")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        branch_dequeue_todo(context, branch="feature/x", todo_id="")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# import migration marks the deque with the current branch
# ---------------------------------------------------------------------------


_FIELD_TYPES = """version: 1
types:
  string:
    kind: string
  reference:
    kind: reference
  list_of_strings:
    kind: list
    item_kind: string
"""

_FIELDS = """version: 1
fields:
  id:
    type: string
  type:
    type: string
  summary:
    type: string
  status:
    type: string
  priority:
    type: string
  module_id:
    type: string
record_types:
  todo:
    required: [id, type, summary, status, priority, module_id]
    optional: []
"""


def _git(root: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", *arguments],
        cwd=root,
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="strict",
        text=True,
    )


def _install_todo_project(root: Path) -> None:
    state = root / ".agent-state"
    (state / "registry").mkdir(parents=True)
    (state / "registry" / "field-types.yaml").write_text(_FIELD_TYPES, encoding="utf-8")
    (state / "registry" / "fields.yaml").write_text(_FIELDS, encoding="utf-8")
    (state / "records" / "todos").mkdir(parents=True)
    for record_id, status in (
        ("todo.alpha", "pending"),
        ("todo.beta", "active"),
        ("todo.gamma", "done"),
    ):
        (state / "records" / "todos" / f"{record_id}.yaml").write_text(
            yaml.safe_dump(
                {
                    "id": record_id,
                    "type": "todo",
                    "summary": f"Todo {record_id}",
                    "status": status,
                    "priority": "medium",
                    "module_id": "module.a",
                },
                sort_keys=False,
            ),
            encoding="utf-8",
            newline="",
        )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "install todo records")


def test_import_marks_the_deque_with_the_current_branch(tmp_path: Path) -> None:
    from asgs.todo import import_todo_migration
    from asgs.workspaces import WorkspaceCatalog

    root = create_git_project(tmp_path, "todo-project", project_name="todo-project")
    _install_todo_project(root)
    context = load_project_context(root)
    catalog = WorkspaceCatalog(tmp_path / "catalog" / "workspaces.yaml")
    workspace = catalog.attach(root)

    import_todo_migration(
        context, catalog, workspace_id=workspace.workspace_id, request_id="import-1"
    )

    current_branch = subprocess.run(
        ["git", "branch", "--show-current"],
        cwd=root,
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="strict",
        text=True,
    ).stdout.strip()
    state = TodoDeque(LocalStore(context.state_root)).state()
    assert state.owner_branch == current_branch
    assert state.finished_ids == ()
    assert state.add_forbidden is False
    assert state.op_forbidden is False
    assert state.dump_state == "none"
    assert state.revision >= 3  # three migrated todos, each write bumps the revision
