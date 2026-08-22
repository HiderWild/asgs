"""Collect record, reference, and attestation adoption results."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import PurePosixPath

import yaml  # type: ignore[import-untyped]

from asgs.audit.inventory import InventorySnapshot
from asgs.audit.models import AdoptionIssue, AdoptionItem
from asgs.errors import AsgsError
from asgs.records import LoadedRecord, load_record_bytes, parse_record_metadata
from asgs.records.validation import iter_reference_occurrences
from asgs.schema.models import Registry
from asgs.schema.registry import _DuplicateKeySafeLoader


@dataclass
class _ItemState:
    path: str
    record_id: str | None
    record_type: str | None
    loaded: LoadedRecord | None
    issues: list[AdoptionIssue] = field(default_factory=list)
    attestation_paths: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class RecordAudit:
    items: tuple[AdoptionItem, ...]
    issues: tuple[AdoptionIssue, ...]
    references: tuple[dict[str, str], ...]
    record_counts: dict[str, int]
    trust_counts: dict[str, int]


def _issue(
    code: str,
    message: str,
    path: str,
    record_id: str | None = None,
    reference: str | None = None,
) -> AdoptionIssue:
    return AdoptionIssue(
        code=code,
        message=message,
        path=path,
        record_id=record_id,
        reference=reference,
    )


def _probe_identity(raw: bytes) -> tuple[str | None, str | None]:
    try:
        document = yaml.load(raw.decode("utf-8", errors="strict"), Loader=_DuplicateKeySafeLoader)
    except (UnicodeError, ValueError, yaml.YAMLError):
        return None, None
    if not isinstance(document, dict):
        return None, None
    record_id = document.get("id")
    record_type = document.get("type")
    return (
        record_id if type(record_id) is str and record_id else None,
        record_type if type(record_type) is str and record_type else None,
    )


def _record_paths(snapshot: InventorySnapshot, state_root: str) -> tuple[str, ...]:
    prefix = f"{state_root}/records/"
    return tuple(
        file.path
        for file in snapshot.files
        if file.path.startswith(prefix)
        and file.path.endswith(".yaml")
        and "archive" not in PurePosixPath(file.path[len(prefix) :]).parts
    )


def _attestation_paths(snapshot: InventorySnapshot, state_root: str) -> tuple[str, ...]:
    prefix = f"{state_root}/transactions/attestations/"
    return tuple(file.path for file in snapshot.files if file.path.startswith(prefix))


def _collect_items(
    snapshot: InventorySnapshot, state_root: str, registry: Registry
) -> list[_ItemState]:
    states: list[_ItemState] = []
    for path in _record_paths(snapshot, state_root):
        raw = snapshot.contents[path]
        try:
            record = load_record_bytes(raw, path, registry, enforce_disk_path=True)
        except AsgsError:
            record_id, record_type = _probe_identity(raw)
            issue = _issue("INVALID_RECORD", "Record validation failed.", path, record_id)
            states.append(_ItemState(path, record_id, record_type, None, [issue]))
        else:
            states.append(_ItemState(path, record.record_id, record.type, record))
    return states


def _mark_duplicates(states: list[_ItemState]) -> None:
    by_id: dict[str, list[_ItemState]] = defaultdict(list)
    for state in states:
        if state.record_id is not None:
            by_id[state.record_id].append(state)
    for record_id, duplicates in by_id.items():
        if len(duplicates) < 2:
            continue
        for state in duplicates:
            state.issues.append(
                _issue(
                    "DUPLICATE_RECORD_ID",
                    "Record ID appears in more than one active file.",
                    state.path,
                    record_id,
                )
            )
            state.loaded = None


def _collect_references(states: list[_ItemState], registry: Registry) -> list[dict[str, str]]:
    valid_ids = {
        state.record_id
        for state in states
        if state.loaded is not None and state.record_id is not None
    }
    references: list[dict[str, str]] = []
    for state in states:
        if state.loaded is None:
            continue
        declaration = registry.record_types.get(state.loaded.type)
        if declaration is None:
            continue
        metadata = parse_record_metadata(state.loaded.data)
        for occurrence in iter_reference_occurrences(
            state.loaded.data,
            declaration,
            registry,
            metadata=metadata,
        ):
            reference = {
                "source_id": state.loaded.record_id,
                "target_id": occurrence.target_id,
                "field_path": occurrence.field_path,
                "raw_reference": occurrence.raw_reference,
            }
            if occurrence.anchor:
                reference["anchor"] = occurrence.anchor
            references.append(reference)
            if occurrence.target_id not in valid_ids:
                state.issues.append(
                    _issue(
                        "DANGLING_REFERENCE",
                        "Declared reference target is not a valid active record.",
                        state.path,
                        state.record_id,
                        occurrence.raw_reference,
                    )
                )
    references.sort(
        key=lambda reference: (
            reference["source_id"],
            reference["field_path"],
            reference["target_id"],
            reference["raw_reference"],
        )
    )
    return references


def _mark_attestations(
    states: list[_ItemState], snapshot: InventorySnapshot, state_root: str
) -> list[AdoptionIssue]:
    unmatched: list[AdoptionIssue] = []
    identified = [state for state in states if state.record_id is not None]
    for path in _attestation_paths(snapshot, state_root):
        name = PurePosixPath(path).name
        matches = [
            state
            for state in identified
            if name == state.record_id or name.startswith(f"{state.record_id}.")
        ]
        if matches:
            state = max(matches, key=lambda candidate: len(candidate.record_id or ""))
            state.attestation_paths.append(path)
            state.issues.append(
                _issue(
                    "UNVERIFIED_ATTESTATION",
                    "Attestation presence is not verified in Plan1.",
                    path,
                    state.record_id,
                )
            )
        else:
            unmatched.append(
                _issue(
                    "UNVERIFIED_ATTESTATION",
                    "Unassociated attestation presence is not verified in Plan1.",
                    path,
                )
            )
    return unmatched


def collect_record_audit(
    snapshot: InventorySnapshot, state_root: str, registry: Registry
) -> RecordAudit:
    """Collect every record error without allowing one file to abort the audit."""
    states = _collect_items(snapshot, state_root, registry)
    _mark_duplicates(states)
    references = _collect_references(states, registry)
    unmatched = _mark_attestations(states, snapshot, state_root)
    items: list[AdoptionItem] = []
    for state in states:
        item_issues = tuple(sorted(state.issues, key=_issue_key))
        untrusted = state.loaded is None or any(
            issue.code in {"DANGLING_REFERENCE", "DUPLICATE_RECORD_ID", "INVALID_RECORD"}
            for issue in item_issues
        )
        items.append(
            AdoptionItem(
                path=state.path,
                record_id=state.record_id,
                record_type=state.record_type,
                trust="untrusted" if untrusted else "legacy_adoptable",
                attestation_paths=tuple(sorted(state.attestation_paths)),
                issues=item_issues,
            )
        )
    items.sort(key=lambda item: item.path)
    report_issues = sorted(
        [issue for item in items for issue in item.issues] + unmatched,
        key=_issue_key,
    )
    record_counts = Counter(state.loaded.type for state in states if state.loaded is not None)
    trust_counts = Counter(item.trust for item in items)
    return RecordAudit(
        items=tuple(items),
        issues=tuple(report_issues),
        references=tuple(references),
        record_counts=dict(sorted(record_counts.items())),
        trust_counts=dict(sorted(trust_counts.items())),
    )


def collect_invalid_registry_audit(snapshot: InventorySnapshot, state_root: str) -> RecordAudit:
    """Represent every record as untrusted when its governing registry is invalid."""
    states: list[_ItemState] = []
    for path in _record_paths(snapshot, state_root):
        record_id, record_type = _probe_identity(snapshot.contents[path])
        issue = _issue(
            "INVALID_REGISTRY",
            "Record cannot be validated because the field registry is invalid.",
            path,
            record_id,
        )
        states.append(_ItemState(path, record_id, record_type, None, [issue]))
    unmatched = _mark_attestations(states, snapshot, state_root)
    items = tuple(
        AdoptionItem(
            path=state.path,
            record_id=state.record_id,
            record_type=state.record_type,
            trust="untrusted",
            attestation_paths=tuple(sorted(state.attestation_paths)),
            issues=tuple(sorted(state.issues, key=_issue_key)),
        )
        for state in sorted(states, key=lambda state: state.path)
    )
    registry_issue = _issue(
        "INVALID_REGISTRY",
        "The field registry cannot validate adoption records.",
        f"{state_root}/registry",
    )
    issues = tuple(
        sorted(
            [registry_issue, *[issue for item in items for issue in item.issues], *unmatched],
            key=_issue_key,
        )
    )
    return RecordAudit(
        items=items,
        issues=issues,
        references=(),
        record_counts={},
        trust_counts={"untrusted": len(items)} if items else {},
    )


def _issue_key(issue: AdoptionIssue) -> tuple[str, str, str, str, str]:
    return (
        issue.code,
        issue.path or "",
        issue.record_id or "",
        issue.reference or "",
        issue.message,
    )
