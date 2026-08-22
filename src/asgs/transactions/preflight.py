"""Read-only validation of durable transaction artifact topology."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
from types import MappingProxyType

import yaml  # type: ignore[import-untyped]

from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext
from asgs.transactions.hashing import blob_hash
from asgs.transactions.journal import (
    JournalEntry,
    JournalState,
    TransactionJournal,
    _read_journal_payload,
    _validated_transaction_id,
    _verify_attestation_against_recovery,
)
from asgs.transactions.models import FileMutation


_OWNED_TEMP = re.compile(r"^\.(?P<transaction_id>.+)\.yaml\.(?P<token>[a-z0-9_]{8})\.tmp$")
_PERMITTED_PRESENCE = frozenset(
    {
        (False, True, True, True),
        (True, False, False, False),
        (True, True, False, False),
        (True, True, True, False),
        (True, True, True, True),
    }
)
_CATEGORIES = (
    ("journal", Path("tmp") / "transactions"),
    ("attestation", Path("transactions") / "attestations"),
    ("recovery", Path("transactions") / "recovery"),
    ("commit", Path("transactions") / "commits"),
)


@dataclass(frozen=True)
class DurableArtifactGroup:
    """The directly discovered durable files for one transaction identity."""

    transaction_id: str
    journal: Path | None
    attestation: Path | None
    recovery: Path | None
    commit: Path | None

    @property
    def presence(self) -> tuple[bool, bool, bool, bool]:
        """Return J/A/R/C presence in durable topology order."""
        return (
            self.journal is not None,
            self.attestation is not None,
            self.recovery is not None,
            self.commit is not None,
        )


@dataclass(frozen=True)
class DurableTopology:
    """An immutable snapshot of every direct durable transaction artifact group."""

    groups: Mapping[str, DurableArtifactGroup]

    def __post_init__(self) -> None:
        object.__setattr__(self, "groups", MappingProxyType(dict(self.groups)))


def _recovery_required(transaction_id: str | None = None) -> AsgsError:
    details = None if transaction_id is None else {"transaction_id": transaction_id}
    return AsgsError(
        ErrorCode.RECOVERY_REQUIRED,
        "Durable transaction topology is invalid.",
        details=details,
    )


def _fsync_exact_parent(parent: Path) -> None:
    """Synchronize one removed temp's parent, where the platform supports it."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        descriptor = os.open(parent, flags)
    except OSError:
        if os.name != "nt":
            raise
        return
    try:
        os.fsync(descriptor)
    except OSError:
        if os.name != "nt":
            raise
    finally:
        os.close(descriptor)


def _classify_category_children(
    directory: Path, category: str, artifacts: dict[str, dict[str, Path]]
) -> None:
    try:
        directory_stat = directory.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(directory_stat.st_mode):
        raise ValueError("durable artifact category is not a directory")

    for path in directory.iterdir():
        child_stat = path.lstat()
        if not stat.S_ISREG(child_stat.st_mode):
            raise ValueError("durable artifact category contains a non-regular child")

        temporary = _OWNED_TEMP.fullmatch(path.name)
        if temporary is not None:
            transaction_id = _validated_transaction_id(temporary.group("transaction_id"))
            expected_name = f".{transaction_id}.yaml.{temporary.group('token')}.tmp"
            if path.name != expected_name:
                raise ValueError("temporary durable artifact name is not exact")
            path.unlink()
            _fsync_exact_parent(directory)
            continue

        if path.suffix != ".yaml":
            raise ValueError("durable artifact category contains an unknown child")
        transaction_id = _validated_transaction_id(path.stem)
        if path.name != f"{transaction_id}.yaml":
            raise ValueError("durable artifact name is not exact")
        group = artifacts.setdefault(transaction_id, {})
        if category in group:
            raise ValueError("duplicate durable artifact category entry")
        group[category] = path


def _validate_mutation_bytes(mutation: FileMutation) -> None:
    for encoded, expected_hash in (
        (mutation.before_bytes_b64, mutation.before_blob_hash),
        (mutation.after_bytes_b64, mutation.after_blob_hash),
    ):
        if encoded is None:
            if expected_hash is not None:
                raise ValueError("mutation byte/hash sides must agree")
            continue
        if expected_hash is None:
            raise ValueError("mutation byte/hash sides must agree")
        payload = base64.b64decode(encoded.encode("ascii"), validate=True)
        if blob_hash(payload) != expected_hash:
            raise ValueError("mutation blob hash does not match encoded bytes")


def _validate_entry_mutations(entry: JournalEntry) -> None:
    for mutation in entry.plan.mutations:
        _validate_mutation_bytes(mutation)


def _load_journal(path: Path, transaction_id: str) -> tuple[JournalEntry, bytes]:
    entry, payload = _read_journal_payload(path, transaction_id)
    _validate_entry_mutations(entry)
    return entry, payload


def _load_recovery(path: Path, transaction_id: str) -> tuple[JournalEntry, bytes]:
    entry, payload = _load_journal(path, transaction_id)
    if entry.state is not JournalState.PREPARED:
        raise ValueError("recovery payload is not an immutable PREPARED journal")
    return entry, payload


def _validate_commit(
    group: DurableArtifactGroup,
    recovery_entry: JournalEntry,
    recovery_payload: bytes,
) -> None:
    if group.attestation is None or group.commit is None:
        raise ValueError("committed durable topology is incomplete")
    attestation = _verify_attestation_against_recovery(
        group.attestation, recovery_payload, group.transaction_id
    )
    marker = TransactionJournal(group.commit.parents[2])._load_marker(group.commit)
    if marker["transaction_hash"] != attestation.transaction_hash:
        raise ValueError("commit marker transaction_hash disagrees with attestation")
    if marker["recovery_payload_hash"] != attestation.recovery_payload_hash:
        raise ValueError("commit marker recovery_payload_hash disagrees with attestation")
    if blob_hash(recovery_payload) != marker["recovery_payload_hash"]:
        raise ValueError("committed recovery payload hash does not match its marker")
    reconstructed = JournalEntry(
        JournalState.COMMITTED,
        recovery_entry.plan,
        attestation.transaction_hash,
    )
    if (
        reconstructed.state is not JournalState.COMMITTED
        or reconstructed.plan != recovery_entry.plan
        or reconstructed.transaction_hash != marker["transaction_hash"]
    ):
        raise ValueError("committed durable topology cannot be reconstructed")


def validate_artifact_group(group: DurableArtifactGroup) -> None:
    """Validate one already-classified J/A/R/C group without mutating targets."""
    if group.presence not in _PERMITTED_PRESENCE:
        raise ValueError("durable transaction artifact presence is not permitted")

    journal_entry: JournalEntry | None = None
    journal_payload: bytes | None = None
    if group.journal is not None:
        journal_entry, journal_payload = _load_journal(group.journal, group.transaction_id)

    recovery_entry: JournalEntry | None = None
    recovery_payload: bytes | None = None
    if group.recovery is not None:
        recovery_entry, recovery_payload = _load_recovery(group.recovery, group.transaction_id)

    presence = group.presence
    if presence == (False, True, True, True):
        assert recovery_entry is not None and recovery_payload is not None
        _validate_commit(group, recovery_entry, recovery_payload)
        return

    if presence == (True, False, False, False):
        assert journal_entry is not None
        if journal_entry.state not in {JournalState.PREPARED, JournalState.QUARANTINED}:
            raise ValueError("journal-only topology requires PREPARED or QUARANTINED")
        return

    if presence == (True, True, False, False):
        assert (
            journal_entry is not None
            and journal_payload is not None
            and group.attestation is not None
        )
        if journal_entry.state is not JournalState.PREPARED:
            raise ValueError("journal and attestation topology requires PREPARED")
        _verify_attestation_against_recovery(
            group.attestation, journal_payload, group.transaction_id
        )
        return

    assert journal_entry is not None
    assert recovery_entry is not None and recovery_payload is not None
    assert group.attestation is not None
    if journal_entry.plan != recovery_entry.plan:
        raise ValueError("journal and recovery plans disagree")
    _verify_attestation_against_recovery(group.attestation, recovery_payload, group.transaction_id)

    if presence == (True, True, True, False):
        if journal_entry.state not in {JournalState.PREPARED, JournalState.QUARANTINED}:
            raise ValueError("journal/recovery topology requires PREPARED or QUARANTINED")
        if journal_entry.state is JournalState.PREPARED and journal_payload != recovery_payload:
            raise ValueError("prepared journal differs from recovery payload")
        return

    if presence == (True, True, True, True):
        if journal_entry.state is not JournalState.PREPARED:
            raise ValueError("complete durable topology requires a PREPARED journal")
        if journal_payload != recovery_payload:
            raise ValueError("prepared journal differs from recovery payload")
        _validate_commit(group, recovery_entry, recovery_payload)
        return

    raise ValueError("durable transaction artifact presence is not permitted")


def preflight_durable_topology(context: ProjectContext) -> DurableTopology:
    """Clean exact abandoned temps and validate all durable transaction evidence."""
    try:
        artifacts: dict[str, dict[str, Path]] = {}
        state_root = Path(context.state_root)
        for category, relative_directory in _CATEGORIES:
            _classify_category_children(state_root / relative_directory, category, artifacts)
        groups = {
            transaction_id: DurableArtifactGroup(
                transaction_id,
                files.get("journal"),
                files.get("attestation"),
                files.get("recovery"),
                files.get("commit"),
            )
            for transaction_id, files in sorted(artifacts.items())
        }
        topology = DurableTopology(groups)
        for group in topology.groups.values():
            try:
                validate_artifact_group(group)
            except AsgsError:
                raise
            except (OSError, RuntimeError, TypeError, UnicodeError, ValueError, yaml.YAMLError):
                raise _recovery_required(group.transaction_id) from None
        return topology
    except AsgsError:
        raise
    except (OSError, RuntimeError, TypeError, UnicodeError, ValueError, yaml.YAMLError):
        raise _recovery_required() from None


__all__ = [
    "DurableArtifactGroup",
    "DurableTopology",
    "preflight_durable_topology",
    "validate_artifact_group",
]
