"""MCP-specific transaction identities and immutable v2/v3 plan DTOs."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from typing import TYPE_CHECKING, Literal, TypeAlias
from uuid import UUID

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

from asgs.paths import portable_repo_path_collision_key
from asgs.transactions.hashing import blob_hash
from asgs.transactions.models import FileMutation, TransactionPlan

if TYPE_CHECKING:
    from asgs.commands.bundle import RecordBundleIntent
    from asgs.commands.service import RecordMutationIntent


_MCP_ID = re.compile(r"^mcp-[0-9a-f]{64}$")
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")


class _FrozenModel(BaseModel):
    """Strict, immutable MCP-only DTO base."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        populate_by_name=True,
    )


def derive_mcp_transaction_id(workspace_id: UUID, request_id: str) -> str:
    """Return the deterministic MCP transaction ID for one request identity."""
    if type(workspace_id) is not UUID:
        raise TypeError("workspace_id must be an exact UUID")
    if type(request_id) is not str:
        raise TypeError("request_id must be a string")
    if not request_id or len(request_id) > 128:
        raise ValueError("request_id must be a non-empty string of at most 128 characters")
    identity = {"workspace_id": str(workspace_id), "request_id": request_id}
    payload = json.dumps(
        identity,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return "mcp-" + hashlib.sha256(payload).hexdigest()


class McpTransactionContextV2(_FrozenModel):
    """Caller identity and semantic request fingerprint for an MCP plan."""

    request_id: StrictStr = Field(min_length=1, max_length=128)
    actor: StrictStr = Field(min_length=1)
    workspace_id: StrictStr = Field(min_length=1)
    branch: StrictStr = Field(min_length=1)
    base_commit: StrictStr = Field(min_length=1)
    engine_version: StrictStr = Field(min_length=1)
    schema_revision: StrictInt = Field(ge=1)
    request_fingerprint: StrictStr

    @field_validator("request_fingerprint")
    @classmethod
    def _validate_fingerprint(cls, value: str) -> str:
        if _SHA256.fullmatch(value) is None:
            raise ValueError("request_fingerprint must be sha256 plus 64 lowercase hex digits")
        return value


class McpTransactionContextV3(_FrozenModel):
    """Bundle command identity and semantic fingerprint without an actor field."""

    request_id: StrictStr = Field(min_length=1, max_length=128)
    workspace_id: StrictStr = Field(min_length=1)
    branch: StrictStr = Field(min_length=1)
    base_commit: StrictStr = Field(min_length=1)
    engine_version: StrictStr = Field(min_length=1)
    schema_revision: StrictInt = Field(ge=1)
    request_fingerprint: StrictStr
    command_name: StrictStr = Field(min_length=1)

    @field_validator("request_fingerprint")
    @classmethod
    def _validate_fingerprint(cls, value: str) -> str:
        if _SHA256.fullmatch(value) is None:
            raise ValueError("request_fingerprint must be sha256 plus 64 lowercase hex digits")
        return value


class McpTransactionPlanV2(_FrozenModel):
    """One immutable MCP record mutation with a v2 wire schema."""

    plan_schema: Literal["asgs-transaction-plan/v2"] = Field(
        default="asgs-transaction-plan/v2", alias="schema"
    )
    transaction_id: StrictStr
    context: McpTransactionContextV2
    mutations: tuple[FileMutation]

    @property
    def schema(self) -> Literal["asgs-transaction-plan/v2"]:  # type: ignore[override]
        """Expose the wire schema without shadowing ``BaseModel.schema``."""
        return self.plan_schema

    @field_validator("transaction_id")
    @classmethod
    def _validate_mcp_id(cls, value: str) -> str:
        if _MCP_ID.fullmatch(value) is None:
            raise ValueError("V2 transaction_id must be mcp- plus 64 lowercase hex digits")
        return value

    @field_validator("context")
    @classmethod
    def _copy_context(cls, value: McpTransactionContextV2) -> McpTransactionContextV2:
        return McpTransactionContextV2(**value.model_dump())

    @field_validator("mutations")
    @classmethod
    def _copy_mutations(cls, value: tuple[FileMutation]) -> tuple[FileMutation]:
        return (FileMutation(**value[0].model_dump()),)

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


class McpTransactionPlanV3(_FrozenModel):
    """One ordered, bounded MCP record bundle with a v3 wire schema."""

    plan_schema: Literal["asgs-transaction-plan/v3"] = Field(
        default="asgs-transaction-plan/v3", alias="schema"
    )
    transaction_id: StrictStr
    context: McpTransactionContextV3
    mutations: tuple[FileMutation, ...] = Field(min_length=1, max_length=64)
    create_path_policies: tuple[Literal["generic", "strict_core"] | None, ...] | None = None

    @property
    def schema(self) -> Literal["asgs-transaction-plan/v3"]:  # type: ignore[override]
        """Expose the wire schema without shadowing ``BaseModel.schema``."""
        return self.plan_schema

    @field_validator("transaction_id")
    @classmethod
    def _validate_mcp_id(cls, value: str) -> str:
        if _MCP_ID.fullmatch(value) is None:
            raise ValueError("V3 transaction_id must be mcp- plus 64 lowercase hex digits")
        return value

    @field_validator("context")
    @classmethod
    def _copy_context(cls, value: McpTransactionContextV3) -> McpTransactionContextV3:
        return McpTransactionContextV3(**value.model_dump())

    @field_validator("mutations")
    @classmethod
    def _copy_unique_mutations(cls, value: tuple[FileMutation, ...]) -> tuple[FileMutation, ...]:
        paths: set[str] = set()
        collision_keys: set[str] = set()
        copied: list[FileMutation] = []
        for mutation in value:
            if mutation.repo_path in paths:
                raise ValueError("V3 transaction plan contains duplicate mutation repo_path values")
            collision_key = portable_repo_path_collision_key(mutation.repo_path)
            if collision_key in collision_keys:
                raise ValueError(
                    "V3 transaction plan contains Windows-equivalent mutation repo_path values"
                )
            paths.add(mutation.repo_path)
            collision_keys.add(collision_key)
            copied.append(FileMutation(**mutation.model_dump()))
        return tuple(copied)

    @model_validator(mode="after")
    def _require_derived_transaction_id(self) -> McpTransactionPlanV3:
        try:
            workspace_id = UUID(self.context.workspace_id)
        except ValueError:
            raise ValueError("V3 context workspace_id must be a UUID") from None
        expected = derive_mcp_transaction_id(workspace_id, self.context.request_id)
        if self.transaction_id != expected:
            raise ValueError(
                "V3 transaction_id must be derived from context workspace_id and request_id"
            )
        if self.create_path_policies is not None:
            if len(self.create_path_policies) != len(self.mutations):
                raise ValueError("V3 create_path_policies must align with mutations")
            for mutation, policy in zip(self.mutations, self.create_path_policies, strict=True):
                is_create = (
                    mutation.before_bytes_b64 is None and mutation.after_bytes_b64 is not None
                )
                if (policy is not None) != is_create:
                    raise ValueError("V3 create_path_policies must mark exactly create mutations")
        return self

    @model_serializer(mode="wrap")
    def _serialize_schema_alias(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        serialized: dict[str, object] = handler(self)
        if serialized.get("create_path_policies") is None:
            serialized.pop("create_path_policies", None)
        if "schema" in serialized:
            schema = serialized.pop("schema")
        elif "plan_schema" in serialized:
            schema = serialized.pop("plan_schema")
        else:  # pragma: no cover - declared field is always serialized.
            return serialized
        return {"schema": schema, **serialized}


DurablePlan: TypeAlias = TransactionPlan | McpTransactionPlanV2 | McpTransactionPlanV3


def file_mutation_from_intent(intent: RecordMutationIntent) -> FileMutation:
    """Convert one already-planned record intent into its exact file mutation."""
    before_bytes = intent.before_bytes
    after_bytes = intent.after_bytes
    return FileMutation(
        repo_path=intent.repo_path,
        before_blob_hash=None if before_bytes is None else blob_hash(before_bytes),
        after_blob_hash=None if after_bytes is None else blob_hash(after_bytes),
        before_bytes_b64=(
            None if before_bytes is None else base64.b64encode(before_bytes).decode("ascii")
        ),
        after_bytes_b64=(
            None if after_bytes is None else base64.b64encode(after_bytes).decode("ascii")
        ),
    )


def build_mcp_plan(
    transaction_id: str, context: McpTransactionContextV2, intent: RecordMutationIntent
) -> McpTransactionPlanV2:
    """Build exactly one MCP mutation from an already-planned record intent."""
    return McpTransactionPlanV2(
        transaction_id=transaction_id,
        context=context,
        mutations=(file_mutation_from_intent(intent),),
    )


def build_mcp_bundle_plan(
    transaction_id: str,
    context: McpTransactionContextV3,
    bundle_intent: RecordBundleIntent,
    *,
    create_path_policies: tuple[Literal["generic", "strict_core"] | None, ...] | None = None,
) -> McpTransactionPlanV3:
    """Bind one planned record bundle to its authoritative v3 identity."""
    from asgs.commands.bundle import RecordBundleIntent

    if type(bundle_intent) is not RecordBundleIntent:
        raise TypeError("bundle_intent must be an exact RecordBundleIntent")
    if transaction_id != bundle_intent.transaction_id:
        raise ValueError("transaction_id must match bundle_intent transaction_id")
    if context.command_name != bundle_intent.command_name:
        raise ValueError("context command_name must match bundle_intent command_name")
    if context.request_fingerprint != bundle_intent.request_fingerprint:
        raise ValueError("context request_fingerprint must match bundle_intent request_fingerprint")
    return McpTransactionPlanV3(
        transaction_id=transaction_id,
        context=context,
        mutations=tuple(file_mutation_from_intent(intent) for intent in bundle_intent.intents),
        create_path_policies=create_path_policies,
    )


__all__ = [
    "DurablePlan",
    "McpTransactionContextV2",
    "McpTransactionContextV3",
    "McpTransactionPlanV2",
    "McpTransactionPlanV3",
    "build_mcp_bundle_plan",
    "build_mcp_plan",
    "derive_mcp_transaction_id",
    "file_mutation_from_intent",
]
