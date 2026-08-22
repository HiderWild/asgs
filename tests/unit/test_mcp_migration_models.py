"""Strict wire and reply contracts for the closed ``asgs_migrate_plan`` action."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from asgs.mcp.models import (
    MigratePlanReply,
    MigratePlanRequest,
    TOOL_ANNOTATIONS,
    WRITE_AND_RECOVERY_TOOL_NAMES,
)

WORKSPACE_ID = "00000000-0000-4000-8000-000000000001"
_MCP_TRANSACTION_ID = "mcp-" + "a" * 64
_TRANSACTION_HASH = "sha256:" + "b" * 64


def _request() -> dict[str, object]:
    return {
        "action": "migrate_plan",
        "workspace_id": WORKSPACE_ID,
        "request_id": "migrate-wire",
        "plan_id": "plan.one",
    }


def test_valid_migrate_plan_request_parses_as_a_closed_tagged_action() -> None:
    request = MigratePlanRequest.model_validate(_request())

    assert request.action == "migrate_plan"
    assert request.workspace_id == WORKSPACE_ID
    assert request.request_id == "migrate-wire"
    assert request.plan_id == "plan.one"
    assert request.model_dump_one_level() == _request()


@pytest.mark.parametrize(
    ("broken", "fragment"),
    [
        ({"action": "delete_plan"}, "migrate_plan"),
        ({"action": "arbitrary_mutation"}, "migrate_plan"),
        ({}, "action"),
        ({"action": "migrate_plan", "workspace_id": WORKSPACE_ID, "request_id": "x"}, "plan_id"),
        ({"action": "migrate_plan", "workspace_id": WORKSPACE_ID, "plan_id": "p"}, "request_id"),
        ({"action": "migrate_plan", "request_id": "x", "plan_id": "p"}, "workspace_id"),
        ({**_request(), "workspace_id": "not-a-uuid"}, "UUID"),
        ({**_request(), "workspace_id": "00112233-4455-6677-8899-AABBCCDDEEFF"}, "canonical"),
        ({**_request(), "plan_id": 7}, "string_type"),
    ],
)
def test_illegal_migrate_plan_requests_are_rejected(
    broken: dict[str, object], fragment: str
) -> None:
    with pytest.raises(ValidationError) as caught:
        MigratePlanRequest.model_validate(broken)
    assert fragment in str(caught.value)


@pytest.mark.parametrize(
    ("forbidden_field", "value"),
    [
        ("mutations", []),
        ("repo_path", ".agent-state/records/plan/plan.one.yaml"),
        ("yaml", "plan_id: plan.one"),
        ("operations", [{"op": "set", "field": "summary", "value": "x"}]),
        ("unexpected", True),
    ],
)
def test_migrate_plan_never_accepts_arbitrary_mutation_surfaces(
    forbidden_field: str, value: object
) -> None:
    payload = {**_request(), forbidden_field: value}
    with pytest.raises(ValidationError) as caught:
        MigratePlanRequest.model_validate(payload)
    assert "extra_forbidden" in str(caught.value)


def _after_data() -> dict[str, object]:
    return {
        "id": "plan.one",
        "type": "Plan",
        "summary": "Migrate atomic",
        "requirement_ids": ["requirement.one"],
        "execution_status": "not_started",
        "_meta": {
            "revision": 1,
            "last_transaction": _MCP_TRANSACTION_ID,
            "schema_version": "asgs-record/Plan/v1",
            "migration_state": "complete",
            "missing_fields": [],
            "migration_notes": [],
        },
    }


def _delete_change() -> dict[str, object]:
    return {
        "operation": "delete",
        "record_id": "plan.one",
        "record_type": "plan",
        "revision": 0,
        "state": "deleted",
        "after_record": None,
    }


def _create_change() -> dict[str, object]:
    return {
        "operation": "create",
        "record_id": "plan.one",
        "record_type": "Plan",
        "revision": 1,
        "state": "present",
        "after_record": {
            "record_id": "plan.one",
            "record_type": "Plan",
            "revision": 1,
            "state": "present",
            "data": _after_data(),
        },
    }


def _reply() -> dict[str, object]:
    return {
        "action": "migrate_plan",
        "transaction_id": _MCP_TRANSACTION_ID,
        "transaction_hash": _TRANSACTION_HASH,
        "recovered_transactions": (),
        "idempotent": False,
        "changes": (_delete_change(), _create_change()),
    }


def test_migrate_plan_reply_parses_delete_and_create_durable_changes() -> None:
    reply = MigratePlanReply.from_domain(_reply())

    assert reply.action == "migrate_plan"
    assert reply.transaction_id == _MCP_TRANSACTION_ID
    assert reply.transaction_hash == _TRANSACTION_HASH
    assert reply.recovered_transactions == ()
    assert reply.idempotent is False
    assert len(reply.changes) == 2
    assert reply.changes[0].operation == "delete"
    assert reply.changes[0].state == "deleted"
    assert reply.changes[0].after_record is None
    assert reply.changes[1].operation == "create"
    assert reply.changes[1].state == "present"
    assert reply.changes[1].after_record is not None
    assert reply.changes[1].after_record.record_type == "Plan"


@pytest.mark.parametrize(
    ("broken", "fragment"),
    [
        ({**_reply(), "changes": ()}, "changes"),
        ({**_reply(), "transaction_id": "plain"}, "transaction_id"),
        ({**_reply(), "transaction_hash": "nope"}, "transaction_hash"),
        ({**_reply(), "action": "plan_bundle"}, "migrate_plan"),
    ],
)
def test_invalid_migrate_plan_replies_are_rejected(
    broken: dict[str, object], fragment: str
) -> None:
    with pytest.raises(ValidationError) as caught:
        MigratePlanReply.from_domain(broken)
    assert fragment in str(caught.value)


def test_delete_change_requires_deleted_state_without_after_record() -> None:
    broken_delete = {
        "operation": "delete",
        "record_id": "plan.one",
        "record_type": "plan",
        "revision": 0,
        "state": "deleted",
        "after_record": _create_change()["after_record"],
    }
    with pytest.raises(ValidationError):
        MigratePlanReply.from_domain({**_reply(), "changes": (broken_delete,)})


def test_migrate_plan_is_a_registered_destructive_loopback_write_tool() -> None:
    assert "asgs_migrate_plan" in TOOL_ANNOTATIONS
    assert TOOL_ANNOTATIONS["asgs_migrate_plan"].readOnlyHint is False
    assert TOOL_ANNOTATIONS["asgs_migrate_plan"].destructiveHint is True
    assert TOOL_ANNOTATIONS["asgs_migrate_plan"].idempotentHint is True
    assert "asgs_migrate_plan" in WRITE_AND_RECOVERY_TOOL_NAMES
