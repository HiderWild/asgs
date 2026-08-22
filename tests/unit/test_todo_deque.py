"""Ordered local Todo deque contracts (Phase 2 Task 2).

``TodoDeque(store)`` is an ordered, LocalStore-persisted queue.  The deque
order is the core invariant: ``all()`` reflects deque.yaml ``ordered_ids``,
``head()`` is the front, and every mutation self-checks the invariant before
returning.  Schema v3 adds the pure-append ``finished`` list (``finish``
moves an active item into ``todos/finished/{id}.yaml`` exactly once; no write
path ever touches a finished item again) and the ``add_forbidden`` /
``op_forbidden`` gate flags, set only by the dump and cleared only by the
undo.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest

from asgs.errors import ErrorCode
from asgs.local_store import LocalStore
from asgs.local_store.todo_deque import (
    CorruptTodoDequeError,
    LocalTodo,
    TodoDeque,
    TodoDequeError,
)

_NOW = "2026-08-13T12:00:00Z"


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


def _deque(tmp_path: Path) -> TodoDeque:
    return TodoDeque(LocalStore(tmp_path / "state"))


def test_enqueue_appends_to_tail_in_deque_order(tmp_path: Path) -> None:
    deque = _deque(tmp_path)
    deque.enqueue(_todo("todo.a"))
    deque.enqueue(_todo("todo.b"))
    deque.enqueue(_todo("todo.c"))

    assert [item.id for item in deque.all()] == ["todo.a", "todo.b", "todo.c"]
    assert deque.head() is not None
    assert deque.head().id == "todo.a"


def test_dequeue_removes_by_id_and_moves_head(tmp_path: Path) -> None:
    deque = _deque(tmp_path)
    deque.enqueue(_todo("todo.a"))
    deque.enqueue(_todo("todo.b"))
    deque.enqueue(_todo("todo.c"))

    removed = deque.dequeue("todo.b")

    assert removed is not None
    assert removed.id == "todo.b"
    assert [item.id for item in deque.all()] == ["todo.a", "todo.c"]
    assert deque.head().id == "todo.a"

    front = deque.dequeue("todo.a")
    assert front is not None
    assert front.id == "todo.a"
    assert deque.head().id == "todo.c"


def test_dequeue_absent_todo_returns_none(tmp_path: Path) -> None:
    deque = _deque(tmp_path)
    deque.enqueue(_todo("todo.a"))

    assert deque.dequeue("todo.zz") is None
    assert [item.id for item in deque.all()] == ["todo.a"]


def test_finish_moves_active_todo_into_the_append_only_list(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "state")
    deque = TodoDeque(store)
    deque.enqueue(_todo("todo.a"))
    deque.enqueue(_todo("todo.b"))

    finished = deque.finish("todo.a")

    assert finished.id == "todo.a"
    assert [item.id for item in deque.all()] == ["todo.b"]
    assert [item.id for item in deque.finished()] == ["todo.a"]
    state = deque.state()
    assert state.finished_ids == ("todo.a",)
    assert state.ordered_ids == ("todo.b",)
    # The finished item file exists at its append-only location and the
    # active file is gone.
    stored = store.read_yaml("todos/finished/todo.a.yaml")
    assert isinstance(stored, Mapping)
    assert stored["id"] == "todo.a"
    assert store.read_yaml("todos/todo.a.yaml") is None


def test_finish_refreshes_updated_at_and_freezes_the_item(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "state")
    deque = TodoDeque(store)
    deque.enqueue(_todo("todo.a", updated_at=_NOW))

    finished = deque.finish("todo.a")

    assert finished.updated_at != _NOW  # refreshed to the finish moment
    stored = store.read_yaml("todos/finished/todo.a.yaml")
    assert isinstance(stored, Mapping)
    assert stored["updated_at"] == finished.updated_at
    # The written content is exactly the finish moment's content: no write
    # path reaches the finished item again.
    rebuilt = TodoDeque(LocalStore(tmp_path / "state"))
    assert rebuilt.finished()[0] == finished


def test_finish_absent_todo_raises_stable_error(tmp_path: Path) -> None:
    deque = _deque(tmp_path)
    deque.enqueue(_todo("todo.a"))
    deque.finish("todo.a")

    # A finished id is no longer active: a second finish is a stable
    # RECORD_NOT_FOUND, never a rewrite.
    with pytest.raises(TodoDequeError) as caught:
        deque.finish("todo.a")
    assert caught.value.code is ErrorCode.RECORD_NOT_FOUND
    with pytest.raises(TodoDequeError) as caught:
        deque.finish("todo.zz")
    assert caught.value.code is ErrorCode.RECORD_NOT_FOUND


def test_finished_ids_can_be_reused_after_finish(tmp_path: Path) -> None:
    # An id is free to re-enter the active deque once it left it: the active
    # file is written anew while the frozen trajectory entry stays untouched.
    store = LocalStore(tmp_path / "state")
    deque = TodoDeque(store)
    deque.enqueue(_todo("todo.a", summary="first"))
    deque.finish("todo.a")
    deque.enqueue(_todo("todo.a", summary="second"))

    assert [item.id for item in deque.all()] == ["todo.a"]
    assert [item.id for item in deque.finished()] == ["todo.a"]
    assert deque.all()[0].summary == "second"
    assert deque.finished()[0].summary == "first"  # the frozen entry never changes
    active = store.read_yaml("todos/todo.a.yaml")
    frozen = store.read_yaml("todos/finished/todo.a.yaml")
    assert isinstance(active, Mapping) and isinstance(frozen, Mapping)
    assert active["summary"] == "second"
    assert frozen["summary"] == "first"


def test_finished_todos_append_in_finish_order(tmp_path: Path) -> None:
    deque = _deque(tmp_path)
    deque.enqueue(_todo("todo.a"))
    deque.enqueue(_todo("todo.b"))
    deque.enqueue(_todo("todo.c"))
    deque.finish("todo.b")
    deque.finish("todo.a")

    assert [item.id for item in deque.finished()] == ["todo.b", "todo.a"]


def test_mark_dumped_freezes_the_deque_and_is_idempotent(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "state")
    deque = TodoDeque(store)
    deque.enqueue(_todo("todo.a"))

    deque.mark_dumped("task.one")

    state = deque.state()
    assert state.dump_state == "dumped"
    assert state.dumped_task_id == "task.one"
    assert state.add_forbidden is True
    assert state.op_forbidden is True
    revision = state.revision

    deque.mark_dumped("task.one")  # idempotent: no rewrite

    assert deque.state().revision == revision

    with pytest.raises(TodoDequeError) as caught:
        deque.mark_dumped("task.two")
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_mark_undumped_restores_append_and_operate_rights(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "state")
    deque = TodoDeque(store)
    deque.enqueue(_todo("todo.a"))
    deque.finish("todo.a")
    deque.mark_dumped("task.one")

    deque.mark_undumped()

    state = deque.state()
    assert state.dump_state == "none"
    assert state.dumped_task_id is None
    assert state.add_forbidden is False
    assert state.op_forbidden is False
    # The trajectory stays frozen: only the append right is restored.
    assert [item.id for item in deque.finished()] == ["todo.a"]
    deque.enqueue(_todo("todo.b"))
    assert [item.id for item in deque.all()] == ["todo.b"]


def test_mark_undumped_of_an_undumped_deque_raises(tmp_path: Path) -> None:
    deque = _deque(tmp_path)

    with pytest.raises(TodoDequeError) as caught:
        deque.mark_undumped()
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_op_forbidden_rejects_all_active_mutations(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "state")
    deque = TodoDeque(store)
    deque.enqueue(_todo("todo.a"))
    deque.mark_dumped("task.one")

    with pytest.raises(TodoDequeError) as caught:
        deque.enqueue(_todo("todo.b"))
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    with pytest.raises(TodoDequeError) as caught:
        deque.dequeue("todo.a")
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    with pytest.raises(TodoDequeError) as caught:
        deque.finish("todo.a")
    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_deque_persists_across_reconstruction(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "state")
    TodoDeque(store).enqueue(_todo("todo.a", order_index=2))
    TodoDeque(store).enqueue(_todo("todo.b", order_index=1))
    TodoDeque(store).finish("todo.a")

    rebuilt = TodoDeque(LocalStore(tmp_path / "state"))

    assert [item.id for item in rebuilt.all()] == ["todo.b"]
    assert [item.id for item in rebuilt.finished()] == ["todo.a"]
    assert rebuilt.finished()[0].order_index == 2
    assert rebuilt.all()[0].order_index == 1


def test_empty_deque_has_none_head(tmp_path: Path) -> None:
    deque = _deque(tmp_path)

    assert deque.all() == ()
    assert deque.finished() == ()
    assert deque.head() is None


def test_missing_todo_file_raises_stable_corrupt_error(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "state")
    deque = TodoDeque(store)
    deque.enqueue(_todo("todo.a"))

    # Simulate a torn local area: the id is still listed but its file is gone.
    store.delete("todos/todo.a.yaml")

    with pytest.raises(CorruptTodoDequeError):
        deque.all()


def test_missing_finished_file_raises_stable_corrupt_error(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "state")
    deque = TodoDeque(store)
    deque.enqueue(_todo("todo.a"))
    deque.finish("todo.a")

    # Simulate a torn local area: the finished id is listed but its file is
    # gone — every finished read surfaces a stable error.
    store.delete("todos/finished/todo.a.yaml")

    with pytest.raises(CorruptTodoDequeError):
        deque.finished()


def test_corrupt_deque_yaml_raises_stable_corrupt_error(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "state")
    store.write_yaml(
        "todos/deque.yaml",
        {"schema": "asgs-local-todo-deque/v1", "ordered_ids": "not-a-list", "head_index": 0},
    )

    with pytest.raises(CorruptTodoDequeError):
        TodoDeque(store).all()


def test_local_todo_rejects_unknown_status_on_construction() -> None:
    with pytest.raises(ValueError):
        _todo("todo.x", status="bogus")
    with pytest.raises(ValueError):
        _todo("todo.x", priority="bogus")


def test_deque_writes_are_atomic_mapping_documents(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "state")
    TodoDeque(store).enqueue(_todo("todo.a"))
    TodoDeque(store).finish("todo.a")

    deque_document = store.read_yaml("todos/deque.yaml")
    assert isinstance(deque_document, Mapping)
    assert deque_document["schema"] == "asgs-local-todo-deque/v3"
    assert deque_document["ordered_ids"] == []
    assert deque_document["finished_ids"] == ["todo.a"]
    assert deque_document["head_index"] == 0
    assert deque_document["owner_branch"] is None  # unowned = workspace/migration form
    assert deque_document["add_forbidden"] is False
    assert deque_document["op_forbidden"] is False
    assert deque_document["dump_state"] == "none"


def test_finished_list_has_no_mutation_path(tmp_path: Path) -> None:
    # The append-only invariant is structural: no public method can rewrite
    # or remove a finished item — the only "finished" surface is the read
    # accessor, and the retired direct-edit methods are gone.
    deque = _deque(tmp_path)
    public = [name for name in dir(deque) if not name.startswith("_")]
    assert [name for name in public if "finished" in name] == ["finished"]
    for retired in ("set_status", "reorder", "seal", "unseal"):
        assert not hasattr(deque, retired)
