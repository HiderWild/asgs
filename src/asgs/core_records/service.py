"""Narrow static-definition lifecycle commands backed by one v3 bundle."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from typing import Literal
from uuid import UUID

from asgs.application import AsgsApplication
from asgs.commands import RecordBundleCommand, SetOperation, UpdateRecordCommand
from asgs.commands.operations import strict_json_equal
from asgs.core_records.models import CONTRACT_RECORD_TYPES, TEST_CASE_RECORD_TYPES
from asgs.definitions import definition_digest
from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext
from asgs.records import LoadedRecord
from asgs.schema.models import Registry
from asgs.transactions.bundle_writer import (
    McpBundleCommitResult,
    SemanticBundleAction,
    commit_mcp_semantic_bundle_action,
)
from asgs.transactions.evidence import DurableRecord, decode_historical_record
from asgs.transactions.hashing import semantic_hash
from asgs.transactions.mcp_models import McpTransactionPlanV3
from asgs.workspaces import WorkspaceCatalog


DefinitionLifecycleAction = Literal[
    "retire_requirement",
    "retire_agent_profile",
    "retire_test_case",
    "activate_contract",
    "retire_contract",
]
_LIFECYCLE_TARGETS: dict[
    DefinitionLifecycleAction, tuple[frozenset[str], str, frozenset[str], str]
] = {
    "retire_requirement": (
        frozenset({"Requirement"}),
        "lifecycle_status",
        frozenset({"active"}),
        "retired",
    ),
    "retire_agent_profile": (
        frozenset({"AgentBootstrapProfile"}),
        "status",
        frozenset({"active"}),
        "retired",
    ),
    "retire_test_case": (
        TEST_CASE_RECORD_TYPES,
        "definition_status",
        frozenset({"active"}),
        "retired",
    ),
    "activate_contract": (
        CONTRACT_RECORD_TYPES,
        "status",
        frozenset({"provisional"}),
        "active",
    ),
    "retire_contract": (
        CONTRACT_RECORD_TYPES,
        "status",
        frozenset({"provisional", "active"}),
        "retired",
    ),
}
_MOCK_FIELDS = ("mock_path", "mock_digest", "mock_contract_digest")
_IDENTITY_FIELDS = frozenset({"id", "type", "_meta"})


def _invalid_lifecycle_target(record_id: str, action: DefinitionLifecycleAction) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "Static definition lifecycle target is invalid.",
        details={"record_id": record_id, "action": action},
    )


def _mock_contract_digest_after_status(
    record: LoadedRecord,
    *,
    action: DefinitionLifecycleAction,
    status: str,
    registry: Registry,
) -> str | None:
    present = tuple(field in record.data for field in _MOCK_FIELDS)
    if not any(present):
        return None
    if not all(present):
        raise _invalid_lifecycle_target(record.record_id, action)
    after = LoadedRecord(
        record.record_id,
        record.type,
        record.repo_path,
        {**record.data, "status": status},
        record.raw_bytes,
    )
    try:
        return definition_digest(after, registry)
    except (TypeError, ValueError):
        raise _invalid_lifecycle_target(record.record_id, action) from None


def _invalid_lifecycle_state(
    record_id: str,
    field: str,
    current: object,
    target: str,
    action: DefinitionLifecycleAction,
) -> AsgsError:
    """Mirror the final mutation policy when a new action is not transitionable."""
    return AsgsError(
        ErrorCode.INVALID_STATE_TRANSITION,
        "Generic record mutation is not permitted in the current lifecycle state.",
        details={
            "record_id": record_id,
            "field": field,
            "current": current,
            "requested": target,
            "required_command": action,
        },
    )


def _definition_lifecycle_fingerprint(
    *,
    workspace_id: UUID,
    request_id: str,
    action: DefinitionLifecycleAction,
    record_id: str,
    expected_revision: int,
) -> str:
    """Bind a lifecycle request to its closed typed meaning, not raw writes."""
    return semantic_hash(
        {
            "schema": "asgs-mcp-definition-lifecycle-action/v1",
            "action": action,
            "workspace_id": str(workspace_id),
            "request_id": request_id,
            "record_id": record_id,
            "expected_revision": expected_revision,
        }
    )


def _resolved_lifecycle_bundle(
    opened: AsgsApplication,
    *,
    workspace_id: UUID,
    request_id: str,
    action: DefinitionLifecycleAction,
    record_id: str,
    expected_revision: int,
) -> RecordBundleCommand:
    """Resolve the one fresh lifecycle update while the semantic writer holds its lock."""
    record = opened.records.by_id.get(record_id)
    allowed_types, state_field, source_states, target_state = _LIFECYCLE_TARGETS[action]
    if record is None or record.type not in allowed_types:
        raise _invalid_lifecycle_target(record_id, action)
    current = record.data.get(state_field)
    if current not in source_states:
        raise _invalid_lifecycle_state(record_id, state_field, current, target_state, action)
    operations: list[SetOperation] = [SetOperation(field=state_field, value=target_state)]
    if record.type in CONTRACT_RECORD_TYPES:
        digest = _mock_contract_digest_after_status(
            record,
            action=action,
            status=target_state,
            registry=opened.registry,
        )
        if digest is not None:
            operations.append(SetOperation(field="mock_contract_digest", value=digest))
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=action,
        commands=(
            UpdateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type=record.type,
                record_id=record_id,
                expected_revision=expected_revision,
                operations=tuple(operations),
            ),
        ),
    )


def _decode_lifecycle_historical_update(
    plan: McpTransactionPlanV3,
) -> tuple[DurableRecord, DurableRecord]:
    """Read only one update's before/after cards from immutable v3 history."""
    if type(plan) is not McpTransactionPlanV3 or len(plan.mutations) != 1:
        raise ValueError("lifecycle history must contain exactly one mutation")
    mutation = plan.mutations[0]
    if (
        mutation.before_bytes_b64 is None
        or mutation.before_blob_hash is None
        or mutation.after_bytes_b64 is None
        or mutation.after_blob_hash is None
    ):
        raise ValueError("lifecycle history must contain one update mutation")
    try:
        before_bytes = base64.b64decode(mutation.before_bytes_b64.encode("ascii"), validate=True)
        after_bytes = base64.b64decode(mutation.after_bytes_b64.encode("ascii"), validate=True)
    except (UnicodeError, binascii.Error, ValueError) as error:
        raise ValueError("lifecycle history contains invalid record bytes") from error
    return (
        decode_historical_record(before_bytes, mutation.repo_path),
        decode_historical_record(after_bytes, mutation.repo_path),
    )


def _changed_lifecycle_fields(
    before: Mapping[str, object], after: Mapping[str, object]
) -> frozenset[str]:
    """Return business-field changes, preserving strict JSON type distinctions."""
    changed: set[str] = set()
    for field in set(before) | set(after):
        if field in _IDENTITY_FIELDS:
            continue
        if field not in before or field not in after:
            changed.add(field)
        elif not strict_json_equal(before[field], after[field]):
            changed.add(field)
    return frozenset(changed)


def _reconstruct_lifecycle_historical_bundle(
    plan: McpTransactionPlanV3,
    *,
    workspace_id: UUID,
    request_id: str,
    action: DefinitionLifecycleAction,
    record_id: str,
    expected_revision: int,
) -> RecordBundleCommand:
    """Reconstruct only the named lifecycle update proven by durable history.

    This matcher never reads live records or a Registry.  It rejects any
    effect that could not have been issued by the one typed action, then hands
    the reconstructed raw command back to the standard evidence validator for
    exact paths, hashes, metadata, and before/after operation validation.
    """
    before, after = _decode_lifecycle_historical_update(plan)
    allowed_types, state_field, source_states, target_state = _LIFECYCLE_TARGETS[action]
    if (
        before.record_id != record_id
        or after.record_id != record_id
        or before.record_type != after.record_type
        or before.record_type not in allowed_types
        or before.revision != expected_revision
        or after.revision != expected_revision + 1
    ):
        raise ValueError("lifecycle history does not match the typed target")
    before_data = before.data
    after_data = after.data
    if (
        before_data.get(state_field) not in source_states
        or after_data.get(state_field) != target_state
    ):
        raise ValueError("lifecycle history does not match the required state transition")

    changed_fields = _changed_lifecycle_fields(before_data, after_data)
    allowed_changed_fields = {state_field}
    operations: list[SetOperation] = [SetOperation(field=state_field, value=target_state)]
    if before.record_type in CONTRACT_RECORD_TYPES:
        before_present = tuple(field in before_data for field in _MOCK_FIELDS)
        after_present = tuple(field in after_data for field in _MOCK_FIELDS)
        if any(before_present) != any(after_present) or (
            any(before_present) and (not all(before_present) or not all(after_present))
        ):
            raise ValueError("lifecycle contract history has an invalid mock binding")
        if all(before_present):
            if "mock_contract_digest" not in changed_fields:
                raise ValueError("lifecycle contract history must rebind its mock digest")
            digest = after_data.get("mock_contract_digest")
            if type(digest) is not str:
                raise ValueError("lifecycle contract history mock digest must be a string")
            allowed_changed_fields.add("mock_contract_digest")
            operations.append(SetOperation(field="mock_contract_digest", value=digest))
    if changed_fields != frozenset(allowed_changed_fields):
        raise ValueError("lifecycle history contains an unexpected record mutation")
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=action,
        commands=(
            UpdateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type=before.record_type,
                record_id=record_id,
                expected_revision=expected_revision,
                operations=tuple(operations),
            ),
        ),
    )


def _definition_lifecycle(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    action: DefinitionLifecycleAction,
    record_id: str,
    expected_revision: int,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Issue one typed lifecycle action through durable-first replay coordination."""
    request_fingerprint = _definition_lifecycle_fingerprint(
        workspace_id=workspace_id,
        request_id=request_id,
        action=action,
        record_id=record_id,
        expected_revision=expected_revision,
    )
    semantic_action = SemanticBundleAction(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=action,
        request_fingerprint=request_fingerprint,
        resolve_bundle=lambda opened: _resolved_lifecycle_bundle(
            opened,
            workspace_id=workspace_id,
            request_id=request_id,
            action=action,
            record_id=record_id,
            expected_revision=expected_revision,
        ),
        historical_matcher=lambda plan: _reconstruct_lifecycle_historical_bundle(
            plan,
            workspace_id=workspace_id,
            request_id=request_id,
            action=action,
            record_id=record_id,
            expected_revision=expected_revision,
        ),
    )
    return commit_mcp_semantic_bundle_action(
        context,
        catalog,
        semantic_action,
        lock_timeout=lock_timeout,
    )


def retire_requirement(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    requirement_id: str,
    expected_revision: int,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    return _definition_lifecycle(
        context,
        catalog,
        workspace_id,
        request_id=request_id,
        action="retire_requirement",
        record_id=requirement_id,
        expected_revision=expected_revision,
        lock_timeout=lock_timeout,
    )


def retire_agent_profile(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    profile_id: str,
    expected_revision: int,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    return _definition_lifecycle(
        context,
        catalog,
        workspace_id,
        request_id=request_id,
        action="retire_agent_profile",
        record_id=profile_id,
        expected_revision=expected_revision,
        lock_timeout=lock_timeout,
    )


def retire_test_case(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    test_case_id: str,
    expected_revision: int,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    return _definition_lifecycle(
        context,
        catalog,
        workspace_id,
        request_id=request_id,
        action="retire_test_case",
        record_id=test_case_id,
        expected_revision=expected_revision,
        lock_timeout=lock_timeout,
    )


def activate_contract(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    contract_id: str,
    expected_revision: int,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    return _definition_lifecycle(
        context,
        catalog,
        workspace_id,
        request_id=request_id,
        action="activate_contract",
        record_id=contract_id,
        expected_revision=expected_revision,
        lock_timeout=lock_timeout,
    )


def retire_contract(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    contract_id: str,
    expected_revision: int,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    return _definition_lifecycle(
        context,
        catalog,
        workspace_id,
        request_id=request_id,
        action="retire_contract",
        record_id=contract_id,
        expected_revision=expected_revision,
        lock_timeout=lock_timeout,
    )


__all__ = [
    "DefinitionLifecycleAction",
    "activate_contract",
    "retire_agent_profile",
    "retire_contract",
    "retire_requirement",
    "retire_test_case",
]
