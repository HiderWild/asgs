"""Strict, SDK-compatible MCP DTO contract tests."""

from __future__ import annotations

import math
import subprocess
import sys
from dataclasses import dataclass
from types import MappingProxyType
from uuid import UUID

import pytest
from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase
from mcp.types import ToolAnnotations
from pydantic import ValidationError

from asgs.mcp.models import (
    ApprovalPendingListReply,
    ApprovalReply,
    ApprovalRequest,
    ArchitectureArchivedReply,
    ArchitectureGetLinksReply,
    ArchitectureGuideReply,
    ArchitectureLinksReply,
    ArchitectureListGuidesReply,
    ArchitectureMutateRequest,
    ArchitectureQueryRequest,
    AttachRequest,
    AuditRequest,
    CreateRequest,
    CreateRequirementRequest,
    CurrentRecordCard,
    DeleteRequest,
    DefinitionLifecycleRequest,
    DefinitionLifecycleReply,
    DurableRecordReply,
    EmptyRequest,
    ExploreReply,
    ExploreRequest,
    HistoricalRecordCard,
    MutationReply,
    NodeReply,
    NodeRequest,
    QueryReply,
    QueryRequestDto,
    PlanBundleReply,
    PlanBundleRequest,
    RecoverRequest,
    RecoveryReply,
    StatusReply,
    StatusRequest,
    StrictArgs,
    TOOL_ANNOTATIONS,
    UpdateRequest,
    WRITE_AND_RECOVERY_TOOL_NAMES,
    WhereClauseDto,
    WorkspaceAttachReply,
)
from asgs.architecture.models import ArchitectureGuide, ArchitectureLinkSet


WORKSPACE_ID = "3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517"
TRANSACTION_ID = "mcp-" + "a" * 64
TRANSACTION_HASH = "sha256:" + "b" * 64


def create_payload() -> dict[str, object]:
    return {
        "workspace_id": WORKSPACE_ID,
        "request_id": "request-1",
        "record_type": "task",
        "record_id": "task.demo",
        "expected_revision": 0,
        "fields": {"summary": "Demo"},
    }


def create_requirement_payload() -> dict[str, object]:
    return {
        "workspace_id": WORKSPACE_ID,
        "request_id": "request-requirement-1",
        "record_id": "requirement.demo",
        "expected_revision": 0,
        "fields": {"summary": "Demo", "request_type": "new_feature"},
    }


def update_payload() -> dict[str, object]:
    return {
        "workspace_id": WORKSPACE_ID,
        "request_id": "request-1",
        "record_type": "task",
        "record_id": "task.demo",
        "expected_revision": 0,
        "operations": [{"op": "set", "field": "summary", "value": "Demo"}],
    }


def plan_create_payload() -> dict[str, object]:
    return {
        "workspace_id": WORKSPACE_ID,
        "request_id": "plan-create-1",
        "action": "create_plan_with_stages",
        "plan": {
            "plan_id": "plan.demo",
            "summary": "Create a bounded plan",
            "description": "The MCP facade keeps structural changes typed.",
            "requirement_ids": ["requirement.demo"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
        },
        "stages": [
            {
                "stage_id": "stage.demo",
                "ordinal": 1,
                "summary": "Create the MCP boundary",
                "description": "Exercise one strict PlanStage action.",
                "depends_on_stage_ids": [],
                "entry_conditions": [],
                "expected_results": [],
                "completion_conditions": ["The focused tests pass."],
            }
        ],
    }


def lifecycle_payload() -> dict[str, object]:
    return {
        "workspace_id": WORKSPACE_ID,
        "request_id": "retire-requirement-1",
        "action": "retire_requirement",
        "record_id": "requirement.demo",
        "expected_revision": 1,
    }


def guide_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema": "asgs-architecture-guide/v1",
        "id": "architecture.main",
        "asset_revision": 1,
        "source_commit": "a" * 40,
        "title": "ASGS architecture guide",
        "summary": "Business meaning beside code locations",
        "coverage": {"include_paths": ["src/"], "exclude_paths": ["src/generated/"]},
        "sections": [
            {
                "id": "module.planning",
                "kind": "module",
                "title": "Planning core",
                "summary": "Manages requirements, plans, stages and tasks",
                "responsibilities": ["Inspect plan structure"],
                "code_locations": [
                    {"kind": "directory", "path": "src/asgs/plans/"},
                    {
                        "kind": "symbol_hint",
                        "path": "src/asgs/plans/dependency_graph.py",
                        "symbol": "build_plan_stage_dependency_graph",
                    },
                ],
                "relations": [
                    {
                        "target_section_id": "module.transactions",
                        "kind": "uses",
                        "summary": "Writes through multi-record transactions",
                    }
                ],
                "attributes": {},
            }
        ],
        "attributes": {},
    }
    return {**payload, **overrides}


LINK_SUBJECT = {"kind": "Plan", "id": "plan.example"}
LINK_MATERIAL = {
    "kind": "architecture_guide",
    "guide_id": "architecture.main",
    "section_ids": ["module.planning"],
    "note": "Read the planning module before implementation",
}


def test_cold_process_can_import_the_two_mcp_wire_modules_first() -> None:
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "from asgs.mcp.models import CreateRequest; "
            "from asgs.mcp.errors import internal_error_result; "
            "assert CreateRequest and internal_error_result",
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr


def test_strict_args_uses_the_sdk_protocol_and_generates_forbidden_extra_schemas() -> None:
    request = QueryRequestDto.model_validate(
        {"where": [{"field": "summary", "operator": "eq", "value": "Demo"}]}
    )

    assert issubclass(StrictArgs, ArgModelBase)
    assert isinstance(request, ArgModelBase)
    assert isinstance(request.model_dump_one_level()["where"][0], WhereClauseDto)
    ordinary_request_types = (
        EmptyRequest,
        StatusRequest,
        AuditRequest,
        AttachRequest,
        QueryRequestDto,
        NodeRequest,
        ExploreRequest,
        CreateRequest,
        CreateRequirementRequest,
        UpdateRequest,
        DeleteRequest,
        RecoverRequest,
    )
    for request_type in ordinary_request_types:
        assert request_type.model_json_schema()["additionalProperties"] is False
    for request_type in (
        PlanBundleRequest,
        DefinitionLifecycleRequest,
        ArchitectureQueryRequest,
        ArchitectureMutateRequest,
    ):
        schema = request_type.model_json_schema()
        assert schema["discriminator"]["propertyName"] == "action"
        assert schema["oneOf"]
        alternatives = schema["$defs"]
        assert all(
            item["additionalProperties"] is False
            for item in alternatives.values()
            if item.get("type") == "object"
        )
    assert StatusRequest.model_json_schema()["title"] == "StatusRequest"
    assert AuditRequest.model_json_schema()["title"] == "AuditRequest"
    assert AttachRequest.model_json_schema()["title"] == "AttachRequest"


@pytest.mark.parametrize("request_type", [EmptyRequest, StatusRequest, AuditRequest, AttachRequest])
def test_named_empty_requests_reject_client_injected_fields(request_type: type[StrictArgs]) -> None:
    request_type()
    with pytest.raises(ValidationError):
        request_type.model_validate({"actor": "forbidden"})


def test_record_requests_require_canonical_uuid_bounded_nonempty_values_and_no_extras() -> None:
    assert CreateRequest.model_validate(create_payload()).workspace_id == WORKSPACE_ID
    assert (
        RecoverRequest.model_validate({"workspace_id": WORKSPACE_ID}).workspace_id == WORKSPACE_ID
    )
    for payload in (
        create_payload() | {"workspace_id": WORKSPACE_ID.upper()},
        create_payload() | {"workspace_id": UUID(WORKSPACE_ID)},
        create_payload() | {"actor": "forbidden"},
        create_payload() | {"request_id": "x" * 129},
        create_payload() | {"record_id": ""},
        create_payload() | {"expected_revision": False},
    ):
        with pytest.raises(ValidationError):
            CreateRequest.model_validate(payload)
    with pytest.raises(ValidationError):
        UpdateRequest.model_validate(update_payload() | {"expected_revision": True})


def test_typed_plan_and_lifecycle_requests_forbid_generic_mutation_escape_hatches() -> None:
    plan = PlanBundleRequest.model_validate(plan_create_payload())
    lifecycle = DefinitionLifecycleRequest.model_validate(lifecycle_payload())

    assert plan.action == "create_plan_with_stages"
    assert plan.root.stages[0].stage_id == "stage.demo"
    assert lifecycle.action == "retire_requirement"
    assert lifecycle.record_id == "requirement.demo"
    for invalid_plan in (
        plan_create_payload() | {"mutations": []},
        plan_create_payload() | {"repo_path": ".agent-state/records/Plan/plan.demo.yaml"},
        plan_create_payload() | {"action": "unbounded_bundle"},
        plan_create_payload() | {"stage_id": "stage.injected"},
    ):
        with pytest.raises(ValidationError):
            PlanBundleRequest.model_validate(invalid_plan)
    for invalid_lifecycle in (
        lifecycle_payload()
        | {"operations": [{"op": "set", "field": "status", "value": "retired"}]},
        lifecycle_payload() | {"status": "retired"},
        lifecycle_payload() | {"action": "set_status"},
    ):
        with pytest.raises(ValidationError):
            DefinitionLifecycleRequest.model_validate(invalid_lifecycle)


def test_create_requirement_request_closes_record_type_and_forces_active_lifecycle() -> None:
    request = CreateRequirementRequest.model_validate(create_requirement_payload())
    assert request.record_id == "requirement.demo"
    assert "lifecycle_status" not in request.fields
    explicit_active = CreateRequirementRequest.model_validate(
        create_requirement_payload()
        | {"fields": {**create_requirement_payload()["fields"], "lifecycle_status": "active"}}
    )
    assert explicit_active.fields["lifecycle_status"] == "active"
    for payload in (
        create_requirement_payload() | {"record_type": "Requirement"},
        create_requirement_payload() | {"operations": []},
        create_requirement_payload() | {"action": "create_requirement"},
        create_requirement_payload()
        | {"fields": {**create_requirement_payload()["fields"], "lifecycle_status": "retired"}},
        create_requirement_payload()
        | {"fields": {**create_requirement_payload()["fields"], "lifecycle_status": None}},
        create_requirement_payload() | {"expected_revision": 1},
    ):
        with pytest.raises(ValidationError):
            CreateRequirementRequest.model_validate(payload)


def test_bundle_reply_exposes_durable_changes_but_never_a_transaction_plan() -> None:
    after = {
        "id": "plan.demo",
        "type": "Plan",
        "summary": "Create a bounded plan",
        "_meta": {"revision": 1, "last_transaction": TRANSACTION_ID},
    }
    plan_reply = PlanBundleReply.from_domain(
        {
            "action": "create_plan_with_stages",
            "transaction_id": TRANSACTION_ID,
            "transaction_hash": TRANSACTION_HASH,
            "recovered_transactions": (),
            "idempotent": False,
            "changes": (
                {
                    "operation": "create",
                    "record_id": "plan.demo",
                    "record_type": "Plan",
                    "revision": 1,
                    "state": "present",
                    "after_record": {
                        "record_id": "plan.demo",
                        "record_type": "Plan",
                        "revision": 1,
                        "state": "present",
                        "data": after,
                    },
                },
            ),
            "after_state_dag": {"plan_id": "plan.demo", "diagnostics": ()},
        }
    )
    lifecycle_reply = DefinitionLifecycleReply.from_domain(
        {
            "action": "retire_requirement",
            "transaction_id": TRANSACTION_ID,
            "transaction_hash": TRANSACTION_HASH,
            "recovered_transactions": (),
            "idempotent": True,
            "changes": (
                {
                    "operation": "update",
                    "record_id": "requirement.demo",
                    "record_type": "Requirement",
                    "revision": 2,
                    "state": "present",
                    "after_record": {
                        "record_id": "requirement.demo",
                        "record_type": "Requirement",
                        "revision": 2,
                        "state": "present",
                        "data": {
                            "id": "requirement.demo",
                            "type": "Requirement",
                            "_meta": {"revision": 2, "last_transaction": TRANSACTION_ID},
                        },
                    },
                },
            ),
        }
    )

    plan_wire = plan_reply.model_dump(mode="json")
    lifecycle_wire = lifecycle_reply.model_dump(mode="json")
    assert plan_wire == {
        "action": "create_plan_with_stages",
        "transaction_id": TRANSACTION_ID,
        "transaction_hash": TRANSACTION_HASH,
        "recovered_transactions": [],
        "idempotent": False,
        "changes": [
            {
                "operation": "create",
                "record_id": "plan.demo",
                "record_type": "Plan",
                "revision": 1,
                "state": "present",
                "after_record": {
                    "record_id": "plan.demo",
                    "record_type": "Plan",
                    "revision": 1,
                    "state": "present",
                    "data": after,
                },
            }
        ],
        "after_state_dag": {"plan_id": "plan.demo", "diagnostics": []},
    }
    assert lifecycle_wire["action"] == "retire_requirement"
    assert lifecycle_wire["changes"][0]["after_record"]["data"]["_meta"]["revision"] == 2
    assert "plan" not in plan_wire
    assert "mutations" not in plan_wire
    assert "transaction_plan" not in plan_wire


@pytest.mark.parametrize("reserved", ["id", "type", "_meta"])
def test_create_fields_and_operation_targets_reject_reserved_system_names(reserved: str) -> None:
    with pytest.raises(ValidationError):
        CreateRequest.model_validate(create_payload() | {"fields": {reserved: "injected"}})
    with pytest.raises(ValidationError):
        CreateRequirementRequest.model_validate(
            create_requirement_payload() | {"fields": {reserved: "injected"}}
        )
    with pytest.raises(ValidationError):
        UpdateRequest.model_validate(
            update_payload()
            | {"operations": [{"op": "replace", "field": reserved, "value": "injected"}]}
        )


def test_operation_union_requires_present_values_and_forbids_unset_value() -> None:
    for operation in ("set", "replace", "append", "remove"):
        assert (
            UpdateRequest.model_validate(
                update_payload()
                | {"operations": [{"op": operation, "field": "summary", "value": None}]}
            )
            .operations[0]
            .op
            == operation
        )
        with pytest.raises(ValidationError):
            UpdateRequest.model_validate(
                update_payload() | {"operations": [{"op": operation, "field": "summary"}]}
            )
    assert (
        UpdateRequest.model_validate(
            update_payload() | {"operations": [{"op": "unset", "field": "summary"}]}
        )
        .operations[0]
        .op
        == "unset"
    )
    with pytest.raises(ValidationError):
        UpdateRequest.model_validate(
            update_payload() | {"operations": [{"op": "unset", "field": "summary", "value": None}]}
        )


def test_where_clause_distinguishes_required_omitted_and_exists_boolean_value() -> None:
    for operator in ("eq", "contains"):
        with pytest.raises(ValidationError):
            WhereClauseDto.model_validate({"field": "summary", "operator": operator})
    assert WhereClauseDto.model_validate({"field": "summary", "operator": "exists"}).value is None
    assert (
        WhereClauseDto.model_validate(
            {"field": "summary", "operator": "exists", "value": False}
        ).value
        is False
    )
    for invalid in (None, "false", 0):
        with pytest.raises(ValidationError):
            WhereClauseDto.model_validate(
                {"field": "summary", "operator": "exists", "value": invalid}
            )


@pytest.mark.parametrize("nonfinite", [math.nan, math.inf, -math.inf])
def test_json_input_rejects_nonfinite_values_at_any_nested_depth(nonfinite: float) -> None:
    value = {"nested": [{"bad": nonfinite}]}
    with pytest.raises(ValidationError):
        CreateRequest.model_validate(create_payload() | {"fields": value})
    with pytest.raises(ValidationError):
        CreateRequirementRequest.model_validate(create_requirement_payload() | {"fields": value})
    with pytest.raises(ValidationError):
        UpdateRequest.model_validate(
            update_payload() | {"operations": [{"op": "set", "field": "summary", "value": value}]}
        )
    with pytest.raises(ValidationError):
        WhereClauseDto.model_validate({"field": "summary", "operator": "eq", "value": value})


def test_read_request_bounds_and_defaults_are_strict_and_immutable() -> None:
    first = QueryRequestDto()
    second = QueryRequestDto()

    assert first.where == second.where == ()
    assert first.select == second.select == ()
    assert isinstance(first.where, tuple)
    with pytest.raises(ValidationError):
        QueryRequestDto.model_validate({"limit": True})
    with pytest.raises(ValidationError):
        ExploreRequest.model_validate({"text": "demo", "limit": 1001})
    with pytest.raises(ValidationError):
        NodeRequest.model_validate({"record_id": ""})
    with pytest.raises(ValidationError):
        UpdateRequest.model_validate(update_payload() | {"operations": []})


@dataclass(frozen=True)
class _FrozenDomainRecord:
    record_id: str
    record_type: str
    revision: int
    state: str
    data: object


def test_frozen_output_envelopes_keep_current_and_historical_cards_separate() -> None:
    source = {"id": "task.demo", "type": "task", "summary": "Demo"}
    current = CurrentRecordCard.from_domain(source)
    historical = HistoricalRecordCard.from_domain(source | {"removed_later": "retained"})
    source["summary"] = "changed"

    assert current.model_dump()["summary"] == "Demo"
    assert historical.model_dump()["removed_later"] == "retained"
    with pytest.raises(ValidationError):
        CurrentRecordCard.from_domain({"id": "task.demo"})
    with pytest.raises(ValidationError):
        HistoricalRecordCard.from_domain({"id": "", "type": "task"})
    with pytest.raises(ValidationError):
        CurrentRecordCard.from_domain({"id": "task.demo", "type": "task", "_meta": {"revision": 0}})

    durable = DurableRecordReply.from_domain(
        _FrozenDomainRecord(
            "task.demo",
            "task",
            0,
            "present",
            MappingProxyType({"id": "task.demo", "type": "task", "removed_later": "retained"}),
        )
    )
    mutation = MutationReply.from_domain(
        {
            "transaction_id": TRANSACTION_ID,
            "transaction_hash": TRANSACTION_HASH,
            "recovered_transactions": (TRANSACTION_ID,),
            "idempotent": False,
            "record": durable,
        }
    )
    recovery = RecoveryReply.from_domain(
        {
            "committed_transactions": (TRANSACTION_ID,),
            "cleaned_transactions": (),
            "quarantined_transactions": (),
        }
    )

    assert mutation.record == durable
    assert recovery.committed_transactions == (TRANSACTION_ID,)
    with pytest.raises(ValidationError):
        MutationReply.model_validate(mutation.model_dump() | {"transaction_id": "mcp-" + "A" * 64})


@pytest.mark.parametrize("card_type", [CurrentRecordCard, HistoricalRecordCard])
def test_record_cards_reject_explicit_null_metadata(
    card_type: type[CurrentRecordCard] | type[HistoricalRecordCard],
) -> None:
    with pytest.raises(ValidationError):
        card_type.from_domain({"id": "task.demo", "type": "task", "_meta": None})


@pytest.mark.parametrize("card_type", [CurrentRecordCard, HistoricalRecordCard])
@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"revision": 1},
        {"last_transaction": TRANSACTION_ID},
        {"revision": 1, "last_transaction": TRANSACTION_ID, "extra": True},
        {"revision": False, "last_transaction": TRANSACTION_ID},
        {"revision": 0, "last_transaction": TRANSACTION_ID},
        {"revision": "1", "last_transaction": TRANSACTION_ID},
        {"revision": 1, "last_transaction": "mcp-" + "A" * 64},
        {"revision": 1, "last_transaction": 1},
    ],
)
def test_record_cards_reject_other_invalid_metadata_shapes(
    card_type: type[CurrentRecordCard] | type[HistoricalRecordCard],
    metadata: object,
) -> None:
    with pytest.raises(ValidationError):
        card_type.from_domain({"id": "task.demo", "type": "task", "_meta": metadata})


@pytest.mark.parametrize("card_type", [CurrentRecordCard, HistoricalRecordCard])
def test_record_cards_accept_exact_valid_metadata(
    card_type: type[CurrentRecordCard] | type[HistoricalRecordCard],
) -> None:
    card = card_type.from_domain(
        {
            "id": "task.demo",
            "type": "task",
            "_meta": {"revision": 1, "last_transaction": TRANSACTION_ID},
        }
    )

    assert card.model_dump()["_meta"] == {
        "revision": 1,
        "last_transaction": TRANSACTION_ID,
    }


@pytest.mark.parametrize("card_type", [CurrentRecordCard, HistoricalRecordCard])
@pytest.mark.parametrize(
    "metadata",
    [
        {
            "revision": 1,
            "last_transaction": TRANSACTION_ID,
            "schema_version": "asgs-record/task/v1",
        },
        {
            "revision": 1,
            "last_transaction": TRANSACTION_ID,
            "schema_version": "asgs-record/task/v1",
            "migration_state": "complete",
            "missing_fields": [],
            "migration_notes": [],
        },
        {
            "revision": 1,
            "last_transaction": TRANSACTION_ID,
            "schema_version": "asgs-record/task/legacy-incomplete/v0",
            "migration_state": "legacy_incomplete",
            "missing_fields": ["status"],
            "migration_notes": ["status was not present in the legacy record"],
        },
    ],
    ids=["strict", "migration-complete", "legacy-incomplete"],
)
def test_record_cards_preserve_all_known_metadata_and_freeze_the_caller(
    card_type: type[CurrentRecordCard] | type[HistoricalRecordCard],
    metadata: dict[str, object],
) -> None:
    source_metadata = {
        key: list(value) if isinstance(value, list) else value for key, value in metadata.items()
    }
    source = {"id": "task.demo", "type": "task", "_meta": source_metadata}
    expected = {
        key: list(value) if isinstance(value, list) else value
        for key, value in source_metadata.items()
    }

    card = card_type.from_domain(source)
    for value in source_metadata.values():
        if isinstance(value, list):
            value.append("caller mutation")
    source_metadata["revision"] = 99

    assert card.model_dump()["_meta"] == expected
    assert card.model_dump(mode="json")["_meta"] == expected


@pytest.mark.parametrize("card_type", [CurrentRecordCard, HistoricalRecordCard])
@pytest.mark.parametrize(
    "metadata",
    [
        {
            "revision": 1,
            "last_transaction": TRANSACTION_ID,
            "schema_version": None,
        },
        {
            "revision": 1,
            "last_transaction": TRANSACTION_ID,
            "schema_version": "asgs-record/plan/v1",
        },
        {
            "revision": 1,
            "last_transaction": TRANSACTION_ID,
            "schema_version": "asgs-record/task/v1",
            "migration_state": "legacy_incomplete",
            "missing_fields": ["status"],
            "migration_notes": [],
        },
        {
            "revision": 1,
            "last_transaction": TRANSACTION_ID,
            "schema_version": "asgs-record/task/legacy-incomplete/v0",
            "migration_state": "legacy_incomplete",
            "missing_fields": [],
            "migration_notes": [],
        },
    ],
    ids=["explicit-null", "schema-type-mismatch", "illegal-state", "empty-missing-fields"],
)
def test_record_cards_reject_invalid_versioned_metadata(
    card_type: type[CurrentRecordCard] | type[HistoricalRecordCard],
    metadata: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        card_type.from_domain({"id": "task.demo", "type": "task", "_meta": metadata})


def test_live_reply_shapes_and_fixed_attach_root_convert_domain_models() -> None:
    card = CurrentRecordCard.from_domain({"id": "task.demo", "type": "task", "summary": "Demo"})
    status = StatusReply.from_domain(
        {
            "project_id": UUID(WORKSPACE_ID),
            "project_name": "Demo",
            "state_root": "C:/state",
            "engine_version": "1.0",
            "registry_revision": 1,
            "records": 1,
            "references": 0,
        }
    )
    query = QueryReply.from_domain({"records": (card,), "total": 1})
    node = NodeReply.from_domain(
        {"nodes": ({"record_id": "task.demo", "record_type": "task", "data": card},), "edges": ()}
    )
    explore = ExploreReply.from_domain(
        {
            "query": "demo",
            "limit": 1,
            "matches": (
                {
                    "record_id": "task.demo",
                    "record_type": "task",
                    "score": 1.0,
                    "matched_fields": ("summary",),
                    "card": card,
                },
            ),
        }
    )
    attached = WorkspaceAttachReply.from_domain(
        {
            "project_id": UUID(WORKSPACE_ID),
            "workspace_id": UUID(WORKSPACE_ID),
            "project_name": "Demo",
            "branch": "main",
            "root": ".",
        }
    )

    assert status.model_dump(mode="json")["project_id"] == WORKSPACE_ID
    assert query.records == (card,) and node.nodes[0].data == card
    assert explore.matches[0].score == 1.0 and attached.root == "."
    with pytest.raises(ValidationError):
        WorkspaceAttachReply.model_validate(attached.model_dump() | {"root": "C:/outside"})


def test_static_annotations_exactly_cover_all_tools() -> None:
    assert set(TOOL_ANNOTATIONS) == {
        "asgs_status",
        "asgs_query",
        "asgs_node",
        "asgs_explore",
        "asgs_audit_adoption",
        "asgs_workspace_attach",
        "asgs_agent_declare",
        "asgs_record_create",
        "asgs_create_requirement",
        "asgs_record_update",
        "asgs_record_delete",
        "asgs_plan_bundle",
        "asgs_definition_lifecycle",
        "asgs_execution_status",
        "asgs_completion",
        "asgs_record_test_evidence",
        "asgs_migrate_plan",
        "asgs_test_catalog",
        "asgs_execute_test_binding",
        "asgs_test_fix_analyze",
        "asgs_test_fix_apply",
        "asgs_test_case_migration_preview",
        "asgs_migrate_test_case",
        "asgs_recover_transactions",
        "asgs_architecture_query",
        "asgs_architecture_mutate",
        "asgs_approval",
        "asgs_approval_pending_list",
        "asgs_cancel_plan",
        "asgs_todo",
        "asgs_todo_list",
        "asgs_todo_preview",
        "asgs_todo_import",
        "asgs_steer",
        "asgs_steer_classify",
        "asgs_steer_list",
        "asgs_plan_ready_frontier",
        "asgs_start_frontier",
        "asgs_extreme",
        "asgs_extreme_inspect",
        "asgs_worktree_list",
        "asgs_worktree_query",
        "asgs_file_open",
        "asgs_file_read",
        "asgs_file_write",
        "asgs_file_close",
        "asgs_feedback_health",
        "asgs_feedback_create",
        "asgs_feedback_list",
        "asgs_feedback_get",
        "asgs_feedback_triage",
        "asgs_feedback_resolve",
        "asgs_feedback_reject",
        "asgs_feedback_import_markdown",
    }
    assert all(isinstance(annotation, ToolAnnotations) for annotation in TOOL_ANNOTATIONS.values())
    assert TOOL_ANNOTATIONS["asgs_record_delete"].destructiveHint is True
    assert TOOL_ANNOTATIONS["asgs_plan_bundle"].destructiveHint is True
    assert TOOL_ANNOTATIONS["asgs_workspace_attach"].idempotentHint is False
    assert all(
        TOOL_ANNOTATIONS[name].idempotentHint is True
        for name in WRITE_AND_RECOVERY_TOOL_NAMES
        - {
            "asgs_approval",
            "asgs_todo",
            "asgs_extreme",
            "asgs_file_write",
            "asgs_agent_declare",
        }
    )
    assert TOOL_ANNOTATIONS["asgs_architecture_query"].readOnlyHint is True
    assert TOOL_ANNOTATIONS["asgs_architecture_mutate"].readOnlyHint is False
    assert TOOL_ANNOTATIONS["asgs_architecture_mutate"].destructiveHint is True
    assert TOOL_ANNOTATIONS["asgs_architecture_mutate"].idempotentHint is False
    assert "asgs_architecture_mutate" not in WRITE_AND_RECOVERY_TOOL_NAMES
    # Approval is a local-object write with a per-object revision CAS and no
    # durable journal: a replayed action either rebinds (revision advances) or
    # conflicts, so it is deliberately not marked idempotent.
    assert "asgs_approval" in WRITE_AND_RECOVERY_TOOL_NAMES
    assert TOOL_ANNOTATIONS["asgs_approval"].readOnlyHint is False
    assert TOOL_ANNOTATIONS["asgs_approval"].destructiveHint is False
    assert TOOL_ANNOTATIONS["asgs_approval"].idempotentHint is False
    assert TOOL_ANNOTATIONS["asgs_approval_pending_list"].readOnlyHint is True
    assert TOOL_ANNOTATIONS["asgs_approval_pending_list"].idempotentHint is True
    assert "asgs_approval_pending_list" not in WRITE_AND_RECOVERY_TOOL_NAMES
    # Todo is a local-object lifecycle write: sealing is idempotent, unsealing
    # is a one-shot transfer, and dumping replays idempotently, so the mixed
    # tool is deliberately not marked idempotent (matching asgs_approval).
    assert "asgs_todo" in WRITE_AND_RECOVERY_TOOL_NAMES
    assert TOOL_ANNOTATIONS["asgs_todo"].readOnlyHint is False
    assert TOOL_ANNOTATIONS["asgs_todo"].destructiveHint is False
    assert TOOL_ANNOTATIONS["asgs_todo"].idempotentHint is False
    assert TOOL_ANNOTATIONS["asgs_todo_list"].readOnlyHint is True
    assert TOOL_ANNOTATIONS["asgs_todo_list"].idempotentHint is True
    assert "asgs_todo_list" not in WRITE_AND_RECOVERY_TOOL_NAMES


def test_architecture_query_request_is_a_closed_read_only_tagged_union() -> None:
    listed = ArchitectureQueryRequest.model_validate({"action": "list_guides"})
    assert listed.action == "list_guides"
    guide = ArchitectureQueryRequest.model_validate(
        {"action": "get_guide", "guide_id": "architecture.main"}
    )
    assert guide.root.guide_id == "architecture.main"
    links = ArchitectureQueryRequest.model_validate(
        {"action": "get_links", "subject": {"kind": "Todo", "id": "todo.example"}}
    )
    assert links.root.subject.kind == "Todo"
    assert links.root.subject.id == "todo.example"
    for invalid in (
        {"action": "get_guide"},
        {"action": "get_links"},
        {"action": "list_guides", "guide_id": "architecture.main"},
        {"action": "get_guide", "guide_id": "architecture.main", "storage": "git"},
        {"action": "get_links", "subject": LINK_SUBJECT, "selector": "git"},
        {
            "action": "get_guide",
            "guide_id": "architecture.main",
            "repo_path": ".agent-state/assets/architecture/architecture.main.yaml",
        },
        {"action": "browse_guides"},
        {},
    ):
        with pytest.raises(ValidationError):
            ArchitectureQueryRequest.model_validate(invalid)


def test_architecture_mutate_request_is_a_closed_tagged_union_without_yaml_or_paths() -> None:
    created = ArchitectureMutateRequest.model_validate(
        {"action": "create_guide", "guide": guide_payload()}
    )
    assert created.root.guide.id == "architecture.main"
    assert created.root.guide.asset_revision == 1
    replaced = ArchitectureMutateRequest.model_validate(
        {
            "action": "replace_guide",
            "guide": guide_payload(asset_revision=2),
            "expected_revision": 1,
        }
    )
    assert replaced.root.expected_revision == 1
    section = ArchitectureMutateRequest.model_validate(
        {
            "action": "update_section",
            "guide_id": "architecture.main",
            "section": guide_payload()["sections"][0],
            "expected_revision": 1,
        }
    )
    assert section.root.section.id == "module.planning"
    archived = ArchitectureMutateRequest.model_validate(
        {"action": "archive_guide", "guide_id": "architecture.main", "expected_revision": 1}
    )
    assert archived.root.guide_id == "architecture.main"
    linked = ArchitectureMutateRequest.model_validate(
        {"action": "link_material", "subject": LINK_SUBJECT, "material": LINK_MATERIAL}
    )
    assert linked.root.subject.kind == "Plan"
    unlinked = ArchitectureMutateRequest.model_validate(
        {
            "action": "unlink_material",
            "subject": LINK_SUBJECT,
            "guide_id": "architecture.main",
            "section_ids": ["module.planning"],
            "expected_revision": 1,
        }
    )
    assert unlinked.root.section_ids == ("module.planning",)
    for invalid in (
        {"action": "create_guide"},
        {"action": "create_guide", "guide": guide_payload(), "expected_revision": 1},
        {"action": "replace_guide", "guide": guide_payload(asset_revision=2)},
        {
            "action": "update_section",
            "guide_id": "architecture.main",
            "section": guide_payload()["sections"][0],
        },
        {"action": "archive_guide", "guide_id": "architecture.main"},
        {
            "action": "unlink_material",
            "subject": LINK_SUBJECT,
            "guide_id": "architecture.main",
            "section_ids": ["module.planning"],
        },
        {
            "action": "link_material",
            "subject": LINK_SUBJECT,
            "material": LINK_MATERIAL,
            "storage": "local",
        },
        {"action": "create_guide", "guide": guide_payload(), "yaml": "schema: injected"},
        {
            "action": "archive_guide",
            "guide_id": "architecture.main",
            "expected_revision": 1,
            "mutations": [],
        },
        {
            "action": "archive_guide",
            "guide_id": "architecture.main",
            "expected_revision": 1,
            "repo_path": ".agent-state/assets/architecture/architecture.main.yaml",
        },
        {"action": "destroy_guide", "guide_id": "architecture.main", "expected_revision": 1},
        {},
    ):
        with pytest.raises(ValidationError):
            ArchitectureMutateRequest.model_validate(invalid)


def test_link_material_expected_revision_must_be_omitted_instead_of_null() -> None:
    with pytest.raises(ValidationError):
        ArchitectureMutateRequest.model_validate(
            {
                "action": "link_material",
                "subject": LINK_SUBJECT,
                "material": LINK_MATERIAL,
                "expected_revision": None,
            }
        )
    linked = ArchitectureMutateRequest.model_validate(
        {
            "action": "link_material",
            "subject": LINK_SUBJECT,
            "material": LINK_MATERIAL,
            "expected_revision": 2,
        }
    )
    assert linked.root.expected_revision == 2


def test_architecture_guide_documents_are_validated_at_the_wire_boundary() -> None:
    for invalid in (
        {"source_commit": "short-hash"},
        {"source_commit": "F" * 40},
        {"id": "a/b"},
        {"id": ""},
        {"asset_revision": 0},
        {"summary": None},
        {"sections": []},
        {"sections": [{"id": "module.planning", "kind": "module", "title": "T", "summary": "S"}]},
        {"unknown_field": True},
    ):
        with pytest.raises(ValidationError):
            ArchitectureMutateRequest.model_validate(
                {"action": "create_guide", "guide": guide_payload(**invalid)}
            )


def test_architecture_subjects_accept_todo_and_git_kinds_but_no_unknown_kind() -> None:
    for kind in (
        "Requirement",
        "Plan",
        "PlanStage",
        "Task",
        "ModuleTestCase",
        "UserJourneyTestCase",
        "Todo",
    ):
        request = ArchitectureQueryRequest.model_validate(
            {"action": "get_links", "subject": {"kind": kind, "id": "subject.example"}}
        )
        assert request.root.subject.kind == kind
    for kind in ("Approval", "Result", "todo", "storage"):
        with pytest.raises(ValidationError):
            ArchitectureQueryRequest.model_validate(
                {"action": "get_links", "subject": {"kind": kind, "id": "subject.example"}}
            )


def test_architecture_replies_expose_structured_guides_and_links_in_wire_format() -> None:
    guide = ArchitectureGuide.model_validate(guide_payload())
    guide_wire = ArchitectureGuideReply(guide=guide).model_dump(mode="json")
    assert set(guide_wire) == {"guide"}
    assert guide_wire["guide"]["schema"] == "asgs-architecture-guide/v1"
    assert "guide_schema" not in guide_wire["guide"]
    assert "summary" in guide_wire["guide"]
    assert guide_wire["guide"]["attributes"] == {}
    assert guide_wire["guide"]["sections"][0]["attributes"] == {}
    assert ArchitectureGuide.model_validate(guide_wire["guide"]) == guide

    links = ArchitectureLinkSet.model_validate(
        {
            "schema": "asgs-architecture-links/v1",
            "asset_revision": 1,
            "subject": LINK_SUBJECT,
            "materials": [LINK_MATERIAL],
        }
    )
    links_wire = ArchitectureLinksReply(links=links).model_dump(mode="json")
    assert links_wire["links"]["schema"] == "asgs-architecture-links/v1"
    assert links_wire["links"]["subject"] == LINK_SUBJECT
    assert "link_schema" not in links_wire["links"]

    assert ArchitectureGetLinksReply(links=None).model_dump(mode="json") == {"links": None}
    assert ArchitectureArchivedReply(guide_id="architecture.main", archived=True).model_dump(
        mode="json"
    ) == {"guide_id": "architecture.main", "archived": True}
    listing = ArchitectureListGuidesReply.from_domain(
        {
            "guides": (
                {
                    "guide_id": "architecture.main",
                    "title": "ASGS architecture guide",
                    "summary": "Business meaning beside code locations",
                    "asset_revision": 1,
                    "source_commit": "a" * 40,
                },
            )
        }
    ).model_dump(mode="json")
    assert listing["guides"][0]["guide_id"] == "architecture.main"
    assert listing["guides"][0]["asset_revision"] == 1


def test_guide_reply_wire_round_trips_back_into_a_strict_create_request() -> None:
    guide = ArchitectureGuide.model_validate(guide_payload())
    wire = ArchitectureGuideReply(guide=guide).model_dump(mode="json")["guide"]
    assert isinstance(wire, dict)

    revalidated = ArchitectureMutateRequest.model_validate(
        {"action": "create_guide", "guide": wire}
    )

    assert revalidated.root.guide == guide


def test_architecture_request_schemas_are_closed_tagged_unions_without_workspace_ids() -> None:
    for request_type in (ArchitectureQueryRequest, ArchitectureMutateRequest):
        schema = request_type.model_json_schema()
        assert schema["discriminator"]["propertyName"] == "action"
        assert schema["oneOf"]
        alternatives = schema["$defs"]
        assert all(
            item["additionalProperties"] is False
            for item in alternatives.values()
            if item.get("type") == "object"
        )
        assert all(
            "workspace_id" not in item.get("properties", {})
            for item in alternatives.values()
            if item.get("type") == "object"
        )


def approval_pending_payload() -> dict[str, object]:
    return {
        "workspace_id": WORKSPACE_ID,
        "request_id": "approval-pending-1",
        "action": "set_approval_pending",
        "subject_type": "plan",
        "subject_id": "plan.demo",
    }


def test_approval_request_is_a_closed_tagged_union_without_escape_hatches() -> None:
    pending = ApprovalRequest.model_validate(approval_pending_payload())
    assert pending.action == "set_approval_pending"
    assert pending.workspace_id == WORKSPACE_ID
    assert pending.root.subject_id == "plan.demo"
    assert pending.root.subject_commit is None

    state = ApprovalRequest.model_validate(
        {
            "workspace_id": WORKSPACE_ID,
            "request_id": "approval-state-1",
            "action": "set_approval_state",
            "subject_type": "requirement",
            "subject_id": "requirement.demo",
            "expected_revision": 0,
            "state": "approved",
        }
    )
    assert state.action == "set_approval_state"
    assert state.root.state == "approved"
    assert state.root.expected_revision == 0
    assert state.root.note is None

    resubmit = ApprovalRequest.model_validate(
        {
            "workspace_id": WORKSPACE_ID,
            "request_id": "approval-resubmit-1",
            "action": "resubmit_stale_approval",
            "subject_type": "plan",
            "subject_id": "plan.demo",
            "expected_revision": 1,
        }
    )
    assert resubmit.action == "resubmit_stale_approval"
    assert resubmit.root.expected_revision == 1

    # The state literal is the closed §2.3 target set: pending re-entry runs
    # through set_approval_pending / resubmit_stale_approval, and
    # public_publish is deferred, so neither is a valid wire target.
    for invalid in (
        {},
        {"action": "set_approval_state"},
        {"action": "set_approval_state", "subject_type": "plan", "subject_id": "plan.demo"},
        {
            "action": "set_approval_state",
            "subject_type": "public_publish",
            "subject_id": "plan.demo",
            "expected_revision": 0,
            "state": "approved",
        },
        {
            "action": "set_approval_state",
            "subject_type": "plan",
            "subject_id": "plan.demo",
            "expected_revision": 0,
            "state": "pending",
        },
        {
            "action": "set_approval_pending",
            "subject_type": "plan",
            "subject_id": "plan.demo",
            "yaml": "approvals/plan/plan.demo.yaml",
        },
        {
            "action": "set_approval_state",
            "subject_type": "plan",
            "subject_id": "plan.demo",
            "expected_revision": 0,
            "state": "approved",
            "mutations": [],
        },
    ):
        with pytest.raises(ValidationError):
            ApprovalRequest.model_validate(invalid)

    schema = ApprovalRequest.model_json_schema()
    assert schema["discriminator"]["propertyName"] == "action"
    assert schema["oneOf"]
    assert all(
        item["additionalProperties"] is False
        for item in schema["$defs"].values()
        if item.get("type") == "object"
    )
    for item in schema["$defs"].values():
        if item.get("type") != "object":
            continue
        properties = set(item.get("properties", {}))
        assert not (properties & {"repo_path", "yaml", "storage", "selector", "mutations"})


def test_approval_replies_project_the_view_without_transaction_identity() -> None:
    payload = {
        "id": "plan:plan.demo",
        "subject_type": "plan",
        "subject_id": "plan.demo",
        "subject_digest": "digest-" + "a" * 32,
        "state": "approved",
        "revision": 1,
        "stale": False,
        "note": None,
    }
    reply = ApprovalReply.model_validate(payload)
    assert reply.model_dump(mode="json") == payload
    assert "transaction_id" not in reply.model_dump(mode="json")
    assert "transaction_hash" not in reply.model_dump(mode="json")

    listing = ApprovalPendingListReply.model_validate(
        {
            "approvals": [
                payload,
                {
                    **payload,
                    "id": "requirement:requirement.demo",
                    "subject_type": "requirement",
                    "subject_id": "requirement.demo",
                    "state": "pending",
                    "revision": 0,
                    "stale": True,
                },
            ]
        }
    )
    assert [item.subject_id for item in listing.approvals] == [
        "plan.demo",
        "requirement.demo",
    ]
    assert [item.stale for item in listing.approvals] == [False, True]
    with pytest.raises(TypeError):
        ApprovalPendingListReply.model_validate({"approvals": "none"})
