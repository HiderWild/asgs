"""Final-state planning contracts for atomic record-command bundles."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

import asgs.commands as command_api
from asgs.application import AsgsApplication
from asgs.commands import (
    CreateRecordCommand,
    DeleteRecordCommand,
    RecordCommandValue,
    ReplaceOperation,
    SetOperation,
    UpdateRecordCommand,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext, ProjectManifest
from asgs.query.models import ReferenceGraph
from asgs.records import LoadedRecord, RecordSet, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.schema.models import FieldSpec, FieldType, ObjectType, RecordType, Registry
from asgs.transactions.mcp_models import derive_mcp_transaction_id


_WORKSPACE_ID = UUID("df7b2dbf-33d4-4f41-996d-0261f5515f5d")
_REQUEST_ID = "record-bundle-planner"
_PREVIOUS_TRANSACTION_ID = "mcp-" + "a" * 64


def _create(
    record_id: str,
    *,
    record_type: str = "task",
    fields: dict[str, object] | None = None,
    derived_from: str | None = None,
    workspace_id: UUID = _WORKSPACE_ID,
    request_id: str = _REQUEST_ID,
) -> CreateRecordCommand:
    payload: dict[str, object] = (
        {"summary": record_id, "status": "active"} if fields is None else fields
    )
    if derived_from is not None:
        payload["derived_from"] = derived_from
    return CreateRecordCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        record_type=record_type,
        record_id=record_id,
        expected_revision=0,
        fields=payload,
    )


def _update(
    record_id: str,
    *,
    record_type: str = "task",
    expected_revision: int = 0,
    operations: tuple[SetOperation | ReplaceOperation, ...] | None = None,
    workspace_id: UUID = _WORKSPACE_ID,
    request_id: str = _REQUEST_ID,
) -> UpdateRecordCommand:
    return UpdateRecordCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        record_type=record_type,
        record_id=record_id,
        expected_revision=expected_revision,
        operations=(SetOperation(field="status", value="closed"),)
        if operations is None
        else operations,
    )


def _delete(
    record_id: str,
    *,
    record_type: str = "task",
    expected_revision: int = 0,
    workspace_id: UUID = _WORKSPACE_ID,
    request_id: str = _REQUEST_ID,
) -> DeleteRecordCommand:
    return DeleteRecordCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        record_type=record_type,
        record_id=record_id,
        expected_revision=expected_revision,
    )


def _bundle(
    *commands: RecordCommandValue,
    command_name: str = "record-bundle",
    workspace_id: UUID = _WORKSPACE_ID,
    request_id: str = _REQUEST_ID,
) -> Any:
    command_type = getattr(command_api, "RecordBundleCommand", None)
    assert command_type is not None, "RecordBundleCommand must be public"
    return command_type(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=command_name,
        commands=commands,
    )


def _opened(
    tmp_path: Path,
    registry: Registry,
    records: Mapping[str, LoadedRecord] | None = None,
) -> AsgsApplication:
    root = tmp_path / "project"
    root.mkdir(parents=True)
    manifest = ProjectManifest.model_validate(
        {
            "schema": "asgs-project/v1",
            "project_id": "3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517",
            "project_name": "bundle-test",
            "state_root": ".agent-state",
            "engine_version": "0.1.0",
            "registry_revision": 1,
        }
    )
    return AsgsApplication(
        context=ProjectContext(
            root=root,
            state_root=root / ".agent-state",
            manifest_path=root / ".asgs.yaml",
            manifest=manifest,
        ),
        registry=registry,
        records=RecordSet({} if records is None else records),
        reference_graph=ReferenceGraph(nodes=(), edges=()),
    )


def _record(
    registry: Registry,
    record_id: str,
    *,
    record_type: str = "task",
    repo_path: str | None = None,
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
        data = with_record_meta(data, revision, _PREVIOUS_TRANSACTION_ID)
    return LoadedRecord(
        record_id,
        record_type,
        repo_path or f".agent-state/records/{record_type}/{record_id}.yaml",
        data,
        canonical_record_bytes(record_type, data, registry),
    )


def _resolved_field(name: str, type_name: str, field_type: FieldType) -> FieldSpec:
    return FieldSpec(
        name=name,
        type=type_name,
        kind=field_type.kind,
        item_kind=field_type.item_kind,
        enum_values=field_type.enum_values,
        item_type=field_type.item_type,
        object_type=field_type.object_type,
        union_type=field_type.union_type,
        target_types=field_type.target_types,
        anchor_mode=field_type.anchor_mode,
        min_items=field_type.min_items,
        max_items=field_type.max_items,
        unique_items=field_type.unique_items,
    )


def _typed_registry() -> Registry:
    field_types = {
        "text": FieldType("text", "string"),
        "anchored_target": FieldType(
            "anchored_target",
            "reference",
            target_types=("target",),
            anchor_mode="required",
        ),
        "anchor_item": FieldType("anchor_item", "object", object_type="anchor_item"),
        "anchor_items": FieldType("anchor_items", "list", item_type="anchor_item"),
    }
    fields = {
        "id": _resolved_field("id", "text", field_types["text"]),
        "type": _resolved_field("type", "text", field_types["text"]),
        "item_id": _resolved_field("item_id", "text", field_types["text"]),
        "link": _resolved_field("link", "anchored_target", field_types["anchored_target"]),
        "items": _resolved_field("items", "anchor_items", field_types["anchor_items"]),
    }
    return Registry(
        field_types,
        fields,
        {
            "source": RecordType(
                "source",
                ("id", "type"),
                ("link",),
                current_schema="asgs-record/source/v1",
            ),
            "target": RecordType(
                "target",
                ("id", "type"),
                ("items",),
                current_schema="asgs-record/target/v1",
            ),
        },
        format_version=2,
        object_types={"anchor_item": ObjectType("anchor_item", ("item_id",), (), "item_id")},
    )


def _typed_record(
    registry: Registry,
    record_id: str,
    record_type: str,
    *,
    fields: Mapping[str, object],
    revision: int = 1,
    repo_path: str | None = None,
) -> LoadedRecord:
    data = with_record_meta(
        {"id": record_id, "type": record_type, **fields},
        revision,
        _PREVIOUS_TRANSACTION_ID,
        operation="create",
        new_schema_version=f"asgs-record/{record_type}/v1",
    )
    return LoadedRecord(
        record_id,
        record_type,
        repo_path or f".agent-state/records/{record_type}/{record_id}.yaml",
        data,
        canonical_record_bytes(record_type, data, registry),
    )


def _plan(opened: AsgsApplication, command: Any) -> Any:
    planner = getattr(command_api, "plan_record_bundle", None)
    assert callable(planner), "plan_record_bundle must be public"
    return planner(opened, command)


def _assert_invalid_record(caught: pytest.ExceptionInfo[AsgsError], repo_path: str) -> None:
    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.details == {"record": repo_path}


def test_record_bundle_command_requires_matching_identity_and_one_to_sixty_four_commands() -> None:
    command_type = getattr(command_api, "RecordBundleCommand", None)
    assert command_type is not None, "RecordBundleCommand must be public"
    inner = _create("task.one")

    valid = command_type(
        workspace_id=_WORKSPACE_ID,
        request_id=_REQUEST_ID,
        command_name="valid",
        commands=(inner,),
    )
    assert valid.commands == (inner,)

    with pytest.raises(ValidationError):
        command_type(
            workspace_id=_WORKSPACE_ID,
            request_id=_REQUEST_ID,
            command_name="empty",
            commands=(),
        )
    with pytest.raises(ValidationError):
        command_type(
            workspace_id=_WORKSPACE_ID,
            request_id=_REQUEST_ID,
            command_name="too-many",
            commands=(inner,) * 65,
        )
    with pytest.raises(ValidationError):
        command_type(
            workspace_id=uuid4(),
            request_id=_REQUEST_ID,
            command_name="workspace-mismatch",
            commands=(inner,),
        )
    with pytest.raises(ValidationError):
        command_type(
            workspace_id=_WORKSPACE_ID,
            request_id="outer-request",
            command_name="request-mismatch",
            commands=(inner,),
        )


def test_bundle_create_mutual_references_is_checked_only_against_final_state(
    tmp_path: Path, registry: Registry
) -> None:
    command = _bundle(
        _create("task.a", derived_from="task.b"),
        _create("task.b", derived_from="task.a"),
        command_name="create-mutual-pair",
    )
    opened = _opened(tmp_path, registry)

    intent = _plan(opened, command)

    assert intent.transaction_id == derive_mcp_transaction_id(_WORKSPACE_ID, _REQUEST_ID)
    assert intent.command_name == "create-mutual-pair"
    assert tuple(item.record_id for item in intent.intents) == ("task.a", "task.b")
    assert tuple(intent.final_records.by_id) == ("task.a", "task.b")
    assert not tuple(opened.context.root.rglob("*.yaml"))
    with pytest.raises(FrozenInstanceError):
        setattr(intent, "command_name", "changed")


def test_bundle_can_create_an_anchored_source_before_its_target(tmp_path: Path) -> None:
    registry = _typed_registry()
    command = _bundle(
        _create(
            "source.one",
            record_type="source",
            fields={"link": "target.one#part.one"},
        ),
        _create(
            "target.one",
            record_type="target",
            fields={"items": [{"item_id": "part.one"}]},
        ),
        command_name="create-anchored-pair",
    )

    intent = _plan(_opened(tmp_path, registry), command)

    assert tuple(item.record_id for item in intent.intents) == ("source.one", "target.one")
    assert intent.final_records.by_id["source.one"].data["link"] == "target.one#part.one"


def test_bundle_deletes_a_source_and_its_target_together_but_not_the_target_alone(
    tmp_path: Path, registry: Registry
) -> None:
    target = _record(registry, "task.target", revision=1)
    source = _record(
        registry,
        "task.source",
        fields={"derived_from": "task.target"},
        revision=1,
    )
    records = {target.record_id: target, source.record_id: source}

    with pytest.raises(AsgsError) as target_only:
        _plan(
            _opened(tmp_path / "target-only", registry, records),
            _bundle(_delete("task.target", expected_revision=1)),
        )
    assert target_only.value.code is ErrorCode.REFERENCE_VIOLATION
    assert target_only.value.details == {
        "record_id": "task.source",
        "references": [
            {
                "source_id": "task.source",
                "field_path": "derived_from",
                "raw_reference": "task.target",
            }
        ],
    }

    intent = _plan(
        _opened(tmp_path / "together", registry, records),
        _bundle(
            _delete("task.target", expected_revision=1),
            _delete("task.source", expected_revision=1),
        ),
    )
    assert tuple(item.record_id for item in intent.intents) == ("task.target", "task.source")
    assert not intent.final_records.by_id


def test_bundle_skips_invalid_intermediate_update_state_when_the_final_state_is_valid(
    tmp_path: Path,
) -> None:
    registry = _typed_registry()
    target = _typed_record(
        registry,
        "target.one",
        "target",
        fields={"items": [{"item_id": "old"}]},
    )
    source = _typed_record(
        registry,
        "source.one",
        "source",
        fields={"link": "target.one#old"},
    )
    command = _bundle(
        _update(
            "target.one",
            record_type="target",
            expected_revision=1,
            operations=(ReplaceOperation(field="items", value=[{"item_id": "new"}]),),
        ),
        _update(
            "source.one",
            record_type="source",
            expected_revision=1,
            operations=(ReplaceOperation(field="link", value="target.one#new"),),
        ),
        command_name="move-anchor",
    )

    intent = _plan(
        _opened(
            tmp_path,
            registry,
            {target.record_id: target, source.record_id: source},
        ),
        command,
    )

    assert tuple(item.record_id for item in intent.intents) == ("target.one", "source.one")
    assert intent.final_records.by_id["source.one"].data["link"] == "target.one#new"
    assert intent.final_records.by_id["target.one"].data["items"] == ({"item_id": "new"},)


def test_bundle_fingerprint_is_stable_and_sensitive_only_to_ordered_command_semantics(
    tmp_path: Path, registry: Registry
) -> None:
    first = _create("task.a", fields={"summary": "A", "status": "active"})
    second = _create("task.b", fields={"summary": "B", "status": "active"})
    base = _bundle(first, second, command_name="batch")
    equivalent = _bundle(
        _create("task.a", fields={"status": "active", "summary": "A"}),
        _create("task.b", fields={"summary": "B", "status": "active"}),
        command_name="batch",
    )
    reordered = _bundle(second, first, command_name="batch")
    changed_content = _bundle(
        _create("task.a", fields={"summary": "changed", "status": "active"}),
        second,
        command_name="batch",
    )
    changed_name = _bundle(first, second, command_name="other")

    fingerprints = [
        _plan(_opened(tmp_path / name, registry), command).request_fingerprint
        for name, command in (
            ("base", base),
            ("equivalent", equivalent),
            ("reordered", reordered),
            ("content", changed_content),
            ("name", changed_name),
        )
    ]

    assert fingerprints[0] == fingerprints[1]
    assert fingerprints[0] != fingerprints[2]
    assert fingerprints[0] != fingerprints[3]
    assert fingerprints[0] != fingerprints[4]

    revision_one = _record(registry, "task.revision", revision=1)
    revision_two = _record(registry, "task.revision", revision=2)
    revision_one_fingerprint = _plan(
        _opened(tmp_path / "revision-one", registry, {revision_one.record_id: revision_one}),
        _bundle(_update("task.revision", expected_revision=1), command_name="update"),
    ).request_fingerprint
    revision_two_fingerprint = _plan(
        _opened(tmp_path / "revision-two", registry, {revision_two.record_id: revision_two}),
        _bundle(_update("task.revision", expected_revision=2), command_name="update"),
    ).request_fingerprint
    assert revision_one_fingerprint != revision_two_fingerprint

    same_command = _bundle(_update("task.revision", expected_revision=1), command_name="update")
    changed_snapshot = _record(
        registry,
        "task.revision",
        fields={"summary": "different snapshot"},
        revision=1,
    )
    assert (
        _plan(
            _opened(tmp_path / "snapshot-a", registry, {revision_one.record_id: revision_one}),
            same_command,
        ).request_fingerprint
        == _plan(
            _opened(
                tmp_path / "snapshot-b",
                registry,
                {changed_snapshot.record_id: changed_snapshot},
            ),
            same_command,
        ).request_fingerprint
    )


@pytest.mark.parametrize(
    ("case", "expected_code", "expected_reason"),
    [
        ("missing", ErrorCode.INVALID_REFERENCE, "target_missing"),
        ("type", ErrorCode.REFERENCE_TYPE_MISMATCH, None),
        ("anchor", ErrorCode.REFERENCE_ANCHOR_MISSING, "not_found"),
    ],
)
def test_invalid_final_reference_never_produces_a_bundle_intent(
    tmp_path: Path,
    case: str,
    expected_code: ErrorCode,
    expected_reason: str | None,
) -> None:
    registry = _typed_registry()
    if case == "missing":
        commands: tuple[RecordCommandValue, ...] = (
            _create(
                "source.one",
                record_type="source",
                fields={"link": "target.missing#part.one"},
            ),
        )
    elif case == "type":
        commands = (
            _create(
                "source.one",
                record_type="source",
                fields={"link": "source.two#part.one"},
            ),
            _create("source.two", record_type="source", fields={}),
        )
    else:
        commands = (
            _create(
                "source.one",
                record_type="source",
                fields={"link": "target.one#missing"},
            ),
            _create(
                "target.one",
                record_type="target",
                fields={"items": [{"item_id": "part.one"}]},
            ),
        )

    import asgs.commands.bundle as bundle_module

    with patch.object(bundle_module, "RecordBundleIntent") as result_constructor:
        with pytest.raises(AsgsError) as caught:
            _plan(_opened(tmp_path, registry), _bundle(*commands))

    assert caught.value.code is expected_code
    if expected_reason is not None:
        assert caught.value.details["reason"] == expected_reason
    result_constructor.assert_not_called()


@pytest.mark.parametrize("scripted", [False, True], ids=["repeated-update", "create-update"])
def test_bundle_rejects_duplicate_record_ids_before_candidate_planning(
    tmp_path: Path, registry: Registry, scripted: bool
) -> None:
    existing = _record(registry, "task.same")
    commands: tuple[RecordCommandValue, ...]
    records: Mapping[str, LoadedRecord]
    if scripted:
        commands = (_create("task.same"), _update("task.same"))
        records = {}
    else:
        commands = (_update("task.same"), _delete("task.same"))
        records = {existing.record_id: existing}

    import asgs.commands.bundle as bundle_module

    with patch.object(
        bundle_module,
        "_plan_record_candidate",
        side_effect=AssertionError("candidate planning must not start"),
    ) as candidate:
        with pytest.raises(AsgsError) as caught:
            _plan(_opened(tmp_path, registry, records), _bundle(*commands))

    _assert_invalid_record(caught, ".agent-state/records/task/task.same.yaml")
    candidate.assert_not_called()


def test_bundle_rejects_duplicate_repo_paths_before_candidate_planning(
    tmp_path: Path, registry: Registry
) -> None:
    shared_path = ".agent-state/records/task/shared.yaml"
    first = _record(registry, "task.first", repo_path=shared_path)
    second = _record(registry, "task.second", repo_path=shared_path)

    import asgs.commands.bundle as bundle_module

    with patch.object(
        bundle_module,
        "_plan_record_candidate",
        side_effect=AssertionError("candidate planning must not start"),
    ) as candidate:
        with pytest.raises(AsgsError) as caught:
            _plan(
                _opened(
                    tmp_path,
                    registry,
                    {first.record_id: first, second.record_id: second},
                ),
                _bundle(_delete("task.first"), _delete("task.second")),
            )

    _assert_invalid_record(caught, shared_path)
    candidate.assert_not_called()


@pytest.mark.parametrize("collision", ["id", "path"])
def test_bundle_rejects_create_against_the_original_id_or_path_snapshot(
    tmp_path: Path, registry: Registry, collision: str
) -> None:
    destination = ".agent-state/records/task/task.new.yaml"
    existing = (
        _record(
            registry,
            "task.new",
            record_type="plan",
            repo_path=".agent-state/records/plan/task.new.yaml",
        )
        if collision == "id"
        else _record(
            registry,
            "plan.existing",
            record_type="plan",
            repo_path=destination,
        )
    )

    with pytest.raises(AsgsError) as caught:
        _plan(
            _opened(tmp_path, registry, {existing.record_id: existing}),
            _bundle(_create("task.new")),
        )

    _assert_invalid_record(caught, destination)


@pytest.mark.parametrize("operation", ["update", "delete"])
def test_bundle_rejects_missing_update_and_delete_targets_from_the_original_snapshot(
    tmp_path: Path, registry: Registry, operation: str
) -> None:
    command = _update("task.missing") if operation == "update" else _delete("task.missing")

    with pytest.raises(AsgsError) as caught:
        _plan(_opened(tmp_path, registry), _bundle(command))

    assert caught.value.code is ErrorCode.RECORD_NOT_FOUND
    assert caught.value.details == {"record_id": "task.missing"}


@pytest.mark.parametrize("operation", ["update", "delete"])
def test_bundle_rejects_revision_mismatch_from_the_original_snapshot(
    tmp_path: Path, registry: Registry, operation: str
) -> None:
    existing = _record(registry, "task.existing", revision=3)
    command = (
        _update("task.existing", expected_revision=2)
        if operation == "update"
        else _delete("task.existing", expected_revision=2)
    )

    with pytest.raises(AsgsError) as caught:
        _plan(
            _opened(tmp_path, registry, {existing.record_id: existing}),
            _bundle(command),
        )

    assert caught.value.code is ErrorCode.REVISION_CONFLICT
    assert caught.value.details == {
        "record_id": "task.existing",
        "expected_revision": 2,
        "actual_revision": 3,
    }


def test_bundle_completes_all_snapshot_preflight_before_any_candidate_is_built(
    tmp_path: Path, registry: Registry
) -> None:
    import asgs.commands.bundle as bundle_module

    command = _bundle(_create("task.valid"), _update("task.missing"))
    with patch.object(
        bundle_module,
        "_plan_record_candidate",
        side_effect=AssertionError("candidate planning must not start"),
    ) as candidate:
        with pytest.raises(AsgsError) as caught:
            _plan(_opened(tmp_path, registry), command)

    assert caught.value.code is ErrorCode.RECORD_NOT_FOUND
    assert caught.value.details == {"record_id": "task.missing"}
    candidate.assert_not_called()


@pytest.mark.parametrize("mismatch", ["workspace", "request"])
def test_planner_defensively_rejects_inner_identity_before_fingerprint_or_planning(
    tmp_path: Path, registry: Registry, mismatch: str
) -> None:
    command_type = getattr(command_api, "RecordBundleCommand", None)
    assert command_type is not None, "RecordBundleCommand must be public"
    inner = _create(
        "task.one",
        workspace_id=uuid4() if mismatch == "workspace" else _WORKSPACE_ID,
        request_id="inner-request" if mismatch == "request" else _REQUEST_ID,
    )
    bypassed = command_type.model_construct(
        workspace_id=_WORKSPACE_ID,
        request_id=_REQUEST_ID,
        command_name="bypassed-model-validation",
        commands=(inner,),
    )

    import asgs.commands.bundle as bundle_module

    with (
        patch.object(
            bundle_module,
            "fingerprint_record_bundle",
            side_effect=AssertionError("fingerprinting must not start"),
        ) as fingerprint,
        patch.object(
            bundle_module,
            "_plan_record_candidate",
            side_effect=AssertionError("candidate planning must not start"),
        ) as candidate,
    ):
        with pytest.raises(ValueError, match="bundle command identities must exactly match"):
            _plan(_opened(tmp_path, registry), bypassed)

    fingerprint.assert_not_called()
    candidate.assert_not_called()
