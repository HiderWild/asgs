"""Immutable DTOs for deterministic transaction plans."""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictInt,
    StrictStr,
    field_validator,
    model_serializer,
    model_validator,
)

from asgs.errors import AsgsError
from asgs.paths import normalize_repo_path


_BLOB_HASH = re.compile(r"^sha256:[0-9a-f]{64}$")


class _FrozenModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        populate_by_name=True,
    )


class TransactionContext(_FrozenModel):
    """Caller and repository snapshot identity bound to one transaction."""

    request_id: StrictStr = Field(min_length=1, max_length=128)
    actor: StrictStr = Field(min_length=1)
    workspace_id: StrictStr = Field(min_length=1)
    branch: StrictStr = Field(min_length=1)
    base_commit: StrictStr = Field(min_length=1)
    engine_version: StrictStr = Field(min_length=1)
    schema_revision: StrictInt = Field(ge=1)


class FileMutation(_FrozenModel):
    """Exact before/after bytes and hashes for one repository-relative path."""

    repo_path: StrictStr = Field(min_length=1)
    before_blob_hash: StrictStr | None = None
    after_blob_hash: StrictStr | None = None
    before_bytes_b64: StrictStr | None = None
    after_bytes_b64: StrictStr | None = None

    @field_validator("repo_path")
    @classmethod
    def _validate_repo_path(cls, value: str) -> str:
        try:
            normalized = normalize_repo_path(value)
        except AsgsError as error:
            raise ValueError("repo_path must be a portable repository path") from error
        if normalized != value:
            raise ValueError("repo_path must be a canonical repo-relative POSIX path")
        return value

    @field_validator("before_blob_hash", "after_blob_hash")
    @classmethod
    def _validate_blob_hash(cls, value: str | None) -> str | None:
        if value is not None and _BLOB_HASH.fullmatch(value) is None:
            raise ValueError("blob hashes must use sha256 followed by 64 lowercase hex digits")
        return value

    @field_validator("before_bytes_b64", "after_bytes_b64")
    @classmethod
    def _validate_base64(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            base64.b64decode(value.encode("ascii"), validate=True)
        except (UnicodeEncodeError, binascii.Error, ValueError) as error:
            raise ValueError("mutation bytes must be strict standard base64") from error
        return value

    @model_validator(mode="after")
    def _require_before_or_after_state(self) -> FileMutation:
        before_present = self._validate_side("before", self.before_blob_hash, self.before_bytes_b64)
        after_present = self._validate_side("after", self.after_blob_hash, self.after_bytes_b64)
        if not before_present and not after_present:
            raise ValueError("a file mutation must describe a before or after state")
        return self

    @staticmethod
    def _validate_side(side: str, blob_hash: str | None, bytes_b64: str | None) -> bool:
        if blob_hash is None and bytes_b64 is None:
            return False
        if blob_hash is None or bytes_b64 is None:
            raise ValueError(f"the {side} side must contain both hash and bytes")
        decoded = base64.b64decode(bytes_b64.encode("ascii"), validate=True)
        actual_hash = "sha256:" + hashlib.sha256(decoded).hexdigest()
        if blob_hash != actual_hash:
            raise ValueError(f"the {side} blob hash must match its decoded bytes")
        return True


class TransactionPlan(_FrozenModel):
    """Stable serializable plan for one or more file mutations."""

    plan_schema: Literal["asgs-transaction-plan/v1"] = Field(
        default="asgs-transaction-plan/v1", alias="schema"
    )
    transaction_id: StrictStr = Field(min_length=1)
    context: TransactionContext
    mutations: tuple[FileMutation, ...] = Field(min_length=1)

    @property
    def schema(self) -> Literal["asgs-transaction-plan/v1"]:  # type: ignore[override]
        """Expose the wire schema name without shadowing ``BaseModel.schema``."""
        return self.plan_schema

    @field_validator("context")
    @classmethod
    def _copy_context(cls, value: TransactionContext) -> TransactionContext:
        return TransactionContext(**value.model_dump())

    @field_validator("mutations")
    @classmethod
    def _copy_mutations(cls, value: tuple[FileMutation, ...]) -> tuple[FileMutation, ...]:
        return tuple(FileMutation(**mutation.model_dump()) for mutation in value)

    @model_serializer(mode="wrap")
    def _serialize_schema_alias(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        serialized: dict[str, object] = handler(self)
        if "schema" in serialized:
            schema = serialized.pop("schema")
        elif "plan_schema" in serialized:
            schema = serialized.pop("plan_schema")
        else:  # pragma: no cover - declared field is always serialized.
            return serialized
        return {"schema": schema, **serialized}


__all__ = ["FileMutation", "TransactionContext", "TransactionPlan"]
