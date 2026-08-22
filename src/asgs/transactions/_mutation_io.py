"""Exact-byte local mutation application primitives for transaction recovery."""

from __future__ import annotations

import base64
import hashlib
import os
from enum import Enum
from pathlib import Path
from typing import Literal

from asgs.errors import AsgsError, ErrorCode
from asgs.paths import resolve_repo_path
from asgs.transactions.models import FileMutation


ArtifactPurpose = Literal["stage", "tombstone"]


class TargetState(str, Enum):
    """The target's observed relation to one mutation's durable bytes."""

    BEFORE = "BEFORE"
    AFTER = "AFTER"
    UNKNOWN = "UNKNOWN"


def _mutation_bytes(mutation: FileMutation) -> tuple[bytes | None, bytes | None]:
    before = (
        None
        if mutation.before_bytes_b64 is None
        else base64.b64decode(mutation.before_bytes_b64.encode("ascii"), validate=True)
    )
    after = (
        None
        if mutation.after_bytes_b64 is None
        else base64.b64decode(mutation.after_bytes_b64.encode("ascii"), validate=True)
    )
    return before, after


def _read_optional(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _resolved_target_key(root: Path, repo_path: str) -> str:
    """Return the platform identity key for one resolved repository target."""
    return os.path.normcase(str(resolve_repo_path(root, repo_path)))


def _artifact_name(purpose: ArtifactPurpose, transaction_id: str, repo_path: str) -> str:
    identity = f"{purpose}\0{transaction_id}\0{repo_path}".encode("utf-8")
    return f".asgs-{purpose}-{hashlib.sha256(identity).hexdigest()}"


def artifact_path(
    root: Path, mutation: FileMutation, purpose: ArtifactPurpose, transaction_id: str
) -> Path:
    """Return this mutation's bounded, sibling artifact path."""
    target = resolve_repo_path(root, mutation.repo_path)
    return target.parent / _artifact_name(purpose, transaction_id, mutation.repo_path)


def classify_mutation(root: Path, mutation: FileMutation, transaction_id: str) -> TargetState:
    """Classify a target using only its exact durable bytes and tombstone."""
    target = resolve_repo_path(root, mutation.repo_path)
    before, after = _mutation_bytes(mutation)
    observed = _read_optional(target)

    if after is not None and observed == after:
        return TargetState.AFTER
    if before is not None and observed == before:
        return TargetState.BEFORE
    if before is None:
        return TargetState.BEFORE if observed is None else TargetState.UNKNOWN
    if after is None and observed is None:
        tombstone = artifact_path(root, mutation, "tombstone", transaction_id)
        return TargetState.AFTER if _read_optional(tombstone) == before else TargetState.UNKNOWN
    return TargetState.UNKNOWN


def _artifact_conflict(mutation: FileMutation, transaction_id: str, artifact: Path) -> AsgsError:
    return AsgsError(
        ErrorCode.RECOVERY_REQUIRED,
        "Transaction artifact conflicts with the durable plan.",
        details={
            "transaction_id": transaction_id,
            "repo_path": mutation.repo_path,
            "artifact": str(artifact),
        },
    )


def _state_conflict(mutation: FileMutation, transaction_id: str, state: TargetState) -> AsgsError:
    return AsgsError(
        ErrorCode.RECOVERY_REQUIRED,
        "Transaction target conflicts with the durable plan.",
        details={
            "transaction_id": transaction_id,
            "repo_path": mutation.repo_path,
            "state": state.value,
        },
    )


def _write_stage_or_verify(
    artifact: Path, expected: bytes, mutation: FileMutation, transaction_id: str
) -> None:
    """Create an exact stage once, or ensure its existing bytes are exact."""
    existing = _read_optional(artifact)
    if existing is not None:
        if existing != expected:
            raise _artifact_conflict(mutation, transaction_id, artifact)
        return

    artifact.parent.mkdir(parents=True, exist_ok=True)
    try:
        with artifact.open("xb") as stream:
            stream.write(expected)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        if _read_optional(artifact) != expected:
            raise _artifact_conflict(mutation, transaction_id, artifact)


def stage_mutation_artifact(root: Path, mutation: FileMutation, transaction_id: str) -> Path:
    """Create or verify the exact apply artifact without changing the target."""
    before, after = _mutation_bytes(mutation)
    if after is not None:
        stage = artifact_path(root, mutation, "stage", transaction_id)
        _write_stage_or_verify(stage, after, mutation, transaction_id)
        return stage

    if before is None:  # pragma: no cover - FileMutation validates this invariant.
        raise AssertionError("mutation must have before or after bytes")
    tombstone = artifact_path(root, mutation, "tombstone", transaction_id)
    existing = _read_optional(tombstone)
    if existing is not None and existing != before:
        raise _artifact_conflict(mutation, transaction_id, tombstone)
    return tombstone


def apply_mutation(root: Path, mutation: FileMutation, transaction_id: str) -> bool:
    """Apply a before-state mutation once, returning whether a replace occurred."""
    before, after = _mutation_bytes(mutation)
    state = classify_mutation(root, mutation, transaction_id)
    if state is TargetState.AFTER:
        if after is not None:
            stage = artifact_path(root, mutation, "stage", transaction_id)
            existing_stage = _read_optional(stage)
            if existing_stage is not None and existing_stage != after:
                raise _artifact_conflict(mutation, transaction_id, stage)
        return False
    if state is not TargetState.BEFORE:
        raise _state_conflict(mutation, transaction_id, state)

    target = resolve_repo_path(root, mutation.repo_path)
    if after is not None:
        stage = artifact_path(root, mutation, "stage", transaction_id)
        _write_stage_or_verify(stage, after, mutation, transaction_id)
        current_state = classify_mutation(root, mutation, transaction_id)
        if current_state is not TargetState.BEFORE:
            raise _state_conflict(mutation, transaction_id, current_state)
        os.replace(stage, target)
        return True

    if before is None:  # pragma: no cover - FileMutation validates this invariant.
        raise AssertionError("mutation must have before or after bytes")
    tombstone = artifact_path(root, mutation, "tombstone", transaction_id)
    existing = _read_optional(tombstone)
    if existing is not None and existing != before:
        raise _artifact_conflict(mutation, transaction_id, tombstone)
    current_state = classify_mutation(root, mutation, transaction_id)
    if current_state is not TargetState.BEFORE:
        raise _state_conflict(mutation, transaction_id, current_state)
    if existing is not None:
        if _read_optional(tombstone) != before:
            raise _artifact_conflict(mutation, transaction_id, tombstone)
        target.unlink()
        return True
    os.replace(target, tombstone)
    return True


def cleanup_mutation_artifact(root: Path, mutation: FileMutation, transaction_id: str) -> None:
    """Best-effort removal of only this mutation's exact artifact bytes."""
    before, after = _mutation_bytes(mutation)
    if after is not None:
        artifact = artifact_path(root, mutation, "stage", transaction_id)
        expected = after
    else:
        if before is None:  # pragma: no cover - FileMutation validates this invariant.
            return
        artifact = artifact_path(root, mutation, "tombstone", transaction_id)
        expected = before

    try:
        if artifact.read_bytes() == expected:
            artifact.unlink()
    except OSError:
        pass
