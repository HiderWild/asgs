"""Durable PREPARED journals and append-only transaction attestations."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path, PurePosixPath
import re
import tempfile
from typing import Any

import yaml  # type: ignore[import-untyped]

from asgs.paths import normalize_repo_path
from asgs.records.canonical import _CanonicalDumper
from asgs.transactions.hashing import blob_hash, semantic_hash
from asgs.transactions.mcp_models import (
    DurablePlan,
    McpTransactionPlanV2,
    McpTransactionPlanV3,
)
from asgs.transactions.models import TransactionPlan


_HASH = re.compile(r"^sha256:[0-9a-f]{64}$")
_MCP_TRANSACTION_ID = re.compile(r"^mcp-[0-9a-f]{64}$")
_IDENTITY_FIELDS = frozenset({"schema", "transaction_id", "state"})
_PREPARED_JOURNAL_FIELDS = _IDENTITY_FIELDS | {"plan"}
_QUARANTINED_JOURNAL_FIELDS = _PREPARED_JOURNAL_FIELDS | {"quarantine_reason"}
_COMMIT_MARKER_FIELDS = _IDENTITY_FIELDS | {"transaction_hash", "recovery_payload_hash"}


class _UniqueKeyLoader(yaml.SafeLoader):  # type: ignore[misc]
    def construct_mapping(self, node: Any, deep: bool = False) -> dict[object, object]:
        self.flatten_mapping(node)
        mapping: dict[object, object] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                duplicate = key in mapping
            except TypeError:
                raise ValueError("durable YAML mapping keys must be hashable") from None
            if duplicate:
                raise ValueError(f"duplicate YAML key: {key!r}")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _load_durable_yaml(text: str) -> object:
    return yaml.load(text, Loader=_UniqueKeyLoader)


class JournalState(str, Enum):
    """Persisted transaction journal states."""

    PREPARED = "PREPARED"
    COMMITTED = "COMMITTED"
    QUARANTINED = "QUARANTINED"


@dataclass(frozen=True)
class JournalEntry:
    """A durable transaction plan and its currently observed state."""

    state: JournalState
    plan: DurablePlan
    transaction_hash: str | None = None
    quarantine_reason: str | None = None


@dataclass(frozen=True)
class TransactionAttestation:
    """Hash-only proof of a transaction plan; record bytes remain in recovery."""

    transaction_id: str
    parent_transactions: tuple[str, ...]
    recovery_payload_hash: str
    transaction_hash: str


def _canonical_yaml_bytes(value: Mapping[str, object]) -> bytes:
    rendered: str = yaml.dump(
        value,
        Dumper=_CanonicalDumper,
        sort_keys=False,
        allow_unicode=True,
    )
    normalized = rendered.replace("\r\n", "\n").replace("\r", "\n")
    return (normalized.rstrip("\n") + "\n").encode("utf-8")


def _fsync_parent(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
        _fsync_parent(path.parent)
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except OSError:
                pass


def _write_once_or_verify(path: Path, payload: bytes) -> None:
    try:
        current = path.read_bytes()
    except FileNotFoundError:
        _atomic_write(path, payload)
        return
    if current != payload:
        raise ValueError(f"durable transaction artifact differs: {path.name}")


def _validated_transaction_id(transaction_id: object, *, require_mcp_id: bool = False) -> str:
    if type(transaction_id) is not str or not transaction_id:
        raise ValueError("transaction_id must be a non-empty portable file identity")
    if transaction_id in {".", ".."} or "/" in transaction_id or "\\" in transaction_id:
        raise ValueError("transaction_id must not contain path separators")
    try:
        candidate = f"transactions/{transaction_id}.yaml"
        if normalize_repo_path(candidate) != candidate:
            raise ValueError
    except (ValueError, RuntimeError):
        raise ValueError("transaction_id must be a portable file identity") from None
    if require_mcp_id and _MCP_TRANSACTION_ID.fullmatch(transaction_id) is None:
        raise ValueError("MCP transaction_id must be mcp- plus 64 lowercase hex digits")
    return transaction_id


def _validated_hash(value: object, field: str) -> str:
    if type(value) is not str or _HASH.fullmatch(value) is None:
        raise ValueError(f"{field} must contain canonical sha256 hashes")
    return value


def durable_plan_from_document(value: object) -> DurablePlan:
    """Decode a durable plan document through its explicit wire schema."""
    if not isinstance(value, Mapping):
        raise ValueError("journal plan must be a mapping")
    schema = value.get("schema")
    document = dict(value)
    if isinstance(document.get("mutations"), list):
        document["mutations"] = tuple(document["mutations"])
    if isinstance(document.get("create_path_policies"), list):
        document["create_path_policies"] = tuple(document["create_path_policies"])
    if schema == "asgs-transaction-plan/v1":
        return TransactionPlan.model_validate(document)
    if schema == "asgs-transaction-plan/v2":
        return McpTransactionPlanV2.model_validate(document)
    if schema == "asgs-transaction-plan/v3":
        return McpTransactionPlanV3.model_validate(document)
    raise ValueError("unsupported durable transaction plan schema")


def durable_plan_document(plan: DurablePlan) -> dict[str, object]:
    """Return the exact JSON-compatible durable document for any supported plan version."""
    return plan.model_dump(mode="json", by_alias=True)


def _plan_from_wire(value: object) -> DurablePlan:
    return durable_plan_from_document(value)


def _journal_bytes(entry: JournalEntry) -> bytes:
    if entry.state is JournalState.COMMITTED:
        raise ValueError("COMMITTED journal requires a durable marker")
    if entry.transaction_hash is not None:
        raise ValueError("durable journal must not contain transaction_hash")
    if entry.state is JournalState.PREPARED and entry.quarantine_reason is not None:
        raise ValueError("PREPARED journal must not contain quarantine_reason")
    if entry.state is JournalState.QUARANTINED and not entry.quarantine_reason:
        raise ValueError("QUARANTINED journal requires a non-empty quarantine_reason")
    payload: dict[str, object] = {
        "schema": "asgs-transaction-journal/v1",
        "transaction_id": entry.plan.transaction_id,
        "state": entry.state.value,
        "plan": durable_plan_document(entry.plan),
    }
    if entry.quarantine_reason is not None:
        payload["quarantine_reason"] = entry.quarantine_reason
    return _canonical_yaml_bytes(payload)


def _entry_from_bytes(payload: bytes) -> JournalEntry:
    loaded = _load_durable_yaml(payload.decode("utf-8"))
    if not isinstance(loaded, dict) or loaded.get("schema") != "asgs-transaction-journal/v1":
        raise ValueError("invalid transaction journal")
    try:
        state = JournalState(loaded.get("state"))
    except (TypeError, ValueError):
        raise ValueError("invalid transaction journal state") from None
    if state is JournalState.COMMITTED:
        raise ValueError("COMMITTED journal requires a durable marker")
    expected_fields = (
        _PREPARED_JOURNAL_FIELDS if state is JournalState.PREPARED else _QUARANTINED_JOURNAL_FIELDS
    )
    if set(loaded) != expected_fields:
        raise ValueError(f"{state.value} journal fields do not match the durable schema")
    quarantine_reason: str | None = None
    if state is JournalState.QUARANTINED:
        raw_reason = loaded.get("quarantine_reason")
        if type(raw_reason) is not str or not raw_reason:
            raise ValueError("QUARANTINED journal requires a non-empty quarantine_reason")
        quarantine_reason = raw_reason
    plan = _plan_from_wire(loaded.get("plan"))
    if loaded.get("transaction_id") != plan.transaction_id:
        raise ValueError("journal transaction_id does not match its plan")
    return JournalEntry(state, plan, None, quarantine_reason)


def _semantic_hash_for_bytes(repo_path: str, encoded: str | None) -> str | None:
    if encoded is None:
        return None
    raw = base64.b64decode(encoded.encode("ascii"), validate=True)
    text = raw.decode("utf-8")
    if PurePosixPath(repo_path).suffix.casefold() in {".yaml", ".yml"}:
        return semantic_hash(yaml.safe_load(text))
    normalized_text = text.replace("\r\n", "\n").replace("\r", "\n")
    return semantic_hash(normalized_text)


def _read_journal_payload(path: Path, expected_transaction_id: str) -> tuple[JournalEntry, bytes]:
    payload = path.read_bytes()
    entry = _entry_from_bytes(payload)
    if path.name != f"{expected_transaction_id}.yaml":
        raise ValueError("journal transaction_id does not match its path")
    if entry.plan.transaction_id != expected_transaction_id:
        raise ValueError("journal transaction_id does not match its path")
    return entry, payload


def _path_exists(path: Path) -> bool:
    try:
        with os.scandir(path.parent):
            path.stat()
    except FileNotFoundError:
        return False
    return True


def _build_expected_attestation(
    recovery_payload: bytes,
    expected_transaction_id: str,
    parent_transactions: tuple[str, ...],
) -> tuple[TransactionAttestation, dict[str, object], bytes]:
    entry = _entry_from_bytes(recovery_payload)
    if entry.state is not JournalState.PREPARED:
        raise ValueError("attestation recovery payload must be a PREPARED journal")
    if entry.plan.transaction_id != expected_transaction_id:
        raise ValueError("journal transaction_id does not match its path")

    parents = tuple(
        _validated_hash(parent, "parent_transactions") for parent in parent_transactions
    )
    if len(set(parents)) != len(parents):
        raise ValueError("parent_transactions must not contain duplicates")

    operations: list[dict[str, object]] = []
    for mutation in sorted(entry.plan.mutations, key=lambda item: item.repo_path):
        operations.append(
            {
                "repo_path": mutation.repo_path,
                "before_blob_hash": mutation.before_blob_hash,
                "before_semantic_hash": _semantic_hash_for_bytes(
                    mutation.repo_path, mutation.before_bytes_b64
                ),
                "after_blob_hash": mutation.after_blob_hash,
                "after_semantic_hash": _semantic_hash_for_bytes(
                    mutation.repo_path, mutation.after_bytes_b64
                ),
            }
        )

    recovery_payload_hash = blob_hash(recovery_payload)
    body: dict[str, object] = {
        "schema": "asgs-transaction-attestation/v1",
        "transaction_id": expected_transaction_id,
        "parent_transactions": list(parents),
        "context": entry.plan.context.model_dump(mode="json"),
        "operations": operations,
        "recovery_payload_hash": recovery_payload_hash,
    }
    transaction_hash = semantic_hash(body)
    document = {**body, "transaction_hash": transaction_hash}
    return (
        TransactionAttestation(
            transaction_id=expected_transaction_id,
            parent_transactions=parents,
            recovery_payload_hash=recovery_payload_hash,
            transaction_hash=transaction_hash,
        ),
        document,
        _canonical_yaml_bytes(document),
    )


def _read_attestation_document(
    path: Path, expected_transaction_id: str
) -> tuple[dict[str, object], tuple[str, ...]]:
    loaded = _load_durable_yaml(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("invalid transaction attestation")
    stored_hash = _validated_hash(loaded.get("transaction_hash"), "transaction_hash")
    body = {key: value for key, value in loaded.items() if key != "transaction_hash"}
    if semantic_hash(body) != stored_hash:
        raise ValueError("transaction_hash does not match durable attestation")
    if loaded.get("schema") != "asgs-transaction-attestation/v1":
        raise ValueError("invalid transaction attestation schema")
    transaction_id = _validated_transaction_id(loaded.get("transaction_id"))
    if transaction_id != expected_transaction_id or path.name != f"{transaction_id}.yaml":
        raise ValueError("attestation transaction_id does not match its path")
    raw_parents = loaded.get("parent_transactions")
    if not isinstance(raw_parents, list):
        raise ValueError("parent_transactions must be a list")
    parents = tuple(_validated_hash(parent, "parent_transactions") for parent in raw_parents)
    if len(set(parents)) != len(parents):
        raise ValueError("parent_transactions must not contain duplicates")
    return loaded, parents


def _verify_attestation_against_recovery(
    path: Path, recovery_payload: bytes, expected_transaction_id: str
) -> TransactionAttestation:
    persisted, parents = _read_attestation_document(path, expected_transaction_id)
    expected, expected_document, _ = _build_expected_attestation(
        recovery_payload,
        expected_transaction_id,
        parents,
    )
    if persisted != expected_document:
        raise ValueError("attestation does not match recovery plan")
    return expected


class TransactionJournal:
    """Persist transaction intent, proof, recovery payload, and commit identity."""

    def __init__(self, state_root: Path) -> None:
        self.state_root = Path(state_root)

    def _path(self, category: str, transaction_id: str) -> Path:
        safe_id = _validated_transaction_id(transaction_id)
        if category == "journals":
            return self.state_root / "tmp" / "transactions" / f"{safe_id}.yaml"
        return self.state_root / "transactions" / category / f"{safe_id}.yaml"

    def pending_transaction_ids(self) -> tuple[str, ...]:
        """Discover valid transient journal identities without reading their payloads."""
        journals_path = self.state_root / "tmp" / "transactions"
        try:
            paths = tuple(journals_path.iterdir())
        except FileNotFoundError:
            return ()
        pending: list[str] = []
        for path in paths:
            if path.suffix != ".yaml" or not path.is_file():
                continue
            try:
                pending.append(_validated_transaction_id(path.stem))
            except ValueError:
                continue
        return tuple(sorted(pending))

    def try_load(self, transaction_id: str) -> JournalEntry | None:
        """Load durable transaction evidence when either journal form is present."""
        safe_id = _validated_transaction_id(transaction_id)
        if not _path_exists(self._path("journals", safe_id)) and not _path_exists(
            self._path("commits", safe_id)
        ):
            return None
        return self.load(safe_id)

    def prepare(self, plan: DurablePlan) -> JournalEntry:
        """Durably record an immutable full plan before any target replacement."""
        validated_plan = durable_plan_from_document(durable_plan_document(plan))
        transaction_id = _validated_transaction_id(
            validated_plan.transaction_id,
            require_mcp_id=isinstance(validated_plan, (McpTransactionPlanV2, McpTransactionPlanV3)),
        )
        paths = [mutation.repo_path for mutation in validated_plan.mutations]
        if len(set(paths)) != len(paths):
            raise ValueError("transaction plan contains duplicate mutation repo_path values")
        if any(
            self._path(category, transaction_id).exists()
            for category in ("journals", "attestations", "recovery", "commits")
        ):
            raise ValueError(f"transaction_id already exists: {transaction_id}")
        entry = JournalEntry(JournalState.PREPARED, validated_plan)
        _atomic_write(self._path("journals", transaction_id), _journal_bytes(entry))
        return entry

    def load(self, transaction_id: str) -> JournalEntry:
        """Load a prepared/quarantined journal or reconstruct committed state."""
        safe_id = _validated_transaction_id(transaction_id)
        marker_path = self._path("commits", safe_id)
        if marker_path.exists():
            marker = self._load_marker(marker_path)
            prepared, recovery = _read_journal_payload(self._path("recovery", safe_id), safe_id)
            if prepared.state is not JournalState.PREPARED:
                raise ValueError("recovery payload is not an immutable PREPARED journal")
            attestation = _verify_attestation_against_recovery(
                self._path("attestations", safe_id),
                recovery,
                safe_id,
            )
            if marker["transaction_hash"] != attestation.transaction_hash:
                raise ValueError("commit marker transaction_hash disagrees with attestation")
            if marker["recovery_payload_hash"] != attestation.recovery_payload_hash:
                raise ValueError("commit marker recovery_payload_hash disagrees with attestation")
            if blob_hash(recovery) != marker["recovery_payload_hash"]:
                raise ValueError("committed recovery payload hash does not match its marker")
            return JournalEntry(
                JournalState.COMMITTED,
                prepared.plan,
                marker["transaction_hash"],
            )
        entry, _ = _read_journal_payload(self._path("journals", safe_id), safe_id)
        return entry

    def attest(
        self, transaction_id: str, *, parent_transactions: tuple[str, ...] = ()
    ) -> TransactionAttestation:
        """Persist the canonical hash-only proof while PREPARED stays discoverable."""
        safe_id = _validated_transaction_id(transaction_id)
        if type(parent_transactions) is not tuple:
            raise TypeError("parent_transactions must be a tuple")
        journal_path = self._path("journals", safe_id)
        entry, recovery_payload = _read_journal_payload(journal_path, safe_id)
        if entry.state is not JournalState.PREPARED:
            raise ValueError("attestation requires a PREPARED journal")
        attestation, _, attestation_bytes = _build_expected_attestation(
            recovery_payload,
            safe_id,
            parent_transactions,
        )
        _write_once_or_verify(
            self._path("attestations", safe_id),
            attestation_bytes,
        )
        return attestation

    def mark_committed(self, transaction_id: str, transaction_hash: str) -> JournalEntry:
        """Persist recovery and marker while retaining transient cleanup evidence."""
        safe_id = _validated_transaction_id(transaction_id)
        expected_hash = _validated_hash(transaction_hash, "transaction_hash")
        marker_path = self._path("commits", safe_id)
        if marker_path.exists():
            committed = self.load(safe_id)
            if committed.transaction_hash != expected_hash:
                raise ValueError("transaction_hash does not match committed marker")
            return committed

        journal_path = self._path("journals", safe_id)
        entry, recovery_payload = _read_journal_payload(journal_path, safe_id)
        if entry.state is not JournalState.PREPARED:
            raise ValueError("only a PREPARED journal can become COMMITTED")

        attestation = _verify_attestation_against_recovery(
            self._path("attestations", safe_id),
            recovery_payload,
            safe_id,
        )
        if attestation.transaction_hash != expected_hash:
            raise ValueError("transaction_hash does not match durable attestation")
        if attestation.recovery_payload_hash != blob_hash(recovery_payload):
            raise ValueError("recovery_payload_hash does not match PREPARED journal")

        _write_once_or_verify(self._path("recovery", safe_id), recovery_payload)
        marker = {
            "schema": "asgs-transaction-commit/v1",
            "transaction_id": safe_id,
            "state": JournalState.COMMITTED.value,
            "transaction_hash": expected_hash,
            "recovery_payload_hash": attestation.recovery_payload_hash,
        }
        _atomic_write(marker_path, _canonical_yaml_bytes(marker))
        return JournalEntry(JournalState.COMMITTED, entry.plan, expected_hash)

    def cleanup_committed(self, transaction_id: str) -> None:
        """Best-effort remove only the transient journal of verified committed evidence."""
        safe_id = _validated_transaction_id(transaction_id)
        entry = self.load(safe_id)
        if entry.state is not JournalState.COMMITTED:
            raise ValueError("cleanup requires a COMMITTED journal")
        try:
            self._path("journals", safe_id).unlink()
        except OSError:
            pass

    def mark_quarantined(self, transaction_id: str, reason: str) -> JournalEntry:
        """Terminally quarantine a PREPARED transaction without touching targets."""
        safe_id = _validated_transaction_id(transaction_id)
        if type(reason) is not str or not reason:
            raise ValueError("quarantine reason must be a non-empty string")
        journal_path = self._path("journals", safe_id)
        current, recovery_payload = _read_journal_payload(journal_path, safe_id)
        if current.state is not JournalState.PREPARED:
            raise ValueError("only a PREPARED journal can become QUARANTINED")
        attestation_path = self._path("attestations", safe_id)
        if attestation_path.exists():
            _verify_attestation_against_recovery(
                attestation_path,
                recovery_payload,
                safe_id,
            )
            _write_once_or_verify(self._path("recovery", safe_id), recovery_payload)
        quarantined = JournalEntry(JournalState.QUARANTINED, current.plan, None, reason)
        _atomic_write(journal_path, _journal_bytes(quarantined))
        return quarantined

    def _load_marker(self, path: Path) -> dict[str, str]:
        loaded = _load_durable_yaml(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("invalid transaction commit marker")
        if set(loaded) != _COMMIT_MARKER_FIELDS:
            raise ValueError("commit marker fields do not match the durable schema")
        if loaded.get("schema") != "asgs-transaction-commit/v1":
            raise ValueError("invalid transaction commit marker schema")
        if loaded.get("state") != JournalState.COMMITTED.value:
            raise ValueError("invalid transaction commit marker state")
        transaction_id = _validated_transaction_id(loaded.get("transaction_id"))
        if path.name != f"{transaction_id}.yaml":
            raise ValueError("commit marker transaction_id does not match its path")
        return {
            "transaction_hash": _validated_hash(loaded.get("transaction_hash"), "transaction_hash"),
            "recovery_payload_hash": _validated_hash(
                loaded.get("recovery_payload_hash"), "recovery_payload_hash"
            ),
        }


__all__ = [
    "JournalEntry",
    "JournalState",
    "TransactionAttestation",
    "TransactionJournal",
]
