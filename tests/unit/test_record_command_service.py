"""Planning contracts for one live record mutation."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, cast
from unittest.mock import patch
from uuid import UUID

import pytest

from asgs.application import AsgsApplication
from asgs.commands import (
    CreateRecordCommand,
    DeleteRecordCommand,
    ReplaceOperation,
    SetOperation,
    UpdateRecordCommand,
)
from asgs.commands.service import (
    RecordMutationIntent,
    create_repo_path,
    external_inbound_references,
    introduced_reference_occurrences,
    leftmost_lcs_after_indices,
    plan_record_mutation,
    portable_component,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext, ProjectManifest
from asgs.query.models import ReferenceGraph
from asgs.records import (
    LoadedRecord,
    RecordSet,
    effective_revision,
    load_record_bytes,
    with_record_meta,
)
from asgs.records.canonical import canonical_record_bytes
from asgs.schema.models import (
    FieldSpec,
    FieldType,
    ObjectType,
    RecordType,
    Registry,
    StoredRecordShape,
    TaggedUnionType,
    TaggedUnionVariant,
)


_WORKSPACE_ID = UUID("df7b2dbf-33d4-4f41-996d-0261f5515f5d")
_TRANSACTION_ID = "mcp-" + "a" * 64


class _BytesSubclass(bytes):
    pass


def _command_kwargs(
    *,
    record_id: str,
    record_type: str = "task",
    expected_revision: int = 0,
) -> dict[str, object]:
    return {
        "workspace_id": _WORKSPACE_ID,
        "request_id": "record-command-service",
        "record_id": record_id,
        "record_type": record_type,
        "expected_revision": expected_revision,
    }


def _create(
    record_id: str,
    *,
    record_type: str = "task",
    fields: dict[str, object] | None = None,
) -> CreateRecordCommand:
    return CreateRecordCommand(
        **_command_kwargs(record_id=record_id, record_type=record_type),
        fields={"summary": "New task", "status": "active"} if fields is None else fields,
    )


def _update(
    record_id: str,
    *,
    record_type: str = "task",
    expected_revision: int = 0,
    operations: tuple[SetOperation | ReplaceOperation, ...] | None = None,
) -> UpdateRecordCommand:
    return UpdateRecordCommand(
        **_command_kwargs(
            record_id=record_id, record_type=record_type, expected_revision=expected_revision
        ),
        operations=(SetOperation(field="status", value="closed"),)
        if operations is None
        else operations,
    )


def _delete(
    record_id: str,
    *,
    record_type: str = "task",
    expected_revision: int = 0,
) -> DeleteRecordCommand:
    return DeleteRecordCommand(
        **_command_kwargs(
            record_id=record_id, record_type=record_type, expected_revision=expected_revision
        )
    )


def _record(
    registry: Registry,
    record_id: str,
    *,
    record_type: str = "task",
    repo_path: str,
    fields: Mapping[str, object] | None = None,
    revision: int = 0,
) -> LoadedRecord:
    data: dict[str, object] = {"id": record_id, "type": record_type}
    if record_type == "task":
        data.update({"summary": record_id, "status": "active"})
    else:
        data["summary"] = record_id
    if fields is not None:
        data.update(fields)
    if revision:
        data = with_record_meta(data, revision, _TRANSACTION_ID)
    return LoadedRecord(
        record_id,
        record_type,
        repo_path,
        data,
        canonical_record_bytes(record_type, data, registry),
    )


def _opened(
    tmp_path: Path,
    registry: Registry,
    records: Mapping[str, LoadedRecord],
    *,
    state_root: str = ".agent-state",
) -> AsgsApplication:
    root = tmp_path / "project"
    root.mkdir(parents=True, exist_ok=True)
    manifest = ProjectManifest.model_validate(
        {
            "schema": "asgs-project/v1",
            "project_id": "3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517",
            "project_name": "service-test",
            "state_root": state_root,
            "engine_version": "0.1.0",
            "registry_revision": 1,
        }
    )
    return AsgsApplication(
        context=ProjectContext(
            root=root,
            state_root=root / state_root,
            manifest_path=root / ".asgs.yaml",
            manifest=manifest,
        ),
        registry=registry,
        records=RecordSet(records),
        reference_graph=ReferenceGraph(nodes=(), edges=()),
    )


def _assert_invalid_record(caught: pytest.ExceptionInfo[AsgsError], repo_path: str) -> None:
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {"record": repo_path}


def _resolved_field(name: str, type_name: str, field_type: FieldType) -> FieldSpec:
    return FieldSpec(
        name,
        type_name,
        field_type.kind,
        field_type.item_kind,
        field_type.enum_values,
        field_type.item_type,
        field_type.object_type,
        field_type.union_type,
        field_type.target_types,
        field_type.anchor_mode,
        field_type.min_items,
        field_type.max_items,
        field_type.unique_items,
    )


def _v2_registry() -> Registry:
    field_types = {
        "text": FieldType("text", "string"),
        "state": FieldType("state", "enum", enum_values=("active", "complete")),
        "change": FieldType("change", "tagged_union", union_type="change"),
        "target": FieldType(
            "target",
            "reference",
            target_types=("task",),
            anchor_mode="optional",
        ),
        "item": FieldType("item", "object", object_type="item"),
        "items": FieldType("items", "list", item_type="item"),
    }
    fields = {
        "id": _resolved_field("id", "text", field_types["text"]),
        "type": _resolved_field("type", "text", field_types["text"]),
        "state": _resolved_field("state", "state", field_types["state"]),
        "current_note": _resolved_field("current_note", "text", field_types["text"]),
        "legacy_note": _resolved_field("legacy_note", "text", field_types["text"]),
        "change_kind": _resolved_field("change_kind", "text", field_types["text"]),
        "path": _resolved_field("path", "text", field_types["text"]),
        "change": _resolved_field("change", "change", field_types["change"]),
        "link": _resolved_field("link", "target", field_types["target"]),
        "legacy_link": _resolved_field("legacy_link", "target", field_types["target"]),
        "item_id": _resolved_field("item_id", "text", field_types["text"]),
        "label": _resolved_field("label", "text", field_types["text"]),
        "item": _resolved_field("item", "item", field_types["item"]),
        "items": _resolved_field("items", "items", field_types["items"]),
    }
    legacy = StoredRecordShape(("id", "type"), ("legacy_note", "legacy_link"))
    return Registry(
        field_types,
        fields,
        {
            "task": RecordType(
                "task",
                ("id", "type", "state"),
                ("current_note", "change", "link", "item", "items"),
                required_by_operation={
                    "create": ("current_note",),
                    "update": ("change",),
                },
                current_schema="asgs-record/task/v1",
                legacy_read={
                    "legacy/unversioned": legacy,
                    "asgs-record/legacy-registry/v0": legacy,
                },
                transitional_schema="asgs-record/task/legacy-incomplete/v0",
            )
        },
        format_version=2,
        object_types={
            "item": ObjectType("item", ("item_id", "label"), ("link",), stable_id_field="item_id")
        },
        tagged_unions={
            "change": TaggedUnionType(
                "change",
                "change_kind",
                {
                    "add": TaggedUnionVariant("add", ("change_kind", "path"), ()),
                },
            )
        },
    )


def _loaded_v2_record(
    registry: Registry,
    record_id: str,
    *,
    fields: Mapping[str, object],
    metadata: Mapping[str, object] | None,
) -> LoadedRecord:
    repo_path = f".agent-state/records/task/{record_id}.yaml"
    data: dict[str, object] = {"id": record_id, "type": "task", **fields}
    if metadata is not None:
        data["_meta"] = dict(metadata)
    return LoadedRecord(
        record_id,
        "task",
        repo_path,
        data,
        canonical_record_bytes("task", data, registry),
    )


def _intent_kwargs(
    operation: Literal["create", "update", "delete"],
) -> dict[str, Any]:
    revision = 0 if operation == "delete" else (1 if operation == "create" else 2)
    durable_data: dict[str, object] = {"id": "task.new", "type": "task"}
    if revision:
        durable_data["_meta"] = {
            "revision": revision,
            "last_transaction": _TRANSACTION_ID,
        }
    return {
        "operation": operation,
        "record_id": "task.new",
        "record_type": "task",
        "repo_path": ".agent-state/records/task/task.new.yaml",
        "before_bytes": None if operation == "create" else b"before",
        "after_bytes": None if operation == "delete" else b"after",
        "durable_data": durable_data,
        "durable_revision": revision,
        "durable_state": "deleted" if operation == "delete" else "present",
    }


def test_record_mutation_intent_freezes_valid_durable_json_data() -> None:
    durable_data: dict[str, object] = {
        "id": "task.new",
        "type": "task",
        "nested": ["before"],
        "_meta": {"revision": 1, "last_transaction": _TRANSACTION_ID},
    }
    intent = RecordMutationIntent(
        operation="create",
        record_id="task.new",
        record_type="task",
        repo_path=".agent-state/records/task/task.new.yaml",
        before_bytes=None,
        after_bytes=b"after",
        durable_data=durable_data,
        durable_revision=1,
        durable_state="present",
    )
    durable_data["nested"].append("after")  # type: ignore[union-attr]

    assert intent.operation == "create"
    assert isinstance(intent.durable_data, Mapping)
    assert intent.durable_data == {
        "id": "task.new",
        "type": "task",
        "nested": ("before",),
        "_meta": {"revision": 1, "last_transaction": _TRANSACTION_ID},
    }
    with pytest.raises(TypeError):
        intent.durable_data["new"] = "value"  # type: ignore[index]

    cyclic: list[object] = []
    cyclic.append(cyclic)
    with pytest.raises(TypeError):
        RecordMutationIntent(
            operation="update",
            record_id="task.new",
            record_type="task",
            repo_path=".agent-state/records/task/task.new.yaml",
            before_bytes=b"before",
            after_bytes=b"after",
            durable_data={"cycle": cyclic},
            durable_revision=2,
            durable_state="present",
        )


@pytest.mark.parametrize("operation", ["create", "update", "delete"])
def test_record_mutation_intent_accepts_each_exact_semantic_shape(
    operation: Literal["create", "update", "delete"],
) -> None:
    intent = RecordMutationIntent(**_intent_kwargs(operation))

    assert intent.operation == operation
    assert intent.durable_data["id"] == intent.record_id
    assert intent.durable_data["type"] == intent.record_type


def test_record_mutation_intent_rejects_delete_revision_zero_with_metadata() -> None:
    values = _intent_kwargs("delete")
    values["durable_data"] = {
        "id": "task.new",
        "type": "task",
        "_meta": {"revision": 0, "last_transaction": "legacy"},
    }

    with pytest.raises(ValueError, match="legacy delete intent requires absent durable metadata"):
        RecordMutationIntent(**values)


@pytest.mark.parametrize("operation", ["create", "update"])
def test_present_intents_require_matching_metadata(
    operation: Literal["create", "update"],
) -> None:
    values = _intent_kwargs(operation)
    values["durable_data"] = {"id": "task.new", "type": "task"}

    with pytest.raises(ValueError, match="durable_data _meta must contain a matching revision"):
        RecordMutationIntent(**values)


def test_create_intent_requires_revision_exactly_one() -> None:
    values = _intent_kwargs("create")
    values["durable_revision"] = 2
    values["durable_data"] = {
        "id": "task.new",
        "type": "task",
        "_meta": {"revision": 2, "last_transaction": _TRANSACTION_ID},
    }

    with pytest.raises(ValueError, match="create intent requires durable revision one"):
        RecordMutationIntent(**values)


def test_positive_delete_revision_requires_matching_metadata() -> None:
    values = _intent_kwargs("delete")
    values["durable_revision"] = 2

    with pytest.raises(ValueError, match="durable_data _meta must contain a matching revision"):
        RecordMutationIntent(**values)

    values["durable_data"] = {
        "id": "task.new",
        "type": "task",
        "_meta": {"revision": 2, "last_transaction": _TRANSACTION_ID},
    }
    assert RecordMutationIntent(**values).durable_revision == 2


def test_record_mutation_intent_rejects_negative_delete_revision() -> None:
    values = _intent_kwargs("delete")

    values["durable_revision"] = -1
    with pytest.raises(TypeError, match="durable_revision must be a non-negative integer"):
        RecordMutationIntent(**values)


@pytest.mark.parametrize(
    ("operation", "changes", "message"),
    [
        ("create", {"before_bytes": b"before"}, "create intent requires absent before_bytes"),
        ("create", {"after_bytes": None}, "create intent requires bytes after_bytes"),
        ("create", {"durable_state": "deleted"}, "create intent requires present durable state"),
        ("create", {"durable_revision": 0}, "create intent requires durable revision one"),
        ("update", {"before_bytes": None}, "update intent requires bytes before_bytes"),
        ("update", {"after_bytes": None}, "update intent requires bytes after_bytes"),
        ("update", {"durable_state": "deleted"}, "update intent requires present durable state"),
        ("update", {"durable_revision": 0}, "update intent requires positive durable revision"),
        ("delete", {"before_bytes": None}, "delete intent requires bytes before_bytes"),
        ("delete", {"after_bytes": b"after"}, "delete intent requires absent after_bytes"),
        ("delete", {"durable_state": "present"}, "delete intent requires deleted durable state"),
    ],
)
def test_record_mutation_intent_rejects_every_contradictory_operation_shape(
    operation: Literal["create", "update", "delete"],
    changes: dict[str, object],
    message: str,
) -> None:
    values = _intent_kwargs(operation)
    values.update(changes)

    with pytest.raises(ValueError, match=message):
        RecordMutationIntent(**values)


@pytest.mark.parametrize(
    ("operation", "field", "value", "message"),
    [
        ("update", "before_bytes", bytearray(b"before"), "before_bytes must be bytes or None"),
        ("create", "after_bytes", bytearray(b"after"), "after_bytes must be bytes or None"),
        ("delete", "before_bytes", _BytesSubclass(b"before"), "before_bytes must be bytes or None"),
        ("update", "after_bytes", _BytesSubclass(b"after"), "after_bytes must be bytes or None"),
    ],
)
def test_record_mutation_intent_rejects_bytearray_snapshots(
    operation: Literal["create", "update", "delete"],
    field: str,
    value: object,
    message: str,
) -> None:
    values = _intent_kwargs(operation)
    values[field] = value

    with pytest.raises(TypeError, match=message):
        RecordMutationIntent(**values)


@pytest.mark.parametrize(
    ("durable_data", "message"),
    [
        ({"type": "task"}, "durable_data id must be a string matching record_id"),
        ({"id": 1, "type": "task"}, "durable_data id must be a string matching record_id"),
        (
            {"id": "task.other", "type": "task"},
            "durable_data id must be a string matching record_id",
        ),
        ({"id": "task.new"}, "durable_data type must be a string matching record_type"),
        ({"id": "task.new", "type": 1}, "durable_data type must be a string matching record_type"),
        (
            {"id": "task.new", "type": "plan"},
            "durable_data type must be a string matching record_type",
        ),
        (
            {"id": "task.new", "type": "task", "_meta": None},
            "durable_data _meta must contain a matching revision",
        ),
        (
            {"id": "task.new", "type": "task", "_meta": {}},
            "durable_data _meta must contain a matching revision",
        ),
        (
            {"id": "task.new", "type": "task", "_meta": {"revision": True}},
            "durable_data _meta must contain a matching revision",
        ),
        (
            {"id": "task.new", "type": "task", "_meta": {"revision": 2}},
            "durable_data _meta must contain a matching revision",
        ),
    ],
)
def test_record_mutation_intent_rejects_durable_identity_and_revision_mismatches(
    durable_data: dict[str, object], message: str
) -> None:
    values = _intent_kwargs("create")
    values["durable_data"] = durable_data

    with pytest.raises(ValueError, match=message):
        RecordMutationIntent(**values)


def test_portable_component_and_create_path_use_normalized_single_segments(
    tmp_path: Path, registry: Registry
) -> None:
    opened = _opened(tmp_path, registry, {})
    command = _create("task.new")

    assert portable_component("task", ".agent-state/records") == "task"
    assert create_repo_path(opened, command) == ".agent-state/records/task/task.new.yaml"
    for invalid in ("task/new", "task\\new", ".", "CON", "task."):
        with pytest.raises(AsgsError) as caught:
            portable_component(invalid, ".agent-state/records")
        _assert_invalid_record(caught, ".agent-state/records")


@pytest.mark.parametrize("state_root", [".agent-state", ".custom-state", "."])
def test_create_update_and_delete_use_manifest_derived_records_root(
    tmp_path: Path, registry: Registry, state_root: str
) -> None:
    records_root = (Path(state_root) / "records").as_posix()
    existing_path = f"{records_root}/task/task.existing.yaml"
    existing = _record(registry, "task.existing", repo_path=existing_path)
    opened = _opened(tmp_path, registry, {existing.record_id: existing}, state_root=state_root)

    create = plan_record_mutation(opened, _create("task.new"), _TRANSACTION_ID)
    update = plan_record_mutation(opened, _update("task.existing"), _TRANSACTION_ID)
    delete = plan_record_mutation(opened, _delete("task.existing"), _TRANSACTION_ID)

    assert create.repo_path == f"{records_root}/task/task.new.yaml"
    assert update.repo_path == existing_path
    assert delete.repo_path == existing_path


def test_create_rejects_global_id_and_destination_path_collisions(
    tmp_path: Path, registry: Registry
) -> None:
    destination = ".agent-state/records/task/task.new.yaml"
    global_collision = _record(
        registry,
        "task.new",
        record_type="plan",
        repo_path=".agent-state/records/plan/task.new.yaml",
    )
    opened = _opened(tmp_path, registry, {global_collision.record_id: global_collision})
    with pytest.raises(AsgsError) as global_error:
        plan_record_mutation(opened, _create("task.new"), _TRANSACTION_ID)
    _assert_invalid_record(global_error, destination)

    path_collision = _record(
        registry,
        "plan.somewhere",
        record_type="plan",
        repo_path=destination,
    )
    opened = _opened(tmp_path, registry, {path_collision.record_id: path_collision})
    with pytest.raises(AsgsError) as path_error:
        plan_record_mutation(opened, _create("task.new"), _TRANSACTION_ID)
    _assert_invalid_record(path_error, destination)


@pytest.mark.parametrize("entry_kind", ["invalid-file", "directory"])
def test_create_rejects_unloaded_destination_filesystem_entries(
    tmp_path: Path, registry: Registry, entry_kind: str
) -> None:
    opened = _opened(tmp_path, registry, {})
    repo_path = ".agent-state/records/task/task.new.yaml"
    destination = opened.context.root / repo_path
    destination.parent.mkdir(parents=True)
    if entry_kind == "invalid-file":
        destination.write_bytes(b"not: [valid")
    else:
        destination.mkdir()

    with pytest.raises(AsgsError) as caught:
        plan_record_mutation(opened, _create("task.new"), _TRANSACTION_ID)

    _assert_invalid_record(caught, repo_path)


@pytest.mark.parametrize(
    "fields",
    [
        {"summary": 42, "status": "active"},
        {"summary": "New task", "status": "active", "links": ["task.new", 42]},
    ],
    ids=["wrong-scalar-kind", "wrong-list-item-kind"],
)
def test_create_validates_every_present_declared_field_kind(
    tmp_path: Path, registry: Registry, fields: dict[str, object]
) -> None:
    opened = _opened(tmp_path, registry, {})
    repo_path = ".agent-state/records/task/task.new.yaml"

    with pytest.raises(AsgsError) as caught:
        plan_record_mutation(
            opened,
            _create("task.new", fields=fields),
            _TRANSACTION_ID,
        )

    _assert_invalid_record(caught, repo_path)


@pytest.mark.parametrize("archive_alias", ["archive", "Archive", "ARCHIVE"])
def test_create_rejects_archive_record_type_case_insensitively_at_records_root(
    tmp_path: Path, registry: Registry, archive_alias: str
) -> None:
    archive_registry = Registry(
        registry.field_types,
        registry.fields,
        {
            **registry.record_types,
            "archive": RecordType("archive", ("id", "type", "summary"), ()),
        },
    )
    opened = _opened(tmp_path, archive_registry, {})

    with pytest.raises(AsgsError) as caught:
        create_repo_path(
            opened,
            _create("record.old", record_type=archive_alias, fields={"summary": "Old"}),
        )

    _assert_invalid_record(caught, ".agent-state/records")


def test_update_uses_fresh_loaded_path_and_bytes_and_checks_type_revision_and_missing_id(
    tmp_path: Path, registry: Registry
) -> None:
    existing = _record(
        registry,
        "task.existing",
        repo_path=".agent-state/records/legacy/unusual-name.yaml",
        fields={"derived_from": "plan.example"},
        revision=3,
    )
    plan = _record(
        registry,
        "plan.example",
        record_type="plan",
        repo_path=".agent-state/records/plan/plan.example.yaml",
    )
    opened = _opened(tmp_path, registry, {existing.record_id: existing, plan.record_id: plan})

    intent = plan_record_mutation(
        opened, _update("task.existing", expected_revision=3), _TRANSACTION_ID
    )
    after = load_record_bytes(intent.after_bytes or b"", existing.repo_path, registry)
    assert intent.before_bytes == existing.raw_bytes
    assert intent.repo_path == existing.repo_path
    assert after.data["status"] == "closed"
    assert effective_revision(after.data) == 4
    assert intent.durable_data == after.data
    assert intent.durable_revision == 4
    assert intent.durable_state == "present"
    assert intent.after_bytes == canonical_record_bytes(existing.type, after.data, registry)

    with pytest.raises(AsgsError) as type_error:
        plan_record_mutation(
            opened,
            _update("task.existing", record_type="plan", expected_revision=3),
            _TRANSACTION_ID,
        )
    _assert_invalid_record(type_error, existing.repo_path)

    with pytest.raises(AsgsError) as revision_error:
        plan_record_mutation(opened, _update("task.existing", expected_revision=2), _TRANSACTION_ID)
    assert revision_error.value.code is ErrorCode.REVISION_CONFLICT
    assert revision_error.value.details == {
        "record_id": "task.existing",
        "expected_revision": 2,
        "actual_revision": 3,
    }

    with pytest.raises(AsgsError) as missing_error:
        plan_record_mutation(opened, _update("task.missing"), _TRANSACTION_ID)
    assert missing_error.value.code is ErrorCode.RECORD_NOT_FOUND
    assert missing_error.value.details == {"record_id": "task.missing"}


def test_create_update_and_delete_emit_complete_durable_intents(
    tmp_path: Path, registry: Registry, mcp_transaction_id: str
) -> None:
    existing = _record(
        registry, "task.existing", repo_path=".agent-state/records/task/task.existing.yaml"
    )
    opened = _opened(tmp_path, registry, {existing.record_id: existing})

    create = plan_record_mutation(opened, _create("task.new"), mcp_transaction_id)
    created = load_record_bytes(create.after_bytes or b"", create.repo_path, registry)
    assert create.operation == "create"
    assert create.before_bytes is None
    assert create.durable_data == created.data
    assert create.durable_revision == 1
    assert create.durable_state == "present"

    update = plan_record_mutation(
        opened,
        _update(
            "task.existing",
            operations=(
                SetOperation(field="summary", value="first"),
                ReplaceOperation(field="summary", value="second"),
            ),
        ),
        mcp_transaction_id,
    )
    updated = load_record_bytes(update.after_bytes or b"", update.repo_path, registry)
    assert updated.data["summary"] == "second"
    assert effective_revision(updated.data) == 1

    delete = plan_record_mutation(opened, _delete("task.existing"), mcp_transaction_id)
    assert delete.operation == "delete"
    assert delete.before_bytes == existing.raw_bytes
    assert delete.after_bytes is None
    assert delete.durable_data == existing.data
    assert delete.durable_revision == 0
    assert delete.durable_state == "deleted"


def test_create_uses_the_registry_schema_and_checks_create_required_fields(
    tmp_path: Path, registry: Registry
) -> None:
    legacy_create = plan_record_mutation(
        _opened(tmp_path / "v1", registry, {}),
        _create("task.legacy"),
        _TRANSACTION_ID,
    )
    assert legacy_create.durable_data["_meta"] == {
        "revision": 1,
        "last_transaction": _TRANSACTION_ID,
    }

    v2 = _v2_registry()
    opened = _opened(tmp_path / "v2", v2, {})
    with pytest.raises(AsgsError) as missing_required:
        plan_record_mutation(
            opened,
            _create("task.invalid", fields={"state": "active"}),
            _TRANSACTION_ID,
        )
    _assert_invalid_record(
        missing_required,
        ".agent-state/records/task/task.invalid.yaml",
    )

    created = plan_record_mutation(
        opened,
        _create(
            "task.new",
            fields={"state": "active", "current_note": "ready"},
        ),
        _TRANSACTION_ID,
    )
    assert created.durable_data["_meta"] == {
        "revision": 1,
        "last_transaction": _TRANSACTION_ID,
        "schema_version": "asgs-record/task/v1",
    }
    loaded = load_record_bytes(created.after_bytes or b"", created.repo_path, v2)
    assert loaded.data == created.durable_data


def test_strict_update_refreshes_transaction_fields_without_losing_migration_metadata(
    tmp_path: Path,
) -> None:
    registry = _v2_registry()
    metadata = {
        "revision": 3,
        "last_transaction": "mcp-" + "b" * 64,
        "schema_version": "asgs-record/task/v1",
        "migration_state": "complete",
        "missing_fields": [],
        "migration_notes": ["kept"],
    }
    existing = _loaded_v2_record(
        registry,
        "task.strict",
        fields={
            "state": "active",
            "current_note": "before",
            "change": {"change_kind": "add", "path": "already-present"},
        },
        metadata=metadata,
    )

    intent = plan_record_mutation(
        _opened(tmp_path, registry, {existing.record_id: existing}),
        _update(
            existing.record_id,
            expected_revision=3,
            operations=(ReplaceOperation(field="current_note", value="after"),),
        ),
        _TRANSACTION_ID,
    )

    assert intent.durable_revision == 4
    assert intent.durable_data["_meta"] == {
        "revision": 4,
        "last_transaction": _TRANSACTION_ID,
        "schema_version": "asgs-record/task/v1",
        "migration_state": "complete",
        "missing_fields": (),
        "migration_notes": ("kept",),
    }
    loaded = load_record_bytes(intent.after_bytes or b"", intent.repo_path, registry)
    assert loaded.data["current_note"] == "after"
    assert loaded.data["_meta"] == intent.durable_data["_meta"]


@pytest.mark.parametrize("versioned", [False, True], ids=["unversioned", "legacy-registry"])
def test_legacy_update_keeps_using_the_declared_legacy_shape(
    tmp_path: Path, versioned: bool
) -> None:
    registry = _v2_registry()
    metadata = {"revision": 3, "last_transaction": "mcp-" + "b" * 64} if versioned else None
    existing = _loaded_v2_record(
        registry,
        f"task.legacy-{versioned}",
        fields={"legacy_note": "before"},
        metadata=metadata,
    )

    intent = plan_record_mutation(
        _opened(tmp_path, registry, {existing.record_id: existing}),
        _update(
            existing.record_id,
            expected_revision=3 if versioned else 0,
            operations=(SetOperation(field="legacy_note", value="after"),),
        ),
        _TRANSACTION_ID,
    )

    assert intent.durable_data["legacy_note"] == "after"
    assert intent.durable_data["_meta"] == {
        "revision": 4 if versioned else 1,
        "last_transaction": _TRANSACTION_ID,
    }


@pytest.mark.parametrize("operation", ["update", "delete"])
def test_incomplete_records_reject_normal_mutations_before_reference_scanning(
    tmp_path: Path, operation: Literal["update", "delete"]
) -> None:
    registry = _v2_registry()
    incomplete = _loaded_v2_record(
        registry,
        "task.incomplete",
        fields={"current_note": "migration pending"},
        metadata={
            "revision": 3,
            "last_transaction": "mcp-" + "b" * 64,
            "schema_version": "asgs-record/task/legacy-incomplete/v0",
            "migration_state": "legacy_incomplete",
            "missing_fields": ["state"],
            "migration_notes": [],
        },
    )
    source = _loaded_v2_record(
        registry,
        "task.source",
        fields={"state": "active", "link": incomplete.record_id},
        metadata={
            "revision": 1,
            "last_transaction": "mcp-" + "c" * 64,
            "schema_version": "asgs-record/task/v1",
        },
    )
    opened = _opened(
        tmp_path,
        registry,
        {incomplete.record_id: incomplete, source.record_id: source},
    )
    command = (
        _update(
            incomplete.record_id,
            expected_revision=3,
            operations=(SetOperation(field="current_note", value="still pending"),),
        )
        if operation == "update"
        else _delete(incomplete.record_id, expected_revision=3)
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_mutation(opened, command, _TRANSACTION_ID)

    assert caught.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert caught.value.details == {
        "record_id": incomplete.record_id,
        "operation": operation,
        "state": "legacy_incomplete",
    }


def test_record_mutation_intent_uses_the_complete_structural_metadata_parser() -> None:
    values = _intent_kwargs("create")
    values["durable_data"] = {
        "id": "task.new",
        "type": "task",
        "_meta": {
            "revision": 1,
            "last_transaction": _TRANSACTION_ID,
            "schema_version": "asgs-record/task/v1",
            "unknown": "not allowed",
        },
    }

    with pytest.raises(ValueError):
        RecordMutationIntent(**values)


def test_lcs_is_leftmost_for_ties_and_duplicate_occurrences() -> None:
    assert leftmost_lcs_after_indices(["gone", "ok"], ["ok", "gone"]) == frozenset({0})
    assert introduced_reference_occurrences(["gone", "ok"], ["ok", "gone"], "links") == [
        ("links[1]", "gone")
    ]
    assert leftmost_lcs_after_indices(["same", "same"], ["same", "same", "same"]) == frozenset(
        {0, 1}
    )
    assert introduced_reference_occurrences(
        ["same", "same"], ["same", "same", "same"], "links"
    ) == [("links[2]", "same")]


def test_incremental_reference_validation_handles_create_update_self_and_legacy_dangling(
    tmp_path: Path, registry: Registry
) -> None:
    legacy = _record(
        registry,
        "task.legacy",
        repo_path=".agent-state/records/task/task.legacy.yaml",
        fields={"derived_from": "missing.legacy"},
    )
    opened = _opened(tmp_path, registry, {legacy.record_id: legacy})

    with pytest.raises(AsgsError) as create_error:
        plan_record_mutation(
            opened,
            _create(
                "task.new",
                fields={"summary": "New", "status": "active", "derived_from": "missing.new"},
            ),
            _TRANSACTION_ID,
        )
    assert create_error.value.code is ErrorCode.REFERENCE_VIOLATION
    assert create_error.value.details == {
        "record_id": "task.new",
        "references": [
            {"source_id": "task.new", "field_path": "derived_from", "raw_reference": "missing.new"}
        ],
    }

    unchanged_legacy = plan_record_mutation(opened, _update("task.legacy"), _TRANSACTION_ID)
    assert unchanged_legacy.after_bytes is not None
    self_create = plan_record_mutation(
        opened,
        _create(
            "task.self",
            fields={"summary": "Self", "status": "active", "derived_from": "task.self#anchor"},
        ),
        _TRANSACTION_ID,
    )
    assert self_create.after_bytes is not None
    self_update = plan_record_mutation(
        opened,
        _update(
            "task.legacy",
            operations=(SetOperation(field="derived_from", value="task.legacy"),),
        ),
        _TRANSACTION_ID,
    )
    assert self_update.after_bytes is not None


def test_moved_dangling_reference_is_introduced_at_the_after_index(
    tmp_path: Path, registry: Registry
) -> None:
    source = _record(
        registry,
        "task.source",
        repo_path=".agent-state/records/task/task.source.yaml",
        fields={"links": ["gone", "plan.ok"]},
    )
    target = _record(
        registry, "plan.ok", record_type="plan", repo_path=".agent-state/records/plan/plan.ok.yaml"
    )
    opened = _opened(tmp_path, registry, {source.record_id: source, target.record_id: target})

    with pytest.raises(AsgsError) as caught:
        plan_record_mutation(
            opened,
            _update(
                "task.source",
                operations=(ReplaceOperation(field="links", value=["plan.ok", "gone"]),),
            ),
            _TRANSACTION_ID,
        )
    assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
    assert caught.value.details == {
        "record_id": "task.source",
        "references": [
            {"source_id": "task.source", "field_path": "links[1]", "raw_reference": "gone"}
        ],
    }


def test_delete_scans_all_external_occurrences_without_cascade_or_self_blocking(
    tmp_path: Path, registry: Registry
) -> None:
    target = _record(
        registry,
        "task.target",
        repo_path=".agent-state/records/task/task.target.yaml",
        fields={"derived_from": "task.target"},
        revision=1,
    )
    source_b = _record(
        registry,
        "task.b",
        repo_path=".agent-state/records/task/task.b.yaml",
        fields={"derived_from": "task.target"},
    )
    source_a = _record(
        registry,
        "task.a",
        repo_path=".agent-state/records/task/task.a.yaml",
        fields={"links": ["task.target#one", "task.target#two"]},
    )
    opened = _opened(
        tmp_path,
        registry,
        {target.record_id: target, source_b.record_id: source_b, source_a.record_id: source_a},
    )

    references = external_inbound_references(opened.records, registry, "task.target")
    assert references == [
        {"source_id": "task.a", "field_path": "links[0]", "raw_reference": "task.target#one"},
        {"source_id": "task.a", "field_path": "links[1]", "raw_reference": "task.target#two"},
        {"source_id": "task.b", "field_path": "derived_from", "raw_reference": "task.target"},
    ]
    with pytest.raises(AsgsError) as caught:
        plan_record_mutation(opened, _delete("task.target", expected_revision=1), _TRANSACTION_ID)
    assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
    assert caught.value.details == {"record_id": "task.target", "references": references}

    self_only = _opened(tmp_path / "self-only", registry, {target.record_id: target})
    intent = plan_record_mutation(
        self_only, _delete("task.target", expected_revision=1), _TRANSACTION_ID
    )
    assert intent.after_bytes is None


def test_external_inbound_references_preserve_raw_indices_when_skipping_non_strings(
    registry: Registry,
) -> None:
    malformed_source = LoadedRecord(
        "task.source",
        "task",
        ".agent-state/records/task/task.source.yaml",
        {
            "id": "task.source",
            "type": "task",
            "summary": "Source",
            "status": "active",
            "links": [None, "task.target#anchor"],
        },
        b"malformed source",
    )

    references = external_inbound_references(
        RecordSet({malformed_source.record_id: malformed_source}),
        registry,
        "task.target",
    )

    assert references == [
        {
            "source_id": "task.source",
            "field_path": "links[1]",
            "raw_reference": "task.target#anchor",
        }
    ]


def test_v2_create_validates_typed_references_against_the_after_candidate(
    tmp_path: Path,
) -> None:
    registry = _v2_registry()
    opened = _opened(tmp_path, registry, {})
    fields = {
        "state": "active",
        "current_note": "created",
        "items": [{"item_id": "fresh", "label": "Fresh"}],
        "link": "task.self#fresh",
    }

    intent = plan_record_mutation(opened, _create("task.self", fields=fields), _TRANSACTION_ID)
    assert intent.after_bytes is not None

    with pytest.raises(AsgsError) as missing_anchor:
        plan_record_mutation(
            opened,
            _create(
                "task.bad-anchor",
                fields={**fields, "link": "task.bad-anchor#missing"},
            ),
            _TRANSACTION_ID,
        )
    assert missing_anchor.value.code is ErrorCode.REFERENCE_ANCHOR_MISSING
    assert missing_anchor.value.details == {
        "record": ".agent-state/records/task/task.bad-anchor.yaml",
        "source_id": "task.bad-anchor",
        "field_path": "link",
        "reference": "task.bad-anchor#missing",
        "target_id": "task.bad-anchor",
        "anchor": "missing",
        "reason": "not_found",
    }

    with pytest.raises(AsgsError) as missing_target:
        plan_record_mutation(
            opened,
            _create(
                "task.bad-target",
                fields={**fields, "link": "task.missing#fresh"},
            ),
            _TRANSACTION_ID,
        )
    assert missing_target.value.code is ErrorCode.INVALID_REFERENCE
    assert missing_target.value.details == {
        "record": ".agent-state/records/task/task.bad-target.yaml",
        "source_id": "task.bad-target",
        "field_path": "link",
        "reference": "task.missing#fresh",
        "reason": "target_missing",
        "target_id": "task.missing",
    }


def test_candidate_reference_validation_collects_each_targets_anchors_once(
    tmp_path: Path,
) -> None:
    from asgs.records.validation import collect_stable_anchors

    registry = _v2_registry()
    target = _loaded_v2_record(
        registry,
        "task.target",
        fields={
            "state": "active",
            "current_note": "target",
            "items": [
                {"item_id": "one", "label": "One"},
                {"item_id": "two", "label": "Two"},
                {"item_id": "three", "label": "Three"},
            ],
        },
        metadata={
            "revision": 1,
            "last_transaction": _TRANSACTION_ID,
            "schema_version": "asgs-record/task/v1",
        },
    )
    opened = _opened(tmp_path, registry, {target.record_id: target})

    with patch(
        "asgs.records.validation.collect_stable_anchors",
        wraps=collect_stable_anchors,
    ) as collect:
        intent = plan_record_mutation(
            opened,
            _create(
                "task.source",
                fields={
                    "state": "active",
                    "current_note": "source",
                    "items": [
                        {
                            "item_id": "source-one",
                            "label": "One",
                            "link": "task.target#one",
                        },
                        {
                            "item_id": "source-two",
                            "label": "Two",
                            "link": "task.target#two",
                        },
                        {
                            "item_id": "source-three",
                            "label": "Three",
                            "link": "task.target#three",
                        },
                    ],
                },
            ),
            _TRANSACTION_ID,
        )

    assert intent.after_bytes is not None
    assert collect.call_count == 1


def test_update_rejects_removing_an_anchor_used_by_unchanged_self_reference(
    tmp_path: Path,
) -> None:
    registry = _v2_registry()
    target = _loaded_v2_record(
        registry,
        "task.self",
        fields={
            "state": "active",
            "current_note": "current",
            "change": {"change_kind": "add", "path": "items"},
            "items": [{"item_id": "kept", "label": "Kept"}],
            "link": "task.self#kept",
        },
        metadata={
            "revision": 1,
            "last_transaction": _TRANSACTION_ID,
            "schema_version": "asgs-record/task/v1",
        },
    )
    opened = _opened(tmp_path, registry, {target.record_id: target})

    with pytest.raises(AsgsError) as caught:
        plan_record_mutation(
            opened,
            _update(
                "task.self",
                expected_revision=1,
                operations=(
                    ReplaceOperation(
                        field="items", value=[{"item_id": "renamed", "label": "Renamed"}]
                    ),
                ),
            ),
            _TRANSACTION_ID,
        )

    assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
    assert caught.value.details == {
        "record_id": "task.self",
        "references": [
            {
                "source_id": "task.self",
                "field_path": "link",
                "raw_reference": "task.self#kept",
            }
        ],
    }

    without_inbound = _loaded_v2_record(
        registry,
        "task.free",
        fields={
            "state": "active",
            "current_note": "current",
            "change": {"change_kind": "add", "path": "items"},
            "items": [{"item_id": "old", "label": "Old"}],
        },
        metadata={
            "revision": 1,
            "last_transaction": _TRANSACTION_ID,
            "schema_version": "asgs-record/task/v1",
        },
    )
    allowed = plan_record_mutation(
        _opened(tmp_path / "allowed", registry, {without_inbound.record_id: without_inbound}),
        _update(
            "task.free",
            expected_revision=1,
            operations=(
                ReplaceOperation(field="items", value=[{"item_id": "new", "label": "New"}]),
            ),
        ),
        _TRANSACTION_ID,
    )
    assert allowed.after_bytes is not None


def test_removed_anchor_violation_precedes_strict_validation_of_changed_self_reference(
    tmp_path: Path,
) -> None:
    registry = _v2_registry()
    target = _loaded_v2_record(
        registry,
        "task.self",
        fields={
            "state": "active",
            "current_note": "current",
            "change": {"change_kind": "add", "path": "items"},
            "items": [
                {"item_id": "removed", "label": "Removed"},
                {"item_id": "kept", "label": "Kept"},
            ],
            "link": "task.self#kept",
        },
        metadata={
            "revision": 1,
            "last_transaction": _TRANSACTION_ID,
            "schema_version": "asgs-record/task/v1",
        },
    )
    opened = _opened(tmp_path, registry, {target.record_id: target})

    with pytest.raises(AsgsError) as caught:
        plan_record_mutation(
            opened,
            _update(
                "task.self",
                expected_revision=1,
                operations=(
                    ReplaceOperation(
                        field="items",
                        value=[{"item_id": "kept", "label": "Kept"}],
                    ),
                    ReplaceOperation(field="link", value="task.self#removed"),
                ),
            ),
            _TRANSACTION_ID,
        )

    assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
    assert caught.value.details == {
        "record_id": "task.self",
        "references": [
            {
                "source_id": "task.self",
                "field_path": "link",
                "raw_reference": "task.self#removed",
            }
        ],
    }


def test_update_anchor_scan_finds_external_legacy_only_reference_and_ignores_unchanged_dangling(
    tmp_path: Path,
) -> None:
    registry = _v2_registry()
    metadata = {
        "revision": 1,
        "last_transaction": _TRANSACTION_ID,
        "schema_version": "asgs-record/task/v1",
    }
    target = _loaded_v2_record(
        registry,
        "task.target",
        fields={
            "state": "active",
            "current_note": "target",
            "change": {"change_kind": "add", "path": "items"},
            "items": [{"item_id": "old", "label": "Old"}],
        },
        metadata=metadata,
    )
    legacy_source = _loaded_v2_record(
        registry,
        "task.legacy-source",
        fields={"legacy_link": "task.target#old"},
        metadata=None,
    )
    opened = _opened(
        tmp_path,
        registry,
        {target.record_id: target, legacy_source.record_id: legacy_source},
    )

    with pytest.raises(AsgsError) as caught:
        plan_record_mutation(
            opened,
            _update(
                "task.target",
                expected_revision=1,
                operations=(
                    ReplaceOperation(field="items", value=[{"item_id": "new", "label": "New"}]),
                ),
            ),
            _TRANSACTION_ID,
        )
    assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
    assert caught.value.details == {
        "record_id": "task.target",
        "references": [
            {
                "source_id": "task.legacy-source",
                "field_path": "legacy_link",
                "raw_reference": "task.target#old",
            }
        ],
    }

    dangling = _loaded_v2_record(
        registry,
        "task.dangling",
        fields={
            "state": "active",
            "current_note": "before",
            "change": {"change_kind": "add", "path": "current_note"},
            "link": "missing.legacy",
        },
        metadata=metadata,
    )
    intent = plan_record_mutation(
        _opened(tmp_path / "dangling", registry, {dangling.record_id: dangling}),
        _update(
            "task.dangling",
            expected_revision=1,
            operations=(ReplaceOperation(field="current_note", value="after"),),
        ),
        _TRANSACTION_ID,
    )
    assert intent.after_bytes is not None


def test_delete_finds_nested_typed_inbound_references(tmp_path: Path) -> None:
    registry = _v2_registry()
    metadata = {
        "revision": 1,
        "last_transaction": _TRANSACTION_ID,
        "schema_version": "asgs-record/task/v1",
    }
    target = _loaded_v2_record(
        registry,
        "task.target",
        fields={"state": "active", "current_note": "target"},
        metadata=metadata,
    )
    source = _loaded_v2_record(
        registry,
        "task.source",
        fields={
            "state": "active",
            "current_note": "source",
            "items": [
                {
                    "item_id": "nested",
                    "label": "Nested",
                    "link": "task.target#unknown-but-displayable",
                }
            ],
        },
        metadata=metadata,
    )
    opened = _opened(tmp_path, registry, {target.record_id: target, source.record_id: source})

    with pytest.raises(AsgsError) as caught:
        plan_record_mutation(opened, _delete("task.target", expected_revision=1), _TRANSACTION_ID)

    assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
    assert caught.value.details == {
        "record_id": "task.target",
        "references": [
            {
                "source_id": "task.source",
                "field_path": "items[0].link",
                "raw_reference": "task.target#unknown-but-displayable",
            }
        ],
    }


def test_v1_reference_keeps_multiple_hashes_opaque_after_the_first(
    tmp_path: Path, registry: Registry
) -> None:
    opened = _opened(tmp_path, registry, {})

    self_reference = plan_record_mutation(
        opened,
        _create(
            "task.self",
            fields={
                "summary": "Self",
                "status": "active",
                "derived_from": "task.self#opaque#tail",
            },
        ),
        _TRANSACTION_ID,
    )
    assert self_reference.after_bytes is not None

    with pytest.raises(AsgsError) as caught:
        plan_record_mutation(
            opened,
            _create(
                "task.bad",
                fields={
                    "summary": "Bad",
                    "status": "active",
                    "derived_from": "missing.target#opaque#tail",
                },
            ),
            _TRANSACTION_ID,
        )
    assert caught.value.code is ErrorCode.REFERENCE_VIOLATION
    assert caught.value.details == {
        "record_id": "task.bad",
        "references": [
            {
                "source_id": "task.bad",
                "field_path": "derived_from",
                "raw_reference": "missing.target#opaque#tail",
            }
        ],
    }


@pytest.mark.parametrize("operation", ["create", "update", "delete"])
@pytest.mark.parametrize(
    ("transaction_id", "error_type", "message"),
    [
        ("transaction-1", ValueError, "transaction_id must be an MCP transaction ID"),
        ("mcp-" + "A" * 64, ValueError, "transaction_id must be an MCP transaction ID"),
        ("mcp-" + "a" * 63, ValueError, "transaction_id must be an MCP transaction ID"),
        (None, TypeError, "transaction_id must be a string"),
        (42, TypeError, "transaction_id must be a string"),
    ],
    ids=["arbitrary", "uppercase", "short", "none", "integer"],
)
def test_plan_record_mutation_rejects_invalid_transaction_ids_for_every_operation(
    tmp_path: Path,
    registry: Registry,
    operation: Literal["create", "update", "delete"],
    transaction_id: object,
    error_type: type[Exception],
    message: str,
) -> None:
    existing = _record(
        registry,
        "task.existing",
        repo_path=".agent-state/records/task/task.existing.yaml",
    )
    opened = _opened(tmp_path, registry, {existing.record_id: existing})
    command: CreateRecordCommand | UpdateRecordCommand | DeleteRecordCommand
    if operation == "create":
        command = _create("task.new")
    elif operation == "update":
        command = _update("task.existing")
    else:
        command = _delete("task.existing")

    with pytest.raises(error_type, match=message):
        plan_record_mutation(opened, command, cast(str, transaction_id))


def test_plan_record_mutation_validates_transaction_id_before_exact_dispatch(
    tmp_path: Path, registry: Registry
) -> None:
    opened = _opened(tmp_path, registry, {})

    with pytest.raises(ValueError, match="transaction_id must be an MCP transaction ID"):
        plan_record_mutation(opened, cast(Any, object()), "invalid")


def test_plan_record_mutation_requires_one_of_the_exact_command_runtime_classes(
    tmp_path: Path, registry: Registry
) -> None:
    opened = _opened(tmp_path, registry, {})
    with pytest.raises(TypeError):
        plan_record_mutation(opened, cast(object, object()), _TRANSACTION_ID)


def test_plan_record_mutation_rejects_command_model_subclasses(
    tmp_path: Path, registry: Registry
) -> None:
    class DerivedCreateCommand(CreateRecordCommand):
        pass

    opened = _opened(tmp_path, registry, {})
    command = DerivedCreateCommand(
        **_command_kwargs(record_id="task.subclass"),
        fields={"summary": "Subclass", "status": "active"},
    )

    with pytest.raises(TypeError):
        plan_record_mutation(opened, command, _TRANSACTION_ID)
