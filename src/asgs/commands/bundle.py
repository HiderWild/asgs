"""Atomic record-bundle planning against one explicit final in-memory state."""

from __future__ import annotations

from dataclasses import dataclass
import re

from asgs.application import AsgsApplication
from asgs.commands.models import (
    CreateRecordCommand,
    RecordBundleCommand,
    RecordCommandValue,
)
from asgs.commands.operations import invalid_record, tag_record_command
from asgs.commands.service import (
    RecordMutationIntent,
    _RecordMutationCandidate,
    _RecordMutationTarget,
    _plan_record_candidate,
    _preflight_record_mutation,
    core_mutation_context,
    create_repo_path,
)
from asgs.core_records.validation import (
    validate_core_final_record_set,
    validate_core_generic_mutation_contexts,
)
from asgs.records import RecordSet, validate_final_record_set
from asgs.transactions.hashing import semantic_hash
from asgs.transactions.mcp_models import derive_mcp_transaction_id


_MCP_TRANSACTION_ID = re.compile(r"^mcp-[0-9a-f]{64}$")
_REQUEST_FINGERPRINT = re.compile(r"^sha256:[0-9a-f]{64}$")


@dataclass(frozen=True)
class RecordBundleIntent:
    """One immutable atomic bundle planned entirely against its final RecordSet."""

    transaction_id: str
    command_name: str
    request_fingerprint: str
    intents: tuple[RecordMutationIntent, ...]
    final_records: RecordSet

    def __post_init__(self) -> None:
        if (
            type(self.transaction_id) is not str
            or _MCP_TRANSACTION_ID.fullmatch(self.transaction_id) is None
        ):
            raise ValueError("transaction_id must be an MCP transaction ID")
        if type(self.command_name) is not str or not self.command_name:
            raise TypeError("command_name must be a non-empty string")
        if (
            type(self.request_fingerprint) is not str
            or _REQUEST_FINGERPRINT.fullmatch(self.request_fingerprint) is None
        ):
            raise ValueError("request_fingerprint must be a semantic SHA-256 hash")
        if type(self.intents) is not tuple or not 1 <= len(self.intents) <= 64:
            raise TypeError("intents must be a tuple containing one to sixty-four mutations")
        if any(type(intent) is not RecordMutationIntent for intent in self.intents):
            raise TypeError("intents must contain exact RecordMutationIntent values")
        if type(self.final_records) is not RecordSet:
            raise TypeError("final_records must be an exact RecordSet")


def _require_bundle_identity(command: RecordBundleCommand) -> None:
    if type(command) is not RecordBundleCommand:
        raise TypeError("command must be an exact RecordBundleCommand")
    if any(
        inner.workspace_id != command.workspace_id or inner.request_id != command.request_id
        for inner in command.commands
    ):
        raise ValueError("bundle command identities must exactly match")


def fingerprint_record_bundle(command: RecordBundleCommand) -> str:
    """Hash only the bundle name and its ordered semantic command content."""
    return semantic_hash(
        {
            "schema": "asgs-mcp-record-bundle-command/v1",
            "command_name": command.command_name,
            "commands": [tag_record_command(inner) for inner in command.commands],
        }
    )


def _records_root(opened: AsgsApplication) -> str:
    return (opened.context.state_root / "records").relative_to(opened.context.root).as_posix()


def _record_path_hint(opened: AsgsApplication, command: RecordCommandValue) -> str:
    existing = opened.records.by_id.get(command.record_id)
    if existing is not None:
        return existing.repo_path
    if type(command) is CreateRecordCommand:
        return create_repo_path(opened, command)
    return _records_root(opened)


def _require_unique_record_ids(opened: AsgsApplication, command: RecordBundleCommand) -> None:
    seen: dict[str, RecordCommandValue] = {}
    for inner in command.commands:
        previous = seen.get(inner.record_id)
        if previous is not None:
            raise invalid_record(_record_path_hint(opened, previous))
        seen[inner.record_id] = inner


def _require_unique_repo_paths(targets: tuple[_RecordMutationTarget, ...]) -> None:
    seen: set[str] = set()
    for target in targets:
        if target.repo_path in seen:
            raise invalid_record(target.repo_path)
        seen.add(target.repo_path)


def _project_final_records(
    opened: AsgsApplication,
    candidates: tuple[_RecordMutationCandidate, ...],
) -> RecordSet:
    projected = dict(opened.records.by_id)
    for candidate in candidates:
        after_record = candidate.after_record
        if after_record is None:
            projected.pop(candidate.record_id)
        else:
            projected[candidate.record_id] = after_record
    return RecordSet(projected)


def plan_record_bundle(
    opened: AsgsApplication,
    command: RecordBundleCommand,
) -> RecordBundleIntent:
    """Plan a bounded command bundle once against its unique final RecordSet."""
    _require_bundle_identity(command)
    _require_unique_record_ids(opened, command)
    targets = tuple(_preflight_record_mutation(opened, inner) for inner in command.commands)
    _require_unique_repo_paths(targets)

    transaction_id = derive_mcp_transaction_id(command.workspace_id, command.request_id)
    request_fingerprint = fingerprint_record_bundle(command)
    candidates = tuple(
        _plan_record_candidate(opened, inner, transaction_id, target)
        for inner, target in zip(command.commands, targets, strict=True)
    )
    final_records = _project_final_records(opened, candidates)
    contexts = tuple(
        core_mutation_context(candidate, inner, command_name=command.command_name)
        for candidate, inner in zip(candidates, command.commands, strict=True)
    )
    validate_core_generic_mutation_contexts(contexts, opened.registry)
    validate_final_record_set(final_records, opened.registry)
    validate_core_final_record_set(
        final_records,
        opened.registry,
        contexts=contexts,
    )
    intents = tuple(candidate.to_intent() for candidate in candidates)
    return RecordBundleIntent(
        transaction_id=transaction_id,
        command_name=command.command_name,
        request_fingerprint=request_fingerprint,
        intents=intents,
        final_records=final_records,
    )


__all__ = [
    "RecordBundleIntent",
    "fingerprint_record_bundle",
    "plan_record_bundle",
]
