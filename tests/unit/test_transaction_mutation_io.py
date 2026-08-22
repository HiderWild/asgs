"""Durable exact-byte mutation artifact behavior."""

from __future__ import annotations

import base64
import hashlib
import os
import re
from pathlib import Path

import pytest

import asgs.transactions._mutation_io as mutation_io
from asgs.errors import AsgsError, ErrorCode
from asgs.transactions._mutation_io import (
    TargetState,
    apply_mutation,
    artifact_path,
    classify_mutation,
    cleanup_mutation_artifact,
)
from asgs.transactions.models import FileMutation


def _mutation(repo_path: str, before: bytes | None, after: bytes | None) -> FileMutation:
    values: dict[str, str] = {"repo_path": repo_path}
    if before is not None:
        values["before_bytes_b64"] = base64.b64encode(before).decode("ascii")
        values["before_blob_hash"] = "sha256:" + hashlib.sha256(before).hexdigest()
    if after is not None:
        values["after_bytes_b64"] = base64.b64encode(after).decode("ascii")
        values["after_blob_hash"] = "sha256:" + hashlib.sha256(after).hexdigest()
    return FileMutation(**values)


def _target(root: Path, mutation: FileMutation) -> Path:
    return root / Path(mutation.repo_path)


def _assert_recovery(error: pytest.ExceptionInfo[AsgsError], **details: object) -> None:
    assert error.value.code is ErrorCode.RECOVERY_REQUIRED
    assert error.value.details == details


def test_artifact_path_is_bounded_deterministic_and_local(tmp_path: Path) -> None:
    mutation = _mutation("nested/secret-target.bin", None, b"after")
    stage = artifact_path(tmp_path, mutation, "stage", "transaction-secret")
    tombstone = artifact_path(tmp_path, mutation, "tombstone", "transaction-secret")

    digest = hashlib.sha256(b"stage\0transaction-secret\0nested/secret-target.bin").hexdigest()
    assert stage == _target(tmp_path, mutation).parent / f".asgs-stage-{digest}"
    assert stage == artifact_path(tmp_path, mutation, "stage", "transaction-secret")
    assert stage.parent == _target(tmp_path, mutation).parent
    assert re.fullmatch(r"\.asgs-stage-[0-9a-f]{64}", stage.name)
    assert re.fullmatch(r"\.asgs-tombstone-[0-9a-f]{64}", tombstone.name)
    assert "transaction-secret" not in stage.name
    assert _target(tmp_path, mutation).name not in stage.name
    assert stage != tombstone
    assert stage != artifact_path(tmp_path, mutation, "stage", "other-transaction")
    assert stage != artifact_path(
        tmp_path,
        _mutation("nested/other-target.bin", None, b"after"),
        "stage",
        "transaction-secret",
    )


def test_classify_mutation_uses_exact_bytes_for_create_update_and_delete(tmp_path: Path) -> None:
    create = _mutation("create.bin", None, b"create-after\x00")
    create_target = _target(tmp_path, create)
    assert classify_mutation(tmp_path, create, "tx") is TargetState.BEFORE
    create_target.write_bytes(b"create-after\x00")
    assert classify_mutation(tmp_path, create, "tx") is TargetState.AFTER
    create_target.write_bytes(b"create-after")
    assert classify_mutation(tmp_path, create, "tx") is TargetState.UNKNOWN

    update = _mutation("update.bin", b"update-before\x00", b"update-after\x00")
    update_target = _target(tmp_path, update)
    update_target.write_bytes(b"update-before\x00")
    assert classify_mutation(tmp_path, update, "tx") is TargetState.BEFORE
    update_target.write_bytes(b"update-after\x00")
    assert classify_mutation(tmp_path, update, "tx") is TargetState.AFTER
    update_target.write_bytes(b"update-after")
    assert classify_mutation(tmp_path, update, "tx") is TargetState.UNKNOWN

    delete = _mutation("delete.bin", b"delete-before\x00", None)
    delete_target = _target(tmp_path, delete)
    delete_target.write_bytes(b"delete-before\x00")
    assert classify_mutation(tmp_path, delete, "tx") is TargetState.BEFORE
    delete_target.write_bytes(b"delete-before")
    assert classify_mutation(tmp_path, delete, "tx") is TargetState.UNKNOWN
    delete_target.unlink()
    assert classify_mutation(tmp_path, delete, "tx") is TargetState.UNKNOWN
    artifact_path(tmp_path, delete, "tombstone", "tx").write_bytes(b"delete-before\x00")
    assert classify_mutation(tmp_path, delete, "tx") is TargetState.AFTER


def test_delete_missing_target_is_after_only_with_exact_tombstone(tmp_path: Path) -> None:
    mutation = _mutation("delete.bin", b"before", None)
    tombstone = artifact_path(tmp_path, mutation, "tombstone", "tx")

    assert classify_mutation(tmp_path, mutation, "tx") is TargetState.UNKNOWN
    tombstone.write_bytes(b"different")
    assert classify_mutation(tmp_path, mutation, "tx") is TargetState.UNKNOWN
    tombstone.write_bytes(b"before")
    assert classify_mutation(tmp_path, mutation, "tx") is TargetState.AFTER


def test_apply_mutation_uses_local_artifacts_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    create = _mutation("nested/create.bin", None, b"create-after\x00")
    update = _mutation("nested/update.bin", b"update-before\x00", b"update-after\x00")
    delete = _mutation("nested/delete.bin", b"delete-before\x00", None)
    _target(tmp_path, update).parent.mkdir(parents=True)
    _target(tmp_path, update).write_bytes(b"update-before\x00")
    _target(tmp_path, delete).write_bytes(b"delete-before\x00")

    replaces: list[tuple[Path, Path]] = []
    original_replace = os.replace

    def record_replace(source: str | Path, destination: str | Path) -> None:
        replaces.append((Path(source), Path(destination)))
        original_replace(source, destination)

    monkeypatch.setattr(mutation_io.os, "replace", record_replace)

    assert apply_mutation(tmp_path, create, "tx") is True
    assert apply_mutation(tmp_path, update, "tx") is True
    assert apply_mutation(tmp_path, delete, "tx") is True
    assert _target(tmp_path, create).read_bytes() == b"create-after\x00"
    assert _target(tmp_path, update).read_bytes() == b"update-after\x00"
    assert not _target(tmp_path, delete).exists()
    assert artifact_path(tmp_path, delete, "tombstone", "tx").read_bytes() == b"delete-before\x00"
    assert replaces == [
        (artifact_path(tmp_path, create, "stage", "tx"), _target(tmp_path, create)),
        (artifact_path(tmp_path, update, "stage", "tx"), _target(tmp_path, update)),
        (_target(tmp_path, delete), artifact_path(tmp_path, delete, "tombstone", "tx")),
    ]
    assert apply_mutation(tmp_path, create, "tx") is False
    assert apply_mutation(tmp_path, update, "tx") is False
    assert apply_mutation(tmp_path, delete, "tx") is False


def test_apply_reuses_exact_stage_and_rejects_conflicting_stage(tmp_path: Path) -> None:
    mutation = _mutation("nested/update.bin", b"before", b"after")
    target = _target(tmp_path, mutation)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"before")
    stage = artifact_path(tmp_path, mutation, "stage", "tx")
    stage.write_bytes(b"after")

    assert apply_mutation(tmp_path, mutation, "tx") is True
    assert target.read_bytes() == b"after"
    assert not stage.exists()

    target.write_bytes(b"before")
    stage.write_bytes(b"conflicting")
    with pytest.raises(AsgsError) as caught:
        apply_mutation(tmp_path, mutation, "tx")

    _assert_recovery(
        caught,
        transaction_id="tx",
        repo_path="nested/update.bin",
        artifact=str(stage),
    )
    assert target.read_bytes() == b"before"
    assert stage.read_bytes() == b"conflicting"


def test_after_target_rejects_conflicting_stage(tmp_path: Path) -> None:
    mutation = _mutation("nested/update.bin", b"before", b"after")
    target = _target(tmp_path, mutation)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"after")
    stage = artifact_path(tmp_path, mutation, "stage", "tx")
    stage.write_bytes(b"conflicting")

    with pytest.raises(AsgsError) as caught:
        apply_mutation(tmp_path, mutation, "tx")

    _assert_recovery(
        caught,
        transaction_id="tx",
        repo_path="nested/update.bin",
        artifact=str(stage),
    )
    assert target.read_bytes() == b"after"
    assert stage.read_bytes() == b"conflicting"


def test_after_target_accepts_missing_or_exact_stage(tmp_path: Path) -> None:
    mutation = _mutation("nested/update.bin", b"before", b"after")
    target = _target(tmp_path, mutation)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"after")
    stage = artifact_path(tmp_path, mutation, "stage", "tx")

    assert apply_mutation(tmp_path, mutation, "tx") is False
    assert not stage.exists()
    stage.write_bytes(b"after")
    assert apply_mutation(tmp_path, mutation, "tx") is False
    assert target.read_bytes() == b"after"
    assert stage.read_bytes() == b"after"


def test_stage_mutation_artifact_creates_and_verifies_writes_without_touching_targets(
    tmp_path: Path,
) -> None:
    create = _mutation("nested/create.bin", None, b"create-after")
    update = _mutation("nested/update.bin", b"update-before", b"update-after")
    update_target = _target(tmp_path, update)
    update_target.parent.mkdir(parents=True)
    update_target.write_bytes(b"update-before")
    before = update_target.stat().st_mtime_ns

    create_stage = mutation_io.stage_mutation_artifact(tmp_path, create, "tx")
    update_stage = mutation_io.stage_mutation_artifact(tmp_path, update, "tx")

    assert create_stage == artifact_path(tmp_path, create, "stage", "tx")
    assert update_stage == artifact_path(tmp_path, update, "stage", "tx")
    assert create_stage.read_bytes() == b"create-after"
    assert update_stage.read_bytes() == b"update-after"
    assert not _target(tmp_path, create).exists()
    assert update_target.read_bytes() == b"update-before"
    assert update_target.stat().st_mtime_ns == before
    assert mutation_io.stage_mutation_artifact(tmp_path, update, "tx") == update_stage


def test_stage_mutation_artifact_only_validates_delete_tombstone_without_moving_target(
    tmp_path: Path,
) -> None:
    delete = _mutation("nested/delete.bin", b"delete-before", None)
    target = _target(tmp_path, delete)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"delete-before")
    before = target.stat().st_mtime_ns

    tombstone = mutation_io.stage_mutation_artifact(tmp_path, delete, "tx")

    assert tombstone == artifact_path(tmp_path, delete, "tombstone", "tx")
    assert not tombstone.exists()
    assert target.read_bytes() == b"delete-before"
    assert target.stat().st_mtime_ns == before
    tombstone.write_bytes(b"delete-before")
    assert mutation_io.stage_mutation_artifact(tmp_path, delete, "tx") == tombstone
    assert target.read_bytes() == b"delete-before"


@pytest.mark.parametrize("after,purpose", [(b"after", "stage"), (None, "tombstone")])
def test_stage_mutation_artifact_rejects_conflicting_existing_artifact(
    tmp_path: Path, after: bytes | None, purpose: mutation_io.ArtifactPurpose
) -> None:
    mutation = _mutation("nested/target.bin", b"before", after)
    artifact = artifact_path(tmp_path, mutation, purpose, "tx")
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"conflict")

    with pytest.raises(AsgsError) as caught:
        mutation_io.stage_mutation_artifact(tmp_path, mutation, "tx")

    _assert_recovery(
        caught,
        transaction_id="tx",
        repo_path="nested/target.bin",
        artifact=str(artifact),
    )


def test_apply_reuses_exact_tombstone_and_rejects_conflicting_tombstone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mutation = _mutation("nested/delete.bin", b"before", None)
    target = _target(tmp_path, mutation)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"before")
    tombstone = artifact_path(tmp_path, mutation, "tombstone", "tx")
    tombstone.write_bytes(b"before")
    original_mtime = tombstone.stat().st_mtime_ns
    replaces: list[tuple[Path, Path]] = []
    original_replace = os.replace

    def record_replace(source: str | Path, destination: str | Path) -> None:
        replaces.append((Path(source), Path(destination)))
        original_replace(source, destination)

    monkeypatch.setattr(mutation_io.os, "replace", record_replace)

    assert apply_mutation(tmp_path, mutation, "tx") is True
    assert not target.exists()
    assert tombstone.read_bytes() == b"before"
    assert tombstone.stat().st_mtime_ns == original_mtime
    assert replaces == []

    target.write_bytes(b"before")
    conflict = artifact_path(tmp_path, mutation, "tombstone", "different-transaction")
    conflict.write_bytes(b"conflicting")
    with pytest.raises(AsgsError) as caught:
        apply_mutation(tmp_path, mutation, "different-transaction")

    _assert_recovery(
        caught,
        transaction_id="different-transaction",
        repo_path="nested/delete.bin",
        artifact=str(conflict),
    )
    assert target.read_bytes() == b"before"
    assert conflict.read_bytes() == b"conflicting"


def test_apply_unknown_target_requires_recovery(tmp_path: Path) -> None:
    mutation = _mutation("update.bin", b"before", b"after")
    _target(tmp_path, mutation).write_bytes(b"unknown")

    with pytest.raises(AsgsError) as caught:
        apply_mutation(tmp_path, mutation, "tx")

    _assert_recovery(caught, transaction_id="tx", repo_path="update.bin", state="UNKNOWN")


def test_cleanup_removes_only_exact_expected_artifact_and_ignores_os_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    update = _mutation("nested/update.bin", b"before", b"after")
    stage = artifact_path(tmp_path, update, "stage", "tx")
    stage.parent.mkdir(parents=True)
    neighbor = stage.with_name(f"{stage.name}-neighbor")
    stage.write_bytes(b"after")
    neighbor.write_bytes(b"after")

    cleanup_mutation_artifact(tmp_path, update, "tx")
    assert not stage.exists()
    assert neighbor.read_bytes() == b"after"

    stage.write_bytes(b"conflicting")
    cleanup_mutation_artifact(tmp_path, update, "tx")
    assert stage.read_bytes() == b"conflicting"
    assert neighbor.read_bytes() == b"after"

    delete = _mutation("nested/delete.bin", b"before", None)
    tombstone = artifact_path(tmp_path, delete, "tombstone", "tx")
    tombstone.write_bytes(b"before")
    cleanup_mutation_artifact(tmp_path, delete, "tx")
    assert not tombstone.exists()

    stage.write_bytes(b"after")
    original_unlink = Path.unlink

    def locked_unlink(path: Path, *args: object, **kwargs: object) -> None:
        if path == stage:
            raise OSError("locked")
        original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked_unlink)
    cleanup_mutation_artifact(tmp_path, update, "tx")
    assert stage.read_bytes() == b"after"
