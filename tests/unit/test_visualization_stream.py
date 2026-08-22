"""Streaming committed-snapshot contracts: incremental records and SSE events."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from uuid import UUID

import httpx
import pytest
import yaml  # type: ignore[import-untyped]

from asgs.local_store import LocalStore
from asgs.local_store.todo_deque import LocalTodo, TodoDeque
from asgs.project import ProjectManifest
from asgs.records import LoadedRecord, RecordSet
from asgs.schema.models import Registry
from asgs.visualization import api
from asgs.visualization.git_snapshot import (
    CommittedProjectSnapshot,
    CommittedProjectSnapshotLoader,
    CommittedSnapshotMeta,
    StreamEvent,
    _SnapshotHeader,
)
from asgs.visualization.models_v2 import ServiceMetaV2
from asgs.visualization.projection_v2 import project_resource, project_stream_item
from asgs.visualization.service_v2 import VisualizationServiceV2
from asgs.workspaces import Workspace

_PROJECT_ID = UUID("3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517")
_WORKSPACE_ID = UUID("550e8400-e29b-41d4-a716-446655440000")
_STATE_ROOT = ".agent-state"
_COMMIT_ID = "a" * 40


def _manifest() -> bytes:
    return yaml.safe_dump(
        {
            "schema": "asgs-project/v1",
            "project_id": str(_PROJECT_ID),
            "project_name": "committed fixture",
            "state_root": _STATE_ROOT,
            "engine_version": "0.2.0",
            "registry_revision": 1,
        },
        sort_keys=True,
    ).encode("utf-8")


class FakeGit:
    """A fixed committed tree that answers every git command the loader issues."""

    def __init__(self) -> None:
        self.commit_id = _COMMIT_ID
        self.branch = "main"
        self.subject = "committed fixture"
        self.blobs = {
            ".asgs.yaml": _manifest(),
            f"{_STATE_ROOT}/registry/field-types.yaml": (
                b"version: 1\ntypes:\n  string:\n    kind: string\n"
                b"  reference:\n    kind: reference\n"
            ),
            f"{_STATE_ROOT}/registry/fields.yaml": (
                b"version: 1\nfields:\n  id:\n    type: string\n  type:\n    type: string\n"
                b"  summary:\n    type: string\n  status:\n    type: string\n"
                b"record_types:\n  plan:\n    required: [id, type, summary, status]\n"
                b"    optional: []\n  task:\n    required: [id, type, summary, status]\n"
                b"    optional: []\n"
            ),
            f"{_STATE_ROOT}/records/plans/plan.example.yaml": (
                b"id: plan.example\ntype: plan\nsummary: Example plan\nstatus: active\n"
            ),
            f"{_STATE_ROOT}/records/tasks/task.example.yaml": (
                b"id: task.example\ntype: task\nsummary: Committed task\nstatus: active\n"
            ),
        }

    def __call__(self, _root: Path, *arguments: str) -> bytes:
        if arguments == ("rev-parse", "--verify", "HEAD^{commit}"):
            return f"{self.commit_id}\n".encode("ascii")
        if arguments == ("branch", "--show-current"):
            return f"{self.branch}\n".encode("utf-8")
        if arguments == ("show", "-s", "--format=%s", self.commit_id):
            return f"{self.subject}\n".encode("utf-8")
        if arguments[0] == "ls-tree":
            return self._tree(arguments)
        if arguments[0] == "show":
            _commit, repo_path = arguments[1].split(":", maxsplit=1)
            return self.blobs[repo_path]
        raise AssertionError(f"unexpected Git command: {arguments!r}")

    def _tree(self, arguments: tuple[str, ...]) -> bytes:
        repo_path = arguments[arguments.index("--") + 1]
        prefix = repo_path.rstrip("/") + "/"
        paths = sorted(path for path in self.blobs if path == repo_path or path.startswith(prefix))
        entries = [f"100644 blob {self.commit_id}\t{path}".encode("utf-8") for path in paths]
        return b"\0".join(entries) + b"\0"


def _workspace() -> Workspace:
    return Workspace(
        project_id=_PROJECT_ID,
        workspace_id=_WORKSPACE_ID,
        project_name="committed fixture",
        branch="main",
        root=Path("repo"),
    )


class FakeCatalog:
    def get(self, project_id: UUID, workspace_id: UUID) -> Workspace:
        return _workspace()


def test_stream_snapshot_yields_the_header_then_every_record() -> None:
    loader = CommittedProjectSnapshotLoader(run_git=FakeGit())

    events = list(loader.stream_snapshot(_workspace()))

    kinds = [kind for kind, _value in events]
    assert kinds[0] == "header"
    assert set(kinds[1:]) == {"record"}
    header = events[0][1]
    assert isinstance(header, _SnapshotHeader)
    assert header.meta.commit_id == _COMMIT_ID
    assert header.meta.branch == "main"
    records = [value for kind, value in events if kind == "record"]
    assert [record.record_id for record in records] == ["plan.example", "task.example"]


def test_load_agrees_with_streaming_records() -> None:
    loader = CommittedProjectSnapshotLoader(run_git=FakeGit())

    snapshot = loader.load(_workspace())

    assert set(snapshot.records.by_id) == {"plan.example", "task.example"}
    assert snapshot.records.by_id["plan.example"].type == "plan"


def test_project_stream_item_filters_by_resource() -> None:
    record = LoadedRecord(
        "plan.example",
        "plan",
        "path/plan.example.yaml",
        {"id": "plan.example", "type": "plan", "summary": "x", "status": "active"},
        b"plan",
    )

    assert project_stream_item(record, "plans") is not None
    assert project_stream_item(record, "todos") is None
    assert project_stream_item(record, "overview") is not None


def test_project_resource_dispatches_the_done_payload() -> None:
    loader = CommittedProjectSnapshotLoader(run_git=FakeGit())
    snapshot = loader.load(_workspace())

    plans = project_resource(snapshot, "plans")
    assert [plan.id for plan in plans.plans] == ["plan.example"]

    overview = project_resource(snapshot, "overview")
    assert overview.summary.active_plan_count == 1
    assert overview.summary.current_task_count == 1


def test_stream_resource_yields_header_item_done() -> None:
    service = VisualizationServiceV2(
        FakeCatalog(), loader=CommittedProjectSnapshotLoader(run_git=FakeGit())
    )

    events = list(service.stream_resource(_PROJECT_ID, _WORKSPACE_ID, "plans"))

    assert events[0]["type"] == "header"
    items = [event for event in events if event["type"] == "item"]
    assert [event["id"] for event in items] == ["plan.example"]
    done = events[-1]
    assert done["type"] == "done"
    assert done["payload"]["plans"][0]["id"] == "plan.example"


def test_stream_resource_filters_by_resource_type() -> None:
    service = VisualizationServiceV2(
        FakeCatalog(), loader=CommittedProjectSnapshotLoader(run_git=FakeGit())
    )

    events = list(service.stream_resource(_PROJECT_ID, _WORKSPACE_ID, "todos"))

    assert all(event["type"] != "item" for event in events)
    assert events[-1]["type"] == "done"


class _FakeStreamServiceV2:
    meta = ServiceMetaV2(asgs_version="0.2.0")

    def stream_resource(self, _project_id: UUID, _workspace_id: UUID, resource: str) -> object:
        assert resource == "plans"
        yield {"type": "header", "meta": {"asgs_version": "0.2.0"}, "project_name": "x"}
        yield {
            "type": "item",
            "record_type": "plan",
            "id": "plan.example",
            "item": {"id": "plan.example", "summary": "Example plan", "status": "active"},
        }
        yield {
            "type": "done",
            "meta": {"asgs_version": "0.2.0"},
            "payload": {
                "meta": {"asgs_version": "0.2.0"},
                "plans": [{"id": "plan.example", "summary": "Example plan", "status": "active"}],
            },
        }


@pytest.mark.asyncio
async def test_stream_endpoint_emits_sse_events() -> None:
    app = api.create_app(object(), service_v2=_FakeStreamServiceV2())
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(
            f"/api/v2/repositories/{_PROJECT_ID}/worktrees/{_WORKSPACE_ID}/plans/stream"
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert 'data: {"type":"header"' in response.text
    assert 'data: {"type":"item"' in response.text
    assert 'data: {"type":"done"' in response.text


@pytest.mark.asyncio
async def test_stream_endpoint_rejects_unknown_resources() -> None:
    app = api.create_app(object(), service_v2=_FakeStreamServiceV2())
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(
            f"/api/v2/repositories/{_PROJECT_ID}/worktrees/{_WORKSPACE_ID}/bogus/stream"
        )

    assert response.status_code == 404


def _committed_v1_todo() -> LoadedRecord:
    return LoadedRecord(
        record_id="todo.v1",
        type="todo",
        repo_path=".agent-state/records/todos/todo.v1.yaml",
        data={
            "id": "todo.v1",
            "type": "todo",
            "summary": "Committed v1 todo",
            "status": "pending",
            "priority": "high",
            "module_id": "module.alpha",
        },
        raw_bytes=b"",
    )


def _deque_window_snapshot() -> CommittedProjectSnapshot:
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
        project_name="committed fixture",
        manifest=ProjectManifest(
            schema="asgs-project/v1",
            project_id=_PROJECT_ID,
            project_name="committed fixture",
            state_root=_STATE_ROOT,
            engine_version="0.2.0",
            registry_revision=1,
        ),
        registry=Registry({}, {}, {}),
        records=RecordSet({"todo.v1": _committed_v1_todo()}),
    )


class DequeWindowLoader:
    """A snapshot loader whose committed state and working-tree local area differ."""

    def __init__(self, snapshot: CommittedProjectSnapshot) -> None:
        self.snapshot = snapshot

    def load(self, workspace: Workspace) -> CommittedProjectSnapshot:
        return self.snapshot

    def stream_snapshot(self, workspace: Workspace) -> Iterator[StreamEvent]:
        yield (
            "header",
            _SnapshotHeader(
                meta=self.snapshot.meta,
                project_name=self.snapshot.project_name,
                manifest=self.snapshot.manifest,
                registry=self.snapshot.registry,
                records_root=f"{_STATE_ROOT}/records",
            ),
        )
        for record in self.snapshot.records.by_id.values():
            yield ("record", record)

    def read_manifest(self, workspace: Workspace) -> ProjectManifest:
        return self.snapshot.manifest


class RootedFakeCatalog:
    def __init__(self, root: Path) -> None:
        self.root = root

    def get(self, project_id: UUID, workspace_id: UUID) -> Workspace:
        return Workspace(
            project_id=project_id,
            workspace_id=workspace_id,
            project_name="committed fixture",
            branch="main",
            root=self.root,
        )


def _deque_store(root: Path) -> LocalStore:
    store = LocalStore(root / _STATE_ROOT)
    store.write_state_field("migration", {"todo_imported": True})
    TodoDeque(store).enqueue(
        LocalTodo(
            id="local.todo",
            type="Todo",
            summary="Local deque todo",
            status="pending",
            priority="medium",
            module_id=None,
            order_index=0,
            created_at="2026-08-20T00:00:00+00:00",
            updated_at="2026-08-20T00:00:00+00:00",
        )
    )
    return store


def test_stream_resource_overview_emits_deque_todos_and_suppresses_committed_v1(
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    _deque_store(root)
    service = VisualizationServiceV2(
        RootedFakeCatalog(root), loader=DequeWindowLoader(_deque_window_snapshot())
    )

    events = list(service.stream_resource(_PROJECT_ID, _WORKSPACE_ID, "overview"))

    # The committed v1 todo is read-only history in the deque window; the local
    # deque item is emitted as the only todo item.
    todo_items = [
        event
        for event in events
        if event["type"] == "item" and event["record_type"] == "todo"
    ]
    assert [event["id"] for event in todo_items] == ["local.todo"]
    done = events[-1]
    assert done["type"] == "done"
    assert done["payload"]["summary"]["open_work_item_count"] == 1
    assert [item["id"] for item in done["payload"]["open_todos"]["items"]] == ["local.todo"]


def test_stream_resource_todos_done_payload_reads_the_deque_in_deque_window(
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    _deque_store(root)
    service = VisualizationServiceV2(
        RootedFakeCatalog(root), loader=DequeWindowLoader(_deque_window_snapshot())
    )

    events = list(service.stream_resource(_PROJECT_ID, _WORKSPACE_ID, "todos"))

    assert all(event["type"] != "item" for event in events)
    done = events[-1]
    assert [item["id"] for item in done["payload"]["todos"]] == ["local.todo"]
