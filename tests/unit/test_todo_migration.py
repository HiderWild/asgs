"""Legacy Git Todo migration service contracts (Phase 2 Task 2).

The migration previews the v1 ``todo`` records, imports the valid ones into a
local ``TodoDeque`` in a single idempotent pass, marks local ``state.yaml``
with ``migration: {todo_imported: true}``, and flips ``project_todos`` to read
the local deque.  The v1 Git records stay read-compatible only inside the
pre-import retirement window (Todo boundary Step D): once imported, the local
branch deque is the only ``project_todos`` read source — including a dumped
deque — and the v1 Git records become read-only history.
"""

from __future__ import annotations

from pathlib import Path
import subprocess
from uuid import UUID

import pytest
import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.local_store import LocalStore
from asgs.local_store.todo_deque import TodoDeque
from asgs.project import ProjectContext, ProjectManifest, load_project_context
from asgs.records import LoadedRecord, RecordSet
from asgs.schema.models import Registry
from asgs.todo import (
    TodoImportResult,
    TodoMigrationItem,
    TodoPreviewResult,
    import_todo_migration,
    preview_todo_migration,
)
from asgs.todo.service import finish_todo
from asgs.visualization.git_snapshot import CommittedProjectSnapshot, CommittedSnapshotMeta
from asgs.visualization.projection_v2 import project_todos
from asgs.workspaces import Workspace, WorkspaceCatalog
from tests.conftest import create_git_project

_PROJECT_ID = UUID("3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517")
_WORKSPACE_ID = UUID("550e8400-e29b-41d4-a716-446655440000")
_COMMIT_ID = "a" * 40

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
    records = [
        ("todo.alpha", "pending", "low", "module.a"),
        ("todo.beta", "active", "high", "module.b"),
        ("todo.gamma", "done", "medium", "module.c"),
        ("todo.bad", "completed", "critical", "module.x"),
    ]
    for record_id, status, priority, module_id in records:
        (state / "records" / "todos" / f"{record_id}.yaml").write_text(
            yaml.safe_dump(
                {
                    "id": record_id,
                    "type": "todo",
                    "summary": f"Todo {record_id}",
                    "status": status,
                    "priority": priority,
                    "module_id": module_id,
                },
                sort_keys=False,
            ),
            encoding="utf-8",
            newline="",
        )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "install todo records")


def _todo_project(tmp_path: Path) -> tuple[Path, ProjectContext, WorkspaceCatalog, Workspace]:
    root = create_git_project(tmp_path, "todo-project", project_name="todo-project")
    _install_todo_project(root)
    context = load_project_context(root)
    catalog = WorkspaceCatalog(tmp_path / "catalog" / "workspaces.yaml")
    workspace = catalog.attach(root)
    return root, context, catalog, workspace


def _snapshot(records: tuple[LoadedRecord, ...] = ()) -> CommittedProjectSnapshot:
    return CommittedProjectSnapshot(
        meta=CommittedSnapshotMeta(
            asgs_version="0.2.0",
            project_id=_PROJECT_ID,
            workspace_id=_WORKSPACE_ID,
            commit_id=_COMMIT_ID,
            commit_short_id=_COMMIT_ID[:12],
            commit_subject="Committed fixture",
            branch="main",
        ),
        project_name="Committed fixture",
        manifest=ProjectManifest(
            schema="asgs-project/v1",
            project_id=_PROJECT_ID,
            project_name="Committed fixture",
            state_root=".agent-state",
            engine_version="0.2.0",
            registry_revision=1,
        ),
        registry=Registry({}, {}, {}),
        records=RecordSet({record.record_id: record for record in records}),
    )


def _todo_record(
    record_id: str, status: object = "pending", priority: object = "medium"
) -> LoadedRecord:
    return LoadedRecord(
        record_id=record_id,
        type="todo",
        repo_path=f".agent-state/records/todos/{record_id}.yaml",
        data={
            "id": record_id,
            "type": "todo",
            "summary": f"Todo {record_id}",
            "status": status,
            "priority": priority,
            "module_id": f"module.{record_id}",
        },
        raw_bytes=b"",
    )


def _import(
    context: ProjectContext, catalog: WorkspaceCatalog, workspace: Workspace, request_id: str
) -> TodoImportResult:
    return import_todo_migration(
        context, catalog, workspace_id=workspace.workspace_id, request_id=request_id
    )


# ---------------------------------------------------------------------------
# preview
# ---------------------------------------------------------------------------


def test_preview_classifies_migratable_and_rejected_without_writing(tmp_path: Path) -> None:
    root, context, catalog, _workspace = _todo_project(tmp_path)
    store = LocalStore(context.state_root)

    result = preview_todo_migration(context, catalog)

    assert isinstance(result, TodoPreviewResult)
    assert result.total == 4
    assert [item.id for item in result.importable] == [
        "todo.alpha",
        "todo.beta",
        "todo.gamma",
    ]
    assert [failure.id for failure in result.rejected] == ["todo.bad"]
    assert result.rejected[0].reason == "invalid_status"
    # preview must never write: no local area is created.
    assert TodoDeque(store).all() == ()
    assert not (root / ".agent-state" / "local" / "state.yaml").exists()


def test_preview_maps_every_importable_field(tmp_path: Path) -> None:
    _root, context, catalog, _workspace = _todo_project(tmp_path)

    result = preview_todo_migration(context, catalog)

    by_id = {item.id: item for item in result.importable}
    assert by_id["todo.alpha"].summary == "Todo todo.alpha"
    assert by_id["todo.alpha"].status == "pending"
    assert by_id["todo.alpha"].priority == "low"
    assert by_id["todo.alpha"].module_id == "module.a"
    assert by_id["todo.beta"].status == "active"


# ---------------------------------------------------------------------------
# import + idempotency
# ---------------------------------------------------------------------------


def test_import_enqueues_valid_todos_and_sets_migration_flag(tmp_path: Path) -> None:
    root, context, catalog, workspace = _todo_project(tmp_path)
    store = LocalStore(context.state_root)

    result = _import(context, catalog, workspace, "import-1")

    assert result.already_imported is False
    assert result.total == 4
    assert [item.id for item in result.imported] == [
        "todo.alpha",
        "todo.beta",
        "todo.gamma",
    ]
    assert [failure.id for failure in result.rejected] == ["todo.bad"]
    assert [item.id for item in TodoDeque(store).all()] == [
        "todo.alpha",
        "todo.beta",
        "todo.gamma",
    ]
    state = store.read_state_document()
    migration = state["migration"]
    assert isinstance(migration, dict)
    assert migration["todo_imported"] is True
    assert (root / ".agent-state" / "local" / "state.yaml").exists()


def test_import_is_idempotent_for_same_request_id(tmp_path: Path) -> None:
    _root, context, catalog, workspace = _todo_project(tmp_path)
    store = LocalStore(context.state_root)

    first = _import(context, catalog, workspace, "import-1")
    second = _import(context, catalog, workspace, "import-1")

    assert first.already_imported is False
    assert second.already_imported is True
    # the repeated call returns the original result payload without re-enqueueing.
    assert second.total == first.total
    assert second.imported == first.imported
    assert second.rejected == first.rejected
    assert second.request_id == first.request_id
    assert [item.id for item in TodoDeque(store).all()] == [
        "todo.alpha",
        "todo.beta",
        "todo.gamma",
    ]


def test_import_rejects_repeated_enqueue_across_different_request_ids(tmp_path: Path) -> None:
    _root, context, catalog, workspace = _todo_project(tmp_path)
    store = LocalStore(context.state_root)

    _import(context, catalog, workspace, "import-1")
    later = _import(context, catalog, workspace, "import-2")

    assert later.already_imported is True
    assert len(TodoDeque(store).all()) == 3


def test_import_validates_command_identity(tmp_path: Path) -> None:
    _root, context, catalog, _workspace = _todo_project(tmp_path)

    with pytest.raises(TypeError):
        import_todo_migration(context, catalog, workspace_id="not-a-uuid", request_id="x")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        import_todo_migration(context, catalog, workspace_id=UUID("0" * 32), request_id="")


def test_import_unknown_workspace_raises_stable_error(tmp_path: Path) -> None:
    _root, context, catalog, _workspace = _todo_project(tmp_path)

    with pytest.raises(AsgsError) as caught:
        import_todo_migration(context, catalog, workspace_id=UUID("0" * 32), request_id="import-1")

    assert (
        caught.value.code is ErrorCode.WORKSPACE_NOT_FOUND
        or caught.value.code is ErrorCode.INVALID_WORKSPACE
    )


def test_import_result_item_carries_deque_order_index(tmp_path: Path) -> None:
    _root, context, catalog, workspace = _todo_project(tmp_path)

    result = _import(context, catalog, workspace, "import-1")

    assert [(item.id, item.order_index) for item in result.imported] == [
        ("todo.alpha", 0),
        ("todo.beta", 1),
        ("todo.gamma", 2),
    ]
    assert isinstance(result.imported[0], TodoMigrationItem)


# ---------------------------------------------------------------------------
# read-source switch
# ---------------------------------------------------------------------------


def test_project_todos_reads_local_deque_when_migration_flag_set(tmp_path: Path) -> None:
    _root, context, catalog, workspace = _todo_project(tmp_path)
    store = LocalStore(context.state_root)
    _import(context, catalog, workspace, "import-1")
    # Reorder the deque (dequeue then enqueue — the only modify path) so
    # local order visibly differs from the v1 id order.
    deque = TodoDeque(store)
    alpha = deque.all()[0]
    deque.dequeue("todo.alpha")
    deque.enqueue(alpha)
    snapshot = _snapshot(
        (
            _todo_record("todo.alpha"),
            _todo_record("todo.beta"),
            _todo_record("todo.gamma"),
        )
    )

    switched = project_todos(snapshot, local_store=store)

    assert [item.id for item in switched.todos] == ["todo.beta", "todo.gamma", "todo.alpha"]
    assert switched.todos[0].status == "active"


def test_project_todos_reads_v1_records_when_flag_clear(tmp_path: Path) -> None:
    _root, context, catalog, workspace = _todo_project(tmp_path)
    store = LocalStore(context.state_root)
    _import(context, catalog, workspace, "import-1")
    store.write_state_field("migration", {})
    snapshot = _snapshot(
        (
            _todo_record("todo.beta"),
            _todo_record("todo.alpha"),
        )
    )

    legacy = project_todos(snapshot, local_store=store)

    assert [item.id for item in legacy.todos] == ["todo.alpha", "todo.beta"]
    assert legacy.todos[0].status == "pending"


def test_project_todos_switches_back_when_flag_cleared_after_reorder(tmp_path: Path) -> None:
    _root, context, catalog, workspace = _todo_project(tmp_path)
    store = LocalStore(context.state_root)
    _import(context, catalog, workspace, "import-1")
    deque = TodoDeque(store)
    alpha = deque.all()[0]
    deque.dequeue("todo.alpha")
    deque.enqueue(alpha)
    store.write_state_field("migration", {})
    snapshot = _snapshot((_todo_record("todo.alpha"), _todo_record("todo.beta")))

    legacy = project_todos(snapshot, local_store=store)

    assert [item.id for item in legacy.todos] == ["todo.alpha", "todo.beta"]


def test_legacy_todo_records_remain_read_compatible_under_new_source(tmp_path: Path) -> None:
    _root, context, catalog, workspace = _todo_project(tmp_path)
    store = LocalStore(context.state_root)
    _import(context, catalog, workspace, "import-1")
    snapshot = _snapshot(
        (
            _todo_record("todo.alpha", status="pending"),
            _todo_record("todo.beta", status="active"),
        )
    )

    # Inside the pre-import retirement window (no local store, or the
    # migration flag explicitly cleared) the projection keeps reading the
    # committed v1 records — the v1 read path is removed only once the
    # migration has been imported.
    legacy = project_todos(snapshot)
    assert [item.id for item in legacy.todos] == ["todo.alpha", "todo.beta"]
    assert {item.status for item in legacy.todos} == {"pending", "active"}
    store.write_state_field("migration", {})
    still_legacy = project_todos(snapshot, local_store=store)
    assert [item.id for item in still_legacy.todos] == ["todo.alpha", "todo.beta"]


def test_project_todos_reads_the_branch_deque_after_import(tmp_path: Path) -> None:
    _root, context, catalog, workspace = _todo_project(tmp_path)
    store = LocalStore(context.state_root)
    _import(context, catalog, workspace, "import-1")
    deque = TodoDeque(store)
    owner = deque.state().owner_branch
    assert owner  # the imported deque is marked with the current branch owner.
    finish_todo(context, branch=owner, todo_id="todo.alpha")
    snapshot = _snapshot(
        (
            _todo_record("todo.alpha", status="pending"),
            _todo_record("todo.beta", status="active"),
        )
    )

    # The local branch deque is the only read source once imported: finished
    # items leave the active projection (they live only in the local
    # trajectory), and the v1 Git records no longer appear in this read
    # source.
    switched = project_todos(snapshot, local_store=store)
    assert [item.id for item in switched.todos] == ["todo.beta", "todo.gamma"]
    assert deque.state().finished_ids == ("todo.alpha",)
    assert deque.state().dump_state == "none"
