"""Strict, dependency-free MCP wire DTOs.

This module intentionally does not import command or transaction packages.  Tool
handlers translate these neutral wire models to ASGS domain objects after the
MCP boundary has validated the request.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import fields as dataclass_fields
from dataclasses import is_dataclass
from types import MappingProxyType
from typing import Annotated, Literal, TypeVar, cast
from uuid import UUID

from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase
from mcp.types import ToolAnnotations
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationInfo,
    field_validator,
    model_serializer,
    model_validator,
)
from typing_extensions import TypeAliasType

from asgs.architecture.models import (
    ArchitectureGuide,
    ArchitectureLinkSet,
    ArchitectureMaterial,
    ArchitectureSection,
    ArchitectureSubject,
)
from asgs.records.meta import parse_record_metadata


JsonValue = TypeAliasType(
    "JsonValue",
    "bool | int | float | str | None | list[JsonValue] | dict[str, JsonValue]",
)

_PROTECTED_FIELDS = frozenset({"id", "type", "_meta"})
_MCP_TRANSACTION_ID = re.compile(r"^mcp-[0-9a-f]{64}$")
_TRANSACTION_HASH = re.compile(r"^sha256:[0-9a-f]{64}$")
_WORKTREE_DERIVED_ID = re.compile(r"^wt-[0-9a-f]{16}$")


def canonical_uuid_text(value: str) -> str:
    """Require canonical lowercase hyphenated text instead of UUID coercion."""
    identifier = UUID(value)
    if str(identifier) != value:
        raise ValueError("UUID text must be canonical lowercase hyphenated form")
    return value


CanonicalUuidText = Annotated[StrictStr, AfterValidator(canonical_uuid_text)]


def _check_finite_json(value: object, active_ids: set[int] | None = None) -> object:
    """Copy exactly finite, acyclic JSON-compatible values for a wire DTO."""
    if type(value) in (type(None), bool, int, str):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("JSON numbers must be finite")
        return value
    if not isinstance(value, (Mapping, list, tuple)):
        raise TypeError("value must be finite JSON data")
    if active_ids is None:
        active_ids = set()
    value_id = id(value)
    if value_id in active_ids:
        raise ValueError("JSON values must be acyclic")
    active_ids.add(value_id)
    try:
        if isinstance(value, Mapping):
            copied: dict[str, object] = {}
            for key, item in value.items():
                if type(key) is not str:
                    raise TypeError("JSON object keys must be strings")
                copied[key] = _check_finite_json(item, active_ids)
            return copied
        return [_check_finite_json(item, active_ids) for item in value]
    finally:
        active_ids.remove(value_id)


def _freeze_json(value: object, active_ids: set[int] | None = None) -> object:
    """Return a deep immutable finite JSON copy for a result envelope."""
    if type(value) in (type(None), bool, int, str):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("JSON numbers must be finite")
        return value
    if not isinstance(value, (Mapping, list, tuple)):
        raise TypeError("value must be finite JSON data")
    if active_ids is None:
        active_ids = set()
    value_id = id(value)
    if value_id in active_ids:
        raise ValueError("JSON values must be acyclic")
    active_ids.add(value_id)
    try:
        if isinstance(value, Mapping):
            copied: dict[str, object] = {}
            for key, item in value.items():
                if type(key) is not str:
                    raise TypeError("JSON object keys must be strings")
                copied[key] = _freeze_json(item, active_ids)
            return MappingProxyType(copied)
        return tuple(_freeze_json(item, active_ids) for item in value)
    finally:
        active_ids.remove(value_id)


def _json_for_wire(value: object) -> object:
    if type(value) in (type(None), bool, int, float, str):
        return value
    if isinstance(value, Mapping):
        return {key: _json_for_wire(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_json_for_wire(item) for item in value]
    raise TypeError("value must be finite JSON data")


class StrictArgs(ArgModelBase):
    """FastMCP's shallow argument protocol with strict, closed request schemas."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid", strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        return {
            field_info.alias or field_name: getattr(self, field_name)
            for field_name, field_info in self.__class__.model_fields.items()
        }


class EmptyRequest(StrictArgs):
    """Named strict empty request base."""


class StatusRequest(EmptyRequest):
    """Input for ``asgs_status``."""


class AuditRequest(EmptyRequest):
    """Input for ``asgs_audit_adoption``."""


class AttachRequest(EmptyRequest):
    """Input for ``asgs_workspace_attach``."""


class AgentDeclareRequest(StrictArgs):
    """Input for ``asgs_agent_declare``: the declared agent type.

    The declaration is connection metadata (audit metadata only, never
    authority): only the literal agent type is admitted, no workspace
    identity, path, or mutation surface.
    """

    agent_type: Literal["explorer", "planner", "executor"]


class WhereClauseDto(StrictArgs):
    """Structured query predicate with exact presence semantics."""

    field: StrictStr = Field(min_length=1)
    operator: Literal["eq", "exists", "contains"]
    value: JsonValue | None = None

    @field_validator("value", mode="before")
    @classmethod
    def _finite_value(cls, value: object) -> object:
        return _check_finite_json(value)

    @model_validator(mode="after")
    def _validate_value_presence(self) -> WhereClauseDto:
        supplied = "value" in self.model_fields_set
        if self.operator in {"eq", "contains"} and not supplied:
            raise ValueError(f"{self.operator} predicates require value")
        if self.operator == "exists" and supplied and type(self.value) is not bool:
            raise ValueError("exists predicates accept only bool or an omitted value")
        return self


class QueryRequestDto(StrictArgs):
    record_type: StrictStr | None = Field(default=None, min_length=1)
    where: Sequence[WhereClauseDto] = ()
    select: Sequence[Annotated[StrictStr, Field(min_length=1)]] = ()
    limit: StrictInt = Field(default=100, ge=1, le=1000)

    @field_validator("where", "select")
    @classmethod
    def _freeze_sequences(cls, value: Sequence[object]) -> tuple[object, ...]:
        if isinstance(value, (str, bytes)):
            raise TypeError("query sequences must not be strings")
        return tuple(value)


class NodeRequest(StrictArgs):
    record_id: StrictStr = Field(min_length=1)


class ExploreRequest(StrictArgs):
    text: StrictStr
    limit: StrictInt = Field(default=100, ge=1, le=1000)


class _OperationDto(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    field: StrictStr = Field(min_length=1)

    @field_validator("field")
    @classmethod
    def _reject_system_fields(cls, value: str) -> str:
        if value in _PROTECTED_FIELDS:
            raise ValueError("system fields cannot be changed by a client operation")
        return value


class SetOperationDto(_OperationDto):
    op: Literal["set"]
    value: JsonValue

    @field_validator("value", mode="before")
    @classmethod
    def _finite_value(cls, value: object) -> object:
        return _check_finite_json(value)


class ReplaceOperationDto(_OperationDto):
    op: Literal["replace"]
    value: JsonValue

    @field_validator("value", mode="before")
    @classmethod
    def _finite_value(cls, value: object) -> object:
        return _check_finite_json(value)


class UnsetOperationDto(_OperationDto):
    op: Literal["unset"]


class AppendOperationDto(_OperationDto):
    op: Literal["append"]
    value: JsonValue

    @field_validator("value", mode="before")
    @classmethod
    def _finite_value(cls, value: object) -> object:
        return _check_finite_json(value)


class RemoveOperationDto(_OperationDto):
    op: Literal["remove"]
    value: JsonValue

    @field_validator("value", mode="before")
    @classmethod
    def _finite_value(cls, value: object) -> object:
        return _check_finite_json(value)


RecordOperation = Annotated[
    SetOperationDto
    | ReplaceOperationDto
    | UnsetOperationDto
    | AppendOperationDto
    | RemoveOperationDto,
    Field(discriminator="op"),
]


class _RecordRequest(StrictArgs):
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    record_type: StrictStr = Field(min_length=1)
    record_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=0)


class CreateRequest(_RecordRequest):
    expected_revision: Literal[0]
    fields: dict[StrictStr, JsonValue]

    @field_validator("expected_revision", mode="before")
    @classmethod
    def _integer_zero(cls, value: object) -> int:
        if type(value) is not int or value != 0:
            raise ValueError("expected_revision must be the integer zero")
        return value

    @field_validator("fields", mode="before")
    @classmethod
    def _finite_fields(cls, value: object) -> object:
        copied = _check_finite_json(value)
        if not isinstance(copied, Mapping):
            raise TypeError("fields must be an object")
        if any(name in _PROTECTED_FIELDS for name in copied):
            raise ValueError("system fields cannot be supplied by a client")
        return dict(copied)


class CreateRequirementRequest(StrictArgs):
    """Create one Requirement through the Requirement-only thin wrapper.

    ``record_type`` is closed to ``Requirement`` and never accepted on the
    wire; ``lifecycle_status`` is accepted only as ``active`` (or omitted,
    in which case the handler forces it).
    """

    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    record_id: StrictStr = Field(min_length=1)
    expected_revision: Literal[0]
    fields: dict[StrictStr, JsonValue]

    @field_validator("expected_revision", mode="before")
    @classmethod
    def _integer_zero(cls, value: object) -> int:
        if type(value) is not int or value != 0:
            raise ValueError("expected_revision must be the integer zero")
        return value

    @field_validator("fields", mode="before")
    @classmethod
    def _finite_fields(cls, value: object) -> object:
        copied = _check_finite_json(value)
        if not isinstance(copied, Mapping):
            raise TypeError("fields must be an object")
        if any(name in _PROTECTED_FIELDS for name in copied):
            raise ValueError("system fields cannot be supplied by a client")
        return dict(copied)

    @model_validator(mode="after")
    def _active_initial_lifecycle(self) -> CreateRequirementRequest:
        if "lifecycle_status" in self.fields and self.fields["lifecycle_status"] != "active":
            raise ValueError("Requirement creation forces lifecycle_status=active")
        return self


class UpdateRequest(_RecordRequest):
    operations: Sequence[RecordOperation] = Field(min_length=1)

    @field_validator("operations")
    @classmethod
    def _freeze_operations(cls, value: Sequence[RecordOperation]) -> tuple[RecordOperation, ...]:
        if isinstance(value, (str, bytes)):
            raise TypeError("operations must be an array")
        return tuple(value)


class DeleteRequest(_RecordRequest):
    """No client-supplied fields or operations are admitted for deletion."""


class RecoverRequest(StrictArgs):
    workspace_id: CanonicalUuidText


def _closed_array(value: object, label: str) -> tuple[object, ...]:
    """Accept only JSON-array-shaped input and make it immutable at the boundary."""
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise TypeError(f"{label} must be an array")
    return tuple(value)


def _unique_attribute(values: tuple[object, ...], attribute: str, label: str) -> None:
    identifiers = tuple(getattr(value, attribute, None) for value in values)
    if len(set(identifiers)) != len(identifiers):
        raise ValueError(f"{label} must not contain duplicate IDs")


class _ClosedTaggedAction(BaseModel):
    """Strict inner alternative for a public tagged MCP action request."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class PlanDraftDto(_ClosedTaggedAction):
    """Caller-owned Plan fields; system lifecycle fields are intentionally absent."""

    plan_id: StrictStr = Field(min_length=1)
    summary: StrictStr = Field(min_length=1)
    description: StrictStr = Field(min_length=1)
    requirement_ids: tuple[StrictStr, ...] = Field(min_length=1, max_length=100)
    included_components: tuple[StrictStr, ...] = Field(max_length=100)
    included_paths: tuple[StrictStr, ...] = Field(min_length=1, max_length=100)
    included_behaviors: tuple[StrictStr, ...] = Field(max_length=100)
    excluded_components: tuple[StrictStr, ...] = Field(max_length=100)
    excluded_paths: tuple[StrictStr, ...] = Field(max_length=100)
    excluded_behaviors: tuple[StrictStr, ...] = Field(max_length=100)

    @field_validator(
        "requirement_ids",
        "included_components",
        "included_paths",
        "included_behaviors",
        "excluded_components",
        "excluded_paths",
        "excluded_behaviors",
        mode="before",
    )
    @classmethod
    def _array_fields(cls, value: object, info: ValidationInfo) -> tuple[object, ...]:
        field_name = info.field_name
        if field_name is None:  # pragma: no cover - Pydantic always names field validators.
            raise TypeError("array validator requires a field name")
        return _closed_array(value, field_name)

    @field_validator(
        "requirement_ids",
        "included_components",
        "included_paths",
        "included_behaviors",
        "excluded_components",
        "excluded_paths",
        "excluded_behaviors",
    )
    @classmethod
    def _unique_values(cls, value: tuple[str, ...], info: ValidationInfo) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError(f"{info.field_name} must not contain duplicates")
        return value


class PlanStageDraftDto(_ClosedTaggedAction):
    """Caller-owned PlanStage fields without parent/status mutation escape hatches."""

    stage_id: StrictStr = Field(min_length=1)
    ordinal: StrictInt = Field(ge=1)
    summary: StrictStr = Field(min_length=1)
    description: StrictStr = Field(min_length=1)
    depends_on_stage_ids: tuple[StrictStr, ...] = Field(max_length=14)
    entry_conditions: tuple[StrictStr, ...] = Field(max_length=100)
    expected_results: tuple[StrictStr, ...] = Field(max_length=100)
    completion_conditions: tuple[StrictStr, ...] = Field(min_length=1, max_length=100)
    speculative_start_forbidden: StrictBool | None = None
    default_agent_profile_id: StrictStr | None = Field(default=None, min_length=1)
    default_agent_profile_revision: StrictInt | None = Field(default=None, ge=1)
    default_agent_profile_digest: StrictStr | None = Field(default=None, min_length=1)
    coordinator_profile_id: StrictStr | None = Field(default=None, min_length=1)
    coordinator_profile_revision: StrictInt | None = Field(default=None, ge=1)
    coordinator_profile_digest: StrictStr | None = Field(default=None, min_length=1)

    @field_validator(
        "depends_on_stage_ids",
        "entry_conditions",
        "expected_results",
        "completion_conditions",
        mode="before",
    )
    @classmethod
    def _array_fields(cls, value: object, info: ValidationInfo) -> tuple[object, ...]:
        field_name = info.field_name
        if field_name is None:  # pragma: no cover - Pydantic always names field validators.
            raise TypeError("array validator requires a field name")
        return _closed_array(value, field_name)

    def _validate_profile_triplet(self, prefix: str) -> None:
        values = tuple(
            getattr(self, f"{prefix}_{suffix}") for suffix in ("id", "revision", "digest")
        )
        if any(value is not None for value in values) and not all(
            value is not None for value in values
        ):
            raise ValueError(
                f"{prefix} profile references require ID, revision, and digest together"
            )

    @model_validator(mode="after")
    def _validate_optional_fields(self) -> PlanStageDraftDto:
        if (
            "speculative_start_forbidden" in self.model_fields_set
            and self.speculative_start_forbidden is None
        ):
            raise ValueError("speculative_start_forbidden must be omitted instead of null")
        self._validate_profile_triplet("default_agent_profile")
        self._validate_profile_triplet("coordinator_profile")
        return self


class PlanStageStructureUpdateDto(_ClosedTaggedAction):
    stage_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=1)
    ordinal: StrictInt = Field(ge=1)
    depends_on_stage_ids: tuple[StrictStr, ...] = Field(max_length=14)

    @field_validator("depends_on_stage_ids", mode="before")
    @classmethod
    def _array_dependencies(cls, value: object) -> tuple[object, ...]:
        return _closed_array(value, "depends_on_stage_ids")


class PlanStageRevisionDto(_ClosedTaggedAction):
    stage_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=1)


class _PlanBundleActionDto(_ClosedTaggedAction):
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)


class CreatePlanWithStagesRequestDto(_PlanBundleActionDto):
    action: Literal["create_plan_with_stages"]
    plan: PlanDraftDto
    stages: tuple[PlanStageDraftDto, ...] = Field(min_length=1, max_length=15)

    @field_validator("stages", mode="before")
    @classmethod
    def _array_stages(cls, value: object) -> tuple[object, ...]:
        return _closed_array(value, "stages")

    @model_validator(mode="after")
    def _unique_stages(self) -> CreatePlanWithStagesRequestDto:
        _unique_attribute(cast(tuple[object, ...], self.stages), "stage_id", "stages")
        return self


class AddPlanStageRequestDto(_PlanBundleActionDto):
    action: Literal["add_plan_stage"]
    plan_id: StrictStr = Field(min_length=1)
    stage: PlanStageDraftDto


class UpdatePlanStructureRequestDto(_PlanBundleActionDto):
    action: Literal["update_plan_structure"]
    plan_id: StrictStr = Field(min_length=1)
    stage_updates: tuple[PlanStageStructureUpdateDto, ...] = Field(min_length=1, max_length=15)

    @field_validator("stage_updates", mode="before")
    @classmethod
    def _array_updates(cls, value: object) -> tuple[object, ...]:
        return _closed_array(value, "stage_updates")

    @model_validator(mode="after")
    def _unique_updates(self) -> UpdatePlanStructureRequestDto:
        _unique_attribute(cast(tuple[object, ...], self.stage_updates), "stage_id", "stage_updates")
        return self


class DeletePlanStageRequestDto(_PlanBundleActionDto):
    action: Literal["delete_plan_stage"]
    plan_id: StrictStr = Field(min_length=1)
    stage_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=1)


class DeletePlanWithStagesRequestDto(_PlanBundleActionDto):
    action: Literal["delete_plan_with_stages"]
    plan_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=1)
    stage_revisions: tuple[PlanStageRevisionDto, ...] = Field(max_length=15)

    @field_validator("stage_revisions", mode="before")
    @classmethod
    def _array_revisions(cls, value: object) -> tuple[object, ...]:
        return _closed_array(value, "stage_revisions")

    @model_validator(mode="after")
    def _unique_revisions(self) -> DeletePlanWithStagesRequestDto:
        _unique_attribute(
            cast(tuple[object, ...], self.stage_revisions), "stage_id", "stage_revisions"
        )
        return self


PlanBundleActionDto = Annotated[
    CreatePlanWithStagesRequestDto
    | AddPlanStageRequestDto
    | UpdatePlanStructureRequestDto
    | DeletePlanStageRequestDto
    | DeletePlanWithStagesRequestDto,
    Field(discriminator="action"),
]
PlanBundleActionName = Literal[
    "create_plan_with_stages",
    "add_plan_stage",
    "update_plan_structure",
    "delete_plan_stage",
    "delete_plan_with_stages",
]


class PlanBundleRequest(RootModel[PlanBundleActionDto], ArgModelBase):
    """One closed tagged Plan/Stage structure action without raw mutations."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        # FastMCP validates once before invoking ``bound_handler``.  Preserve
        # omission through that handoff: optional PlanStage defaults serialized
        # as explicit nulls would no longer be the same strict tagged request.
        return cast(dict[str, object], self.root.model_dump(mode="python", exclude_unset=True))

    @property
    def action(self) -> PlanBundleActionName:
        return self.root.action

    @property
    def workspace_id(self) -> str:
        return self.root.workspace_id

    @property
    def request_id(self) -> str:
        return self.root.request_id


class _DefinitionLifecycleActionDto(_ClosedTaggedAction):
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    record_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=0)


class RetireRequirementRequestDto(_DefinitionLifecycleActionDto):
    action: Literal["retire_requirement"]


class RetireAgentProfileRequestDto(_DefinitionLifecycleActionDto):
    action: Literal["retire_agent_profile"]


class RetireTestCaseRequestDto(_DefinitionLifecycleActionDto):
    action: Literal["retire_test_case"]


class ActivateContractRequestDto(_DefinitionLifecycleActionDto):
    action: Literal["activate_contract"]


class RetireContractRequestDto(_DefinitionLifecycleActionDto):
    action: Literal["retire_contract"]


DefinitionLifecycleActionDto = Annotated[
    RetireRequirementRequestDto
    | RetireAgentProfileRequestDto
    | RetireTestCaseRequestDto
    | ActivateContractRequestDto
    | RetireContractRequestDto,
    Field(discriminator="action"),
]
DefinitionLifecycleActionName = Literal[
    "retire_requirement",
    "retire_agent_profile",
    "retire_test_case",
    "activate_contract",
    "retire_contract",
]


class DefinitionLifecycleRequest(RootModel[DefinitionLifecycleActionDto], ArgModelBase):
    """One closed static-definition lifecycle action without status patching."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        return cast(dict[str, object], self.root.model_dump(mode="python", exclude_unset=True))

    @property
    def action(self) -> DefinitionLifecycleActionName:
        return self.root.action

    @property
    def workspace_id(self) -> str:
        return self.root.workspace_id

    @property
    def request_id(self) -> str:
        return self.root.request_id

    @property
    def record_id(self) -> str:
        return self.root.record_id

    @property
    def expected_revision(self) -> int:
        return self.root.expected_revision


class ExecutionStatusActionDto(_ClosedTaggedAction):
    """Shared identity fields for one closed Plan/Stage/Task execution action."""

    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    record_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=0)


class BlockedExecutionStatusActionDto(ExecutionStatusActionDto):
    """Execution actions that also bind a durable blocked reason."""

    blocked_reason: StrictStr = Field(min_length=1, max_length=2000)


class ReworkExecutionStatusActionDto(ExecutionStatusActionDto):
    """Execution actions that also bind a durable rework reason."""

    rework_reason: StrictStr = Field(min_length=1, max_length=2000)


class StartPlanRequestDto(ExecutionStatusActionDto):
    action: Literal["start_plan"]


class PausePlanRequestDto(ExecutionStatusActionDto):
    action: Literal["pause_plan"]


class ResumePlanRequestDto(ExecutionStatusActionDto):
    action: Literal["resume_plan"]


class BlockPlanRequestDto(BlockedExecutionStatusActionDto):
    action: Literal["block_plan"]


class StartStageRequestDto(ExecutionStatusActionDto):
    action: Literal["start_stage"]


class PauseStageRequestDto(ExecutionStatusActionDto):
    action: Literal["pause_stage"]


class ResumeStageRequestDto(ExecutionStatusActionDto):
    action: Literal["resume_stage"]


class BlockStageRequestDto(BlockedExecutionStatusActionDto):
    action: Literal["block_stage"]


class ReworkStageRequestDto(ReworkExecutionStatusActionDto):
    action: Literal["rework_stage"]


class CancelStageRequestDto(ExecutionStatusActionDto):
    action: Literal["cancel_stage"]


class StartTaskRequestDto(ExecutionStatusActionDto):
    action: Literal["start_task"]


class PauseTaskRequestDto(ExecutionStatusActionDto):
    action: Literal["pause_task"]


class ResumeTaskRequestDto(ExecutionStatusActionDto):
    action: Literal["resume_task"]


class BlockTaskRequestDto(BlockedExecutionStatusActionDto):
    action: Literal["block_task"]


class ReworkTaskRequestDto(ReworkExecutionStatusActionDto):
    action: Literal["rework_task"]


class CancelTaskRequestDto(ExecutionStatusActionDto):
    action: Literal["cancel_task"]


ExecutionStatusActionName = Literal[
    "start_plan",
    "pause_plan",
    "resume_plan",
    "block_plan",
    "start_stage",
    "pause_stage",
    "resume_stage",
    "block_stage",
    "rework_stage",
    "cancel_stage",
    "start_task",
    "pause_task",
    "resume_task",
    "block_task",
    "rework_task",
    "cancel_task",
]


ExecutionStatusActionDtoUnion = Annotated[
    StartPlanRequestDto
    | PausePlanRequestDto
    | ResumePlanRequestDto
    | BlockPlanRequestDto
    | StartStageRequestDto
    | PauseStageRequestDto
    | ResumeStageRequestDto
    | BlockStageRequestDto
    | ReworkStageRequestDto
    | CancelStageRequestDto
    | StartTaskRequestDto
    | PauseTaskRequestDto
    | ResumeTaskRequestDto
    | BlockTaskRequestDto
    | ReworkTaskRequestDto
    | CancelTaskRequestDto,
    Field(discriminator="action"),
]


class ExecutionStatusRequest(RootModel[ExecutionStatusActionDtoUnion], ArgModelBase):
    """One closed Plan/Stage/Task execution-status action without status patching."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        return cast(dict[str, object], self.root.model_dump(mode="python", exclude_unset=True))

    @property
    def action(self) -> ExecutionStatusActionName:
        return self.root.action

    @property
    def workspace_id(self) -> str:
        return self.root.workspace_id

    @property
    def request_id(self) -> str:
        return self.root.request_id

    @property
    def record_id(self) -> str:
        return self.root.record_id

    @property
    def expected_revision(self) -> int:
        return self.root.expected_revision


def execution_status_reason(dto: ExecutionStatusActionDtoUnion) -> str | None:
    """Return the reason carried by a block/rework execution-status action."""
    if isinstance(dto, BlockedExecutionStatusActionDto):
        return dto.blocked_reason
    if isinstance(dto, ReworkExecutionStatusActionDto):
        return dto.rework_reason
    return None


OutcomeValue = Literal["passed", "failed", "error", "inconclusive", "not_run"]
EvidenceKindValue = Literal[
    "assertion_report",
    "ui_observation",
    "backend_effect",
    "real_resource_access",
    "measurement",
    "manual_observation",
    "build_result",
    "artifact",
]
FailureClassValue = Literal[
    "definition_invalid",
    "binding_missing",
    "binding_changed",
    "test_driver_error",
    "observer_error",
    "environment_unavailable",
    "assertion_failed",
    "system_under_test_crashed",
    "evidence_invalid",
    "inconclusive",
]


class _CompletionActionDto(_ClosedTaggedAction):
    """Shared identity fields for one closed evidence-gated completion action."""

    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    expected_revision: StrictInt = Field(ge=1)
    result_id: StrictStr = Field(min_length=1)
    outcome: OutcomeValue
    test_evidence_ids: tuple[StrictStr, ...] = Field(min_length=1, max_length=100)
    observed_at: StrictStr = Field(min_length=1)
    summary: StrictStr | None = Field(default=None, min_length=1)
    failure_class: FailureClassValue | None = None

    @field_validator("test_evidence_ids", mode="before")
    @classmethod
    def _array_evidence(cls, value: object) -> tuple[object, ...]:
        return _closed_array(value, "test_evidence_ids")

    @field_validator("test_evidence_ids")
    @classmethod
    def _unique_evidence(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("test_evidence_ids must not contain duplicates")
        return value


class CompleteTaskRequestDto(_CompletionActionDto):
    action: Literal["complete_task"]
    task_id: StrictStr = Field(min_length=1)


class CompleteStageRequestDto(_CompletionActionDto):
    action: Literal["complete_stage"]
    stage_id: StrictStr = Field(min_length=1)


class CompletePlanRequestDto(_ClosedTaggedAction):
    """One closed plan-completion action without status patching.

    The Plan itself becomes ``completed`` (there is no PlanResult) once every
    Stage is completed with a current valid StageResult; the reply aggregates
    the union of every Stage's completion evidence.  Only the Plan identity,
    its expected revision, and the durable idempotency identity are admitted.
    """

    action: Literal["complete_plan"]
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    plan_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=1)  # the Plan's own revision


CompletionActionDto = Annotated[
    CompleteTaskRequestDto | CompleteStageRequestDto | CompletePlanRequestDto,
    Field(discriminator="action"),
]
CompletionActionName = Literal["complete_task", "complete_stage", "complete_plan"]


class CompletionRequest(RootModel[CompletionActionDto], ArgModelBase):
    """One closed evidence-gated completion action without status patching."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        return cast(dict[str, object], self.root.model_dump(mode="python", exclude_unset=True))

    @property
    def action(self) -> CompletionActionName:
        return self.root.action

    @property
    def workspace_id(self) -> str:
        return self.root.workspace_id

    @property
    def request_id(self) -> str:
        return self.root.request_id


class CancelPlanRequestDto(_ClosedTaggedAction):
    """One closed plan cancellation action.

    Cancellation runs as a two-phase CancellationAction (``prepared`` → record
    bundle → ``ready``): only the Plan identity, its expected revision, the
    expected workspace HEAD, and the durable idempotency identity are
    admitted.  No repository path, YAML, or raw mutation list is accepted at
    this boundary.
    """

    action: Literal["cancel_plan"]
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    plan_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=1)  # the Plan's own revision
    expected_head: StrictStr = Field(min_length=1)  # git HEAD preflight


CancelPlanActionDto = Annotated[CancelPlanRequestDto, Field(discriminator="action")]


class CancelPlanRequest(RootModel[CancelPlanActionDto], ArgModelBase):
    """One closed plan cancellation action through the loopback write interface."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        return cast(dict[str, object], self.root.model_dump(mode="python", exclude_unset=True))

    @property
    def action(self) -> Literal["cancel_plan"]:
        return self.root.action

    @property
    def workspace_id(self) -> str:
        return self.root.workspace_id

    @property
    def request_id(self) -> str:
        return self.root.request_id


class _ApprovalActionDto(_ClosedTaggedAction):
    """Shared identity fields for one closed local Approval action.

    An Approval is a local object under ``{state_root}/local/approvals/``, so
    the action admits only the subject identity and the §2.3 state-transition
    inputs — never a repository path, raw YAML, storage selector, or generic
    mutation list.
    """

    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    subject_type: Literal["requirement", "plan"]
    subject_id: StrictStr = Field(min_length=1)


class SetApprovalPendingDto(_ApprovalActionDto):
    action: Literal["set_approval_pending"]
    subject_commit: StrictStr | None = None


class SetApprovalStateDto(_ApprovalActionDto):
    action: Literal["set_approval_state"]
    expected_revision: StrictInt = Field(ge=0)
    state: Literal["approved", "changes_requested", "rejected", "withdrawn"]
    note: StrictStr | None = None


class ResubmitStaleApprovalDto(_ApprovalActionDto):
    action: Literal["resubmit_stale_approval"]
    expected_revision: StrictInt = Field(ge=0)


ApprovalActionDto = Annotated[
    SetApprovalPendingDto | SetApprovalStateDto | ResubmitStaleApprovalDto,
    Field(discriminator="action"),
]
ApprovalActionName = Literal[
    "set_approval_pending",
    "set_approval_state",
    "resubmit_stale_approval",
]


class ApprovalRequest(RootModel[ApprovalActionDto], ArgModelBase):
    """One closed local Approval action without status patching.

    Approval is a local object: the action writes only
    ``{state_root}/local/approvals/`` and produces no record command, v3
    journal transaction, or core-record revision.  The reply carries the
    projected Approval state, never a transaction identity.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        return cast(dict[str, object], self.root.model_dump(mode="python", exclude_unset=True))

    @property
    def action(self) -> ApprovalActionName:
        return self.root.action

    @property
    def workspace_id(self) -> str:
        return self.root.workspace_id

    @property
    def request_id(self) -> str:
        return self.root.request_id


class SteerApplyRequestDto(_ClosedTaggedAction):
    """One closed steer decision with an optional state transfer.

    Steer records are local objects under ``{state_root}/local/steers/``;
    the ``retry`` / ``skip`` decisions additionally commit one ordinary
    Plan/Stage/Task execution-status transition through the v3 journal, so
    the action admits the subject identity, the subject's expected record
    revision, and the durable idempotency identity — never a repository
    path, raw YAML, storage selector, or generic mutation list.
    """

    action: Literal["steer_apply"]
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    subject_type: Literal["plan", "stage", "task"]
    subject_id: StrictStr = Field(min_length=1)
    decision: Literal["retry", "skip", "replan", "escalate"]
    reason: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=1)  # subject record revision (transfers need it)


SteerApplyActionDto = Annotated[SteerApplyRequestDto, Field(discriminator="action")]


class SteerApplyRequest(RootModel[SteerApplyActionDto], ArgModelBase):
    """One closed steer decision without status patching.

    The steer record is a local object; ``retry`` / ``skip`` additionally
    transfer the subject through the ordinary execution-status command.  The
    reply carries the projected steer record and, when a transfer ran, the
    durable transaction identity — never a raw mutation list.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        return cast(dict[str, object], self.root.model_dump(mode="python", exclude_unset=True))

    @property
    def action(self) -> Literal["steer_apply"]:
        return self.root.action

    @property
    def workspace_id(self) -> str:
        return self.root.workspace_id

    @property
    def request_id(self) -> str:
        return self.root.request_id


class SteerClassifyRequestDto(StrictArgs):
    """Input for the read-only steer classification suggestion."""

    subject_type: Literal["plan", "stage", "task"]
    subject_id: StrictStr = Field(min_length=1)


class SteerListRequestDto(StrictArgs):
    """Input for the read-only steer history listing, optionally filtered."""

    subject_type: Literal["plan", "stage", "task"] | None = None
    subject_id: StrictStr | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _subject_id_requires_subject_type(self) -> SteerListRequestDto:
        if self.subject_id is not None and self.subject_type is None:
            raise ValueError("subject_id filter requires subject_type")
        return self


class TodoDumpFinishedRequestDto(_ClosedTaggedAction):
    """One closed local Todo finished-dump action.

    ``todo_dump_finished`` commits the branch deque's finished trajectory as
    ``task.exec_traj`` through one ordinary Task record update (the sole v3
    journal write in the Todo lifecycle).  Hard condition: the active deque
    must be empty — whatever the reason, the last todo has to be gone — and
    at least one item must be finished.  ``expected_revision`` is the Task's
    revision; the optional ``expected_head`` is reserved for a future HEAD
    preflight (unfixed point) and is not enforced.
    """

    action: Literal["todo_dump_finished"]
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    branch: StrictStr = Field(min_length=1)
    task_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=1)  # the Task's own revision
    expected_head: StrictStr | None = None  # optional; not checked by default


class TodoUndoFinishedRequestDto(_ClosedTaggedAction):
    """One closed local Todo finished-undo action.

    ``todo_undo_finished`` strips ``task.exec_traj`` through one ordinary
    Task record update (an ``unset`` of the lazy field) and unfreezes the
    branch deque: only the append right is restored — finished items stay
    frozen forever.  ``expected_revision`` is the Task's revision.
    """

    action: Literal["todo_undo_finished"]
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    branch: StrictStr = Field(min_length=1)
    task_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=1)  # the Task's own revision


TodoActionDto = Annotated[
    TodoDumpFinishedRequestDto | TodoUndoFinishedRequestDto,
    Field(discriminator="action"),
]
TodoActionName = Literal["todo_dump_finished", "todo_undo_finished"]


class TodoRequest(RootModel[TodoActionDto], ArgModelBase):
    """One closed local Todo lifecycle action without status patching.

    Todo is a local object: ``todo_dump_finished`` and ``todo_undo_finished``
    are the two lifecycle operations of the branch deque.  The dump commits
    the pure-append finished list as ``task.exec_traj`` and freezes the deque
    (``add_forbidden`` / ``op_forbidden``); the undo strips the field and
    restores the append right.  Both write through the durable journal as
    one ordinary Task record update, and the reply carries the projected
    deque state with the committed transaction identity.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        return cast(dict[str, object], self.root.model_dump(mode="python", exclude_unset=True))

    @property
    def action(self) -> TodoActionName:
        return self.root.action

    @property
    def workspace_id(self) -> str:
        return self.root.workspace_id

    @property
    def request_id(self) -> str:
        return self.root.request_id


class TodoListRequestDto(StrictArgs):
    """Input for the read-only branch deque listing (breakpoint recovery)."""

    branch: StrictStr = Field(min_length=1)


class TodoPreviewRequestDto(EmptyRequest):
    """Input for the read-only legacy Git Todo migration preview.

    Read-only and MCP-only (aligned with ``asgs_test_catalog``): the preview
    validates the v1 ``todo`` records of the committed historical snapshot
    without writing anything and never enters the core-actions editor union.
    """


class TodoImportRequestDto(StrictArgs):
    """Input for the idempotent legacy Git Todo migration import.

    Only the verified workspace identity and the durable idempotency identity
    are admitted — never a repository path, raw YAML, or generic mutation
    list.  A repeated call after a completed import replays the original
    receipt without re-enqueueing.
    """

    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)


class RecordTestEvidenceRequestDto(_ClosedTaggedAction):
    """One closed system-only TestEvidence create with service-computed digests."""

    action: Literal["record_test_evidence"]
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    evidence_id: StrictStr = Field(min_length=1)
    test_case_id: StrictStr = Field(min_length=1)
    test_binding_id: StrictStr = Field(min_length=1)
    outcome: OutcomeValue
    evidence_kind: EvidenceKindValue
    observed_at: StrictStr = Field(min_length=1)
    artifact_location: StrictStr | None = Field(default=None, min_length=1)
    artifact_digest: StrictStr | None = Field(default=None, min_length=1)
    failure_class: FailureClassValue | None = None


RecordTestEvidenceActionDto = Annotated[RecordTestEvidenceRequestDto, Field(discriminator="action")]


class RecordTestEvidenceRequest(RootModel[RecordTestEvidenceActionDto], ArgModelBase):
    """One closed system-only TestEvidence create through the loopback writer."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        return cast(dict[str, object], self.root.model_dump(mode="python", exclude_unset=True))

    @property
    def action(self) -> Literal["record_test_evidence"]:
        return self.root.action

    @property
    def workspace_id(self) -> str:
        return self.root.workspace_id

    @property
    def request_id(self) -> str:
        return self.root.request_id


class ExecuteTestBindingRequestDto(_ClosedTaggedAction):
    """One closed system-only TestBinding execution action.

    Only the binding identity, the expected binding revision (the stale check
    input), the explicit evidence id, and the observation timestamp are
    admitted.  No repository path, YAML, or raw mutation surface is accepted.
    """

    action: Literal["execute_test_binding"]
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    binding_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=1)
    evidence_id: StrictStr = Field(min_length=1)
    observed_at: StrictStr = Field(min_length=1)
    timeout_s: float = 120.0

    @field_validator("timeout_s", mode="before")
    @classmethod
    def _finite_positive_timeout(cls, value: object) -> float:
        if type(value) not in (int, float) or type(value) is bool:
            raise ValueError("timeout_s must be a finite positive number")
        number = cast(float, value)
        if not math.isfinite(number) or number <= 0:
            raise ValueError("timeout_s must be a finite positive number")
        return number


ExecuteTestBindingActionDto = Annotated[ExecuteTestBindingRequestDto, Field(discriminator="action")]


class ExecuteTestBindingRequest(RootModel[ExecuteTestBindingActionDto], ArgModelBase):
    """One closed execution action through the loopback write interface."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        return cast(dict[str, object], self.root.model_dump(mode="python", exclude_unset=True))

    @property
    def action(self) -> Literal["execute_test_binding"]:
        return self.root.action

    @property
    def workspace_id(self) -> str:
        return self.root.workspace_id

    @property
    def request_id(self) -> str:
        return self.root.request_id


class TestCatalogRequestDto(EmptyRequest):
    """Input for the read-only project test catalog listing."""

    __test__ = False  # pytest must not collect a wire DTO named like a test class


class TestFixAnalyzeRequestDto(_ClosedTaggedAction):
    """One closed TestFixer analysis action.

    Only the binding identity and the durable idempotency identity are
    admitted: the analysis reads the repository and writes one local proposal
    under ``{state_root}/local/test_fix/proposals/``, never a record.
    """

    __test__ = False  # pytest must not collect a wire DTO named like a test class

    action: Literal["test_fix_analyze"]
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    binding_id: StrictStr = Field(min_length=1)


TestFixAnalyzeActionDto = Annotated[TestFixAnalyzeRequestDto, Field(discriminator="action")]


class TestFixAnalyzeRequest(RootModel[TestFixAnalyzeActionDto], ArgModelBase):
    """One closed analysis action through the loopback write interface."""

    __test__ = False  # pytest must not collect a wire DTO named like a test class

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        return cast(dict[str, object], self.root.model_dump(mode="python", exclude_unset=True))

    @property
    def action(self) -> Literal["test_fix_analyze"]:
        return self.root.action

    @property
    def workspace_id(self) -> str:
        return self.root.workspace_id

    @property
    def request_id(self) -> str:
        return self.root.request_id


class TestFixApplyRequestDto(_ClosedTaggedAction):
    """One closed TestFixer apply action.

    Only the proposal digest (returned by ``asgs_test_fix_analyze``) and the
    product checkpoint the proposal was analyzed against are admitted.  The
    binding record is never addressed or patched directly: the apply rewrites
    exactly the mechanical modification the stored proposal carries, so a
    caller cannot fabricate a binding repair.
    """

    __test__ = False  # pytest must not collect a wire DTO named like a test class

    action: Literal["test_fix_apply"]
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    proposal_digest: StrictStr = Field(min_length=1)
    expected_checkpoint: StrictStr = Field(min_length=40, max_length=64)  # hex sha


TestFixApplyActionDto = Annotated[TestFixApplyRequestDto, Field(discriminator="action")]


class TestFixApplyRequest(RootModel[TestFixApplyActionDto], ArgModelBase):
    """One closed apply action through the loopback write interface."""

    __test__ = False  # pytest must not collect a wire DTO named like a test class

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        return cast(dict[str, object], self.root.model_dump(mode="python", exclude_unset=True))

    @property
    def action(self) -> Literal["test_fix_apply"]:
        return self.root.action

    @property
    def workspace_id(self) -> str:
        return self.root.workspace_id

    @property
    def request_id(self) -> str:
        return self.root.request_id


class ApprovalPendingListRequestDto(EmptyRequest):
    """Input for the read-only local Approval pending list listing."""


class TestCaseMigrationPreviewRequestDto(EmptyRequest):
    """Input for the read-only per-item legacy test_case migration preview."""

    __test__ = False  # pytest must not collect a wire DTO named like a test class


class MigrateTestCaseRequestDto(_ClosedTaggedAction):
    """One closed per-item legacy test_case migration action.

    Only the legacy ``test_case_id`` and durable idempotency identity are
    admitted.  No repository path, YAML, or raw ``mutations`` list is accepted
    at this boundary.
    """

    action: Literal["migrate_test_case"]
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    test_case_id: StrictStr = Field(min_length=1)


MigrateTestCaseActionDto = Annotated[MigrateTestCaseRequestDto, Field(discriminator="action")]


class MigrateTestCaseRequest(RootModel[MigrateTestCaseActionDto], ArgModelBase):
    """One closed per-item migration action through the loopback write interface."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        return cast(dict[str, object], self.root.model_dump(mode="python", exclude_unset=True))

    @property
    def action(self) -> Literal["migrate_test_case"]:
        return self.root.action

    @property
    def workspace_id(self) -> str:
        return self.root.workspace_id

    @property
    def request_id(self) -> str:
        return self.root.request_id

    @property
    def test_case_id(self) -> str:
        return self.root.test_case_id


class MigratePlanRequestDto(_ClosedTaggedAction):
    """One closed per-Plan legacy migration action.

    Only the legacy ``plan_id`` and durable idempotency identity are admitted.
    No repository path, YAML, or raw ``mutations`` list is accepted at this
    boundary.
    """

    action: Literal["migrate_plan"]
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    plan_id: StrictStr = Field(min_length=1)


MigratePlanActionDto = Annotated[MigratePlanRequestDto, Field(discriminator="action")]


class MigratePlanRequest(RootModel[MigratePlanActionDto], ArgModelBase):
    """One closed migration action through the loopback write interface."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        return cast(dict[str, object], self.root.model_dump(mode="python", exclude_unset=True))

    @property
    def action(self) -> Literal["migrate_plan"]:
        return self.root.action

    @property
    def workspace_id(self) -> str:
        return self.root.workspace_id

    @property
    def request_id(self) -> str:
        return self.root.request_id

    @property
    def plan_id(self) -> str:
        return self.root.plan_id


class _ArchitectureActionDto(_ClosedTaggedAction):
    """Shared base for one closed architecture asset action.

    Architecture actions never admit a repository path, raw YAML, storage
    selector, or generic mutation list: the caller selects only the asset
    identity and its structured document, and the backend decides the storage
    adapter (Git assets vs the local Todo adapter) from ``subject.kind``.
    """


class ArchitectureListGuidesRequestDto(_ArchitectureActionDto):
    action: Literal["list_guides"]


class ArchitectureGetGuideRequestDto(_ArchitectureActionDto):
    action: Literal["get_guide"]
    guide_id: StrictStr = Field(min_length=1)


class ArchitectureGetLinksRequestDto(_ArchitectureActionDto):
    action: Literal["get_links"]
    subject: ArchitectureSubject


class ArchitectureCreateGuideRequestDto(_ArchitectureActionDto):
    action: Literal["create_guide"]
    guide: ArchitectureGuide


class ArchitectureReplaceGuideRequestDto(_ArchitectureActionDto):
    action: Literal["replace_guide"]
    guide: ArchitectureGuide
    expected_revision: StrictInt = Field(ge=1)


class ArchitectureUpdateSectionRequestDto(_ArchitectureActionDto):
    action: Literal["update_section"]
    guide_id: StrictStr = Field(min_length=1)
    section: ArchitectureSection
    expected_revision: StrictInt = Field(ge=1)


class ArchitectureArchiveGuideRequestDto(_ArchitectureActionDto):
    action: Literal["archive_guide"]
    guide_id: StrictStr = Field(min_length=1)
    expected_revision: StrictInt = Field(ge=1)


class ArchitectureLinkMaterialRequestDto(_ArchitectureActionDto):
    action: Literal["link_material"]
    subject: ArchitectureSubject
    material: ArchitectureMaterial
    expected_revision: StrictInt | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _reject_explicit_null_expected_revision(self) -> ArchitectureLinkMaterialRequestDto:
        if "expected_revision" in self.model_fields_set and self.expected_revision is None:
            raise ValueError("expected_revision must be omitted instead of null")
        return self


class ArchitectureUnlinkMaterialRequestDto(_ArchitectureActionDto):
    action: Literal["unlink_material"]
    subject: ArchitectureSubject
    guide_id: StrictStr = Field(min_length=1)
    section_ids: tuple[StrictStr, ...] = Field(min_length=1, max_length=256)
    expected_revision: StrictInt = Field(ge=1)

    @field_validator("section_ids", mode="before")
    @classmethod
    def _array_section_ids(cls, value: object) -> tuple[object, ...]:
        return _closed_array(value, "section_ids")


ArchitectureQueryActionDto = Annotated[
    ArchitectureListGuidesRequestDto
    | ArchitectureGetGuideRequestDto
    | ArchitectureGetLinksRequestDto,
    Field(discriminator="action"),
]
ArchitectureQueryActionName = Literal["list_guides", "get_guide", "get_links"]


class ArchitectureQueryRequest(RootModel[ArchitectureQueryActionDto], ArgModelBase):
    """One closed read-only architecture asset action.

    No repository path, YAML, or storage selector is accepted: the backend
    routes ``subject.kind=Todo`` to the local adapter and every other kind to
    Git architecture assets.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        return cast(dict[str, object], self.root.model_dump(mode="python", exclude_unset=True))

    @property
    def action(self) -> ArchitectureQueryActionName:
        return self.root.action


ArchitectureMutateActionDto = Annotated[
    ArchitectureCreateGuideRequestDto
    | ArchitectureReplaceGuideRequestDto
    | ArchitectureUpdateSectionRequestDto
    | ArchitectureArchiveGuideRequestDto
    | ArchitectureLinkMaterialRequestDto
    | ArchitectureUnlinkMaterialRequestDto,
    Field(discriminator="action"),
]
ArchitectureMutateActionName = Literal[
    "create_guide",
    "replace_guide",
    "update_section",
    "archive_guide",
    "link_material",
    "unlink_material",
]


class ArchitectureMutateRequest(RootModel[ArchitectureMutateActionDto], ArgModelBase):
    """One closed architecture asset mutation without a durable journal.

    Assets are regenerable data, so no transaction identity is returned;
    when a response is uncertain the caller re-queries and retries from the
    current asset revision.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        return cast(dict[str, object], self.root.model_dump(mode="python", exclude_unset=True))

    @property
    def action(self) -> ArchitectureMutateActionName:
        return self.root.action


def _domain_value(value: object) -> object:
    """Translate neutral dataclass/Pydantic domain values without importing them."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="python")
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _domain_value(getattr(value, field.name))
            for field in dataclass_fields(value)
        }
    if isinstance(value, Mapping):
        return {key: _domain_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return tuple(_domain_value(item) for item in value)
    if isinstance(value, list):
        return [_domain_value(item) for item in value]
    return value


_ReplyT = TypeVar("_ReplyT", bound="_FrozenReply")
_CardT = TypeVar("_CardT", bound="_RecordCard")


class _FrozenReply(BaseModel):
    model_config = ConfigDict(
        arbitrary_types_allowed=True, extra="forbid", frozen=True, strict=True
    )

    @classmethod
    def from_domain(cls: type[_ReplyT], value: object) -> _ReplyT:
        return cls.model_validate(_domain_value(value))


class _RecordCard(RootModel[Mapping[str, object]]):
    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    @classmethod
    def from_domain(cls: type[_CardT], value: object) -> _CardT:
        return cls.model_validate(_domain_value(value))

    @field_validator("root")
    @classmethod
    def _freeze_card(cls, value: Mapping[str, object]) -> Mapping[str, object]:
        copied = _freeze_json(value)
        if not isinstance(copied, Mapping):  # pragma: no cover - root type enforces mapping.
            raise TypeError("record card must be an object")
        for key in ("id", "type"):
            item = copied.get(key)
            if type(item) is not str or not item:
                raise ValueError(f"record card {key} must be a non-empty string")
        parse_record_metadata(copied)
        return copied

    @model_serializer
    def _serialize(self) -> dict[str, object]:
        serialized = _json_for_wire(self.root)
        if not isinstance(
            serialized, dict
        ):  # pragma: no cover - root validation guarantees mapping.
            raise TypeError("record card must serialize to an object")
        return serialized


class CurrentRecordCard(_RecordCard):
    """Current-registry-shaped data supplied only by live read-model handlers."""


class HistoricalRecordCard(_RecordCard):
    """Registry-independent durable data which preserves removed fields."""


class StatusReply(_FrozenReply):
    project_id: UUID
    project_name: StrictStr = Field(min_length=1)
    state_root: StrictStr = Field(min_length=1)
    engine_version: StrictStr = Field(min_length=1)
    registry_revision: StrictInt = Field(ge=1)
    records: StrictInt = Field(ge=0)
    references: StrictInt = Field(ge=0)


class ArchitectureGuideSummaryReply(_FrozenReply):
    """One compact list entry for a stored guide document."""

    guide_id: StrictStr = Field(min_length=1)
    title: StrictStr = Field(min_length=1)
    summary: StrictStr | None = None
    asset_revision: StrictInt = Field(ge=1)
    source_commit: StrictStr = Field(min_length=1)


class ArchitectureListGuidesReply(_FrozenReply):
    guides: tuple[ArchitectureGuideSummaryReply, ...]

    @field_validator("guides", mode="before")
    @classmethod
    def _tuple_guides(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("guides must be an array")
        return tuple(value)


class ArchitectureGuideReply(_FrozenReply):
    """One structured guide document in the fixed wire format.

    The fixed asset format keys the document under ``schema``, so the wire
    reply dumps with the alias and omits unset optional fields exactly like
    the canonical YAML codec does.  Python-mode dumping keeps the frozen
    attributes mapping intact; ``_json_for_wire`` then copies it into plain
    JSON for the protocol channel.  The reply only ever carries this
    structured document, never a local filesystem path.
    """

    guide: ArchitectureGuide

    @model_serializer
    def _serialize_document(self) -> dict[str, object]:
        return {
            "guide": cast(
                dict[str, object],
                _json_for_wire(
                    self.guide.model_dump(
                        mode="python", by_alias=True, exclude_unset=True, warnings=False
                    )
                ),
            )
        }


class ArchitectureLinksReply(_FrozenReply):
    """One structured soft-attachment link set in the fixed wire format."""

    links: ArchitectureLinkSet

    @model_serializer
    def _serialize_document(self) -> dict[str, object]:
        return {
            "links": cast(
                dict[str, object],
                _json_for_wire(
                    self.links.model_dump(
                        mode="python", by_alias=True, exclude_unset=True, warnings=False
                    )
                ),
            )
        }


class ArchitectureGetLinksReply(_FrozenReply):
    """One subject's link set, or ``links: null`` when none is stored."""

    links: ArchitectureLinkSet | None

    @model_serializer
    def _serialize_document(self) -> dict[str, object]:
        if self.links is None:
            return {"links": None}
        return {
            "links": cast(
                dict[str, object],
                _json_for_wire(
                    self.links.model_dump(
                        mode="python", by_alias=True, exclude_unset=True, warnings=False
                    )
                ),
            )
        }


class ArchitectureArchivedReply(_FrozenReply):
    """The acknowledgement envelope for one archived guide document."""

    guide_id: StrictStr = Field(min_length=1)
    archived: Literal[True]


class QueryReply(_FrozenReply):
    records: tuple[CurrentRecordCard, ...]
    total: StrictInt = Field(ge=0)

    @field_validator("records", mode="before")
    @classmethod
    def _tuple_records(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("records must be an array")
        return tuple(value)


class NodeRecordReply(_FrozenReply):
    record_id: StrictStr = Field(min_length=1)
    record_type: StrictStr = Field(min_length=1)
    data: CurrentRecordCard


class ReferenceEdgeReply(_FrozenReply):
    source_id: StrictStr = Field(min_length=1)
    target_id: StrictStr = Field(min_length=1)
    raw_reference: StrictStr = Field(min_length=1)
    anchor: StrictStr | None = None
    field_path: StrictStr = Field(min_length=1)


class NodeReply(_FrozenReply):
    nodes: tuple[NodeRecordReply, ...]
    edges: tuple[ReferenceEdgeReply, ...]

    @field_validator("nodes", "edges", mode="before")
    @classmethod
    def _tuple_graph_collections(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("graph collections must be arrays")
        return tuple(value)


class ExploreMatchReply(_FrozenReply):
    record_id: StrictStr = Field(min_length=1)
    record_type: StrictStr = Field(min_length=1)
    score: StrictFloat = Field(gt=0)
    matched_fields: tuple[StrictStr, ...]
    card: CurrentRecordCard

    @field_validator("score")
    @classmethod
    def _finite_score(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("score must be finite")
        return value

    @field_validator("matched_fields", mode="before")
    @classmethod
    def _tuple_matched_fields(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("matched_fields must be an array")
        return tuple(value)


class ExploreReply(_FrozenReply):
    query: StrictStr
    limit: StrictInt = Field(ge=1, le=1000)
    matches: tuple[ExploreMatchReply, ...]

    @field_validator("matches", mode="before")
    @classmethod
    def _tuple_matches(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("matches must be an array")
        return tuple(value)


class WorkspaceAttachReply(_FrozenReply):
    project_id: UUID
    workspace_id: UUID
    project_name: StrictStr = Field(min_length=1)
    branch: StrictStr = Field(min_length=1)
    root: Literal["."]


class AgentDeclareReply(_FrozenReply):
    """The recorded declaration: the type, the target worktree, and the audit location.

    ``recorded_at`` is the ISO8601 UTC timestamp of the appended audit entry
    and ``path_abs`` the absolute audit file path; ``worktree_id`` names the
    bound worktree when the process is bound (None otherwise).
    """

    agent_type: Literal["explorer", "planner", "executor"]
    worktree_id: StrictStr | None = None
    recorded_at: StrictStr = Field(min_length=1)
    path_abs: StrictStr = Field(min_length=1)


class DurableRecordReply(_FrozenReply):
    record_id: StrictStr = Field(min_length=1)
    record_type: StrictStr = Field(min_length=1)
    revision: StrictInt = Field(ge=0)
    state: Literal["present", "deleted"]
    data: HistoricalRecordCard


class MutationReply(_FrozenReply):
    transaction_id: StrictStr
    transaction_hash: StrictStr
    recovered_transactions: tuple[StrictStr, ...]
    idempotent: StrictBool
    record: DurableRecordReply

    @field_validator("transaction_id")
    @classmethod
    def _valid_transaction_id(cls, value: str) -> str:
        if _MCP_TRANSACTION_ID.fullmatch(value) is None:
            raise ValueError("transaction_id must be an MCP transaction ID")
        return value

    @field_validator("transaction_hash")
    @classmethod
    def _valid_transaction_hash(cls, value: str) -> str:
        if _TRANSACTION_HASH.fullmatch(value) is None:
            raise ValueError("transaction_hash must be sha256 plus 64 lowercase hex digits")
        return value

    @field_validator("recovered_transactions", mode="before")
    @classmethod
    def _tuple_recovered(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("recovered_transactions must be an array")
        return tuple(value)


class BundleChangeReply(_FrozenReply):
    """One durable affected-record outcome from a bounded high-level action."""

    operation: Literal["create", "update", "delete"]
    record_id: StrictStr = Field(min_length=1)
    record_type: StrictStr = Field(min_length=1)
    revision: StrictInt = Field(ge=0)
    state: Literal["present", "deleted"]
    after_record: DurableRecordReply | None

    @model_validator(mode="after")
    def _consistent_change_state(self) -> BundleChangeReply:
        if self.operation == "delete":
            if self.state != "deleted" or self.after_record is not None:
                raise ValueError("delete changes require deleted state without an after record")
            return self
        if self.state != "present" or self.after_record is None:
            raise ValueError("create and update changes require a present after record")
        after = self.after_record
        if (
            after.record_id != self.record_id
            or after.record_type != self.record_type
            or after.revision != self.revision
            or after.state != "present"
        ):
            raise ValueError("change fields must match its durable after record")
        return self


class _DurableBundleReply(_FrozenReply):
    transaction_id: StrictStr
    transaction_hash: StrictStr
    recovered_transactions: tuple[StrictStr, ...]
    idempotent: StrictBool
    changes: tuple[BundleChangeReply, ...] = Field(min_length=1, max_length=64)

    @field_validator("transaction_id")
    @classmethod
    def _valid_transaction_id(cls, value: str) -> str:
        if _MCP_TRANSACTION_ID.fullmatch(value) is None:
            raise ValueError("transaction_id must be an MCP transaction ID")
        return value

    @field_validator("transaction_hash")
    @classmethod
    def _valid_transaction_hash(cls, value: str) -> str:
        if _TRANSACTION_HASH.fullmatch(value) is None:
            raise ValueError("transaction_hash must be sha256 plus 64 lowercase hex digits")
        return value

    @field_validator("recovered_transactions", "changes", mode="before")
    @classmethod
    def _tuple_collections(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("durable bundle collections must be arrays")
        return tuple(value)


class PlanDagDiagnosticEdgeReply(_FrozenReply):
    dependency_stage_id: StrictStr = Field(min_length=1)
    dependent_stage_id: StrictStr = Field(min_length=1)


class PlanDagDiagnosticReply(_FrozenReply):
    code: StrictStr = Field(min_length=1)
    reason: StrictStr = Field(min_length=1)
    plan_id: StrictStr = Field(min_length=1)
    stage_ids: tuple[StrictStr, ...]
    edge: PlanDagDiagnosticEdgeReply | None = None

    @field_validator("stage_ids", mode="before")
    @classmethod
    def _tuple_stage_ids(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("stage_ids must be an array")
        return tuple(value)


class PlanAfterStateDagReply(_FrozenReply):
    """Registry-independent diagnostic projection of the validated after-state DAG.

    Successful Plan services validate the complete final DAG before durable
    apply, so this projection is always empty for a committed response.  It
    deliberately omits graph nodes and edges: reconstructing them after a
    retry could require reopening mutable state and would not be durable reply
    evidence.
    """

    plan_id: StrictStr = Field(min_length=1)
    diagnostics: tuple[PlanDagDiagnosticReply, ...]

    @field_validator("diagnostics", mode="before")
    @classmethod
    def _tuple_diagnostics(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("diagnostics must be an array")
        return tuple(value)


class PlanBundleReply(_DurableBundleReply):
    action: PlanBundleActionName
    after_state_dag: PlanAfterStateDagReply

    @model_validator(mode="after")
    def _require_validated_after_state_projection(self) -> PlanBundleReply:
        if self.after_state_dag.diagnostics:
            raise ValueError(
                "successful Plan bundle replies require an empty DAG diagnostic projection"
            )
        return self


class DefinitionLifecycleReply(_DurableBundleReply):
    action: DefinitionLifecycleActionName


class ExecutionStatusReply(_DurableBundleReply):
    action: ExecutionStatusActionName


class CompletionReply(_DurableBundleReply):
    """Durable outcome of one closed evidence-gated completion action.

    ``evidence_ids`` is the ``plan_completion_evidence`` aggregate — the
    deduplicated union of every Stage's current-valid StageResult evidence —
    and is present only for ``complete_plan`` (the Plan itself transitions to
    ``completed``, with no PlanResult).
    """

    action: CompletionActionName
    evidence_ids: tuple[StrictStr, ...] | None = None

    @field_validator("evidence_ids", mode="before")
    @classmethod
    def _tuple_evidence_ids(cls, value: object) -> tuple[object, ...] | None:
        if value is None:
            return None
        if not isinstance(value, (list, tuple)):
            raise TypeError("evidence_ids must be an array")
        return tuple(value)

    @model_validator(mode="after")
    def _evidence_aggregate_bound_to_complete_plan(self) -> CompletionReply:
        if self.action == "complete_plan" and self.evidence_ids is None:
            raise ValueError("complete_plan replies require the aggregated evidence_ids")
        if self.action != "complete_plan" and self.evidence_ids is not None:
            raise ValueError("only complete_plan replies carry evidence_ids")
        return self


class CancelPlanReply(_FrozenReply):
    """The durable outcome of one two-phase plan cancellation.

    The cascade bundle (1 Plan update + every incomplete Stage/Task update)
    commits through the v3 journal (``transaction_id``), while the
    CancellationAction itself lives in the local area; the reply carries the
    action status and the cancelled-member count, never the raw bundle.
    """

    action: Literal["cancel_plan"]
    transaction_id: StrictStr
    action_id: StrictStr = Field(min_length=1)
    status: Literal["prepared", "ready", "running", "cleanup_pending", "completed", "failed"]
    cancelled_count: StrictInt = Field(ge=1)
    idempotent: StrictBool

    @field_validator("transaction_id")
    @classmethod
    def _valid_transaction_id(cls, value: str) -> str:
        if _MCP_TRANSACTION_ID.fullmatch(value) is None:
            raise ValueError("transaction_id must be an MCP transaction ID")
        return value


class ApprovalReply(_FrozenReply):
    """One current local Approval projection.

    ``stale`` is computed by comparing the current subject digest with the
    stored ``subject_digest``; it is never persisted.  The reply deliberately
    carries no transaction identity: the Approval object is written outside
    the durable journal.
    """

    id: StrictStr = Field(min_length=1)
    subject_type: Literal["requirement", "plan"]
    subject_id: StrictStr = Field(min_length=1)
    subject_digest: StrictStr = Field(min_length=1)
    state: Literal["pending", "approved", "changes_requested", "rejected", "withdrawn"]
    revision: StrictInt = Field(ge=0)
    stale: StrictBool
    note: StrictStr | None = None


class ApprovalPendingListReply(_FrozenReply):
    """Every current local Approval view in stable subject order."""

    approvals: tuple[ApprovalReply, ...]

    @field_validator("approvals", mode="before")
    @classmethod
    def _tuple_approvals(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("approvals must be an array")
        return tuple(value)


class TodoActionReply(_FrozenReply):
    """One local Todo lifecycle outcome.

    Both lifecycle operations commit one ordinary Task record update through
    the durable journal, so the reply always carries the transaction
    identity.  ``finished_count`` is present only for a dump; an undo omits
    it.
    """

    action: TodoActionName
    branch: StrictStr = Field(min_length=1)
    dump_state: Literal["none", "dumped"]
    add_forbidden: bool
    op_forbidden: bool
    deque_revision: StrictInt = Field(ge=1)
    transaction_id: StrictStr | None = None
    finished_count: StrictInt | None = Field(default=None, ge=0)

    @field_validator("transaction_id")
    @classmethod
    def _valid_transaction_id(cls, value: str | None) -> str | None:
        if value is not None and _MCP_TRANSACTION_ID.fullmatch(value) is None:
            raise ValueError("transaction_id must be an MCP transaction ID")
        return value

    @model_serializer
    def _omit_missing_fields(self) -> dict[str, object]:
        serialized = {name: getattr(self, name) for name in type(self).model_fields}
        if serialized.get("transaction_id") is None:
            serialized.pop("transaction_id")
        if serialized.get("finished_count") is None:
            serialized.pop("finished_count")
        return serialized


class TodoListReply(_FrozenReply):
    """One branch deque view (breakpoint recovery and pre-merge checks).

    ``todos`` is the deque's active summary in deque order and ``finished``
    the pure-append trajectory list in finish order; ``add_forbidden`` /
    ``op_forbidden`` describe the gate flags and ``dump_state`` /
    ``dumped_task_id`` the dump mark.  The reply never carries a local
    filesystem path.
    """

    branch: StrictStr = Field(min_length=1)
    owner_branch: StrictStr | None = None
    add_forbidden: bool
    op_forbidden: bool
    dump_state: Literal["none", "dumped"]
    dumped_task_id: StrictStr | None = None
    deque_revision: StrictInt = Field(ge=1)
    todos: tuple[Mapping[str, object], ...]
    finished: tuple[Mapping[str, object], ...]

    @field_validator("todos", mode="before")
    @classmethod
    def _tuple_todos(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("todos must be an array")
        return tuple(value)

    @field_validator("finished", mode="before")
    @classmethod
    def _tuple_finished(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("finished must be an array")
        return tuple(value)


class TodoMigrationItemReply(_FrozenReply):
    """One validated legacy todo record mapped onto a local Todo item."""

    id: StrictStr = Field(min_length=1)
    summary: StrictStr = Field(min_length=1)
    status: StrictStr = Field(min_length=1)
    priority: StrictStr = Field(min_length=1)
    module_id: StrictStr | None = None
    order_index: StrictInt = Field(ge=0)


class TodoValidationFailureReply(_FrozenReply):
    """One legacy todo record that could not be mapped to a local Todo."""

    id: StrictStr = Field(min_length=1)
    reason: StrictStr = Field(min_length=1)
    detail: StrictStr = Field(min_length=1)


class TodoPreviewReply(_FrozenReply):
    """The no-write result of previewing the legacy Git Todo migration."""

    total: StrictInt = Field(ge=0)
    importable: tuple[TodoMigrationItemReply, ...]
    rejected: tuple[TodoValidationFailureReply, ...]

    @field_validator("importable", "rejected", mode="before")
    @classmethod
    def _tuple_collections(cls, value: object, info: ValidationInfo) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError(f"{info.field_name} must be an array")
        return tuple(value)


class TodoImportReply(_FrozenReply):
    """The idempotent receipt of importing legacy Git todos into the local deque.

    ``already_imported`` distinguishes the first pass from an exact replay of
    the persisted original receipt.
    """

    request_id: StrictStr = Field(min_length=1, max_length=128)
    workspace_id: StrictStr = Field(min_length=1)
    total: StrictInt = Field(ge=0)
    imported: tuple[TodoMigrationItemReply, ...]
    rejected: tuple[TodoValidationFailureReply, ...]
    already_imported: StrictBool

    @field_validator("imported", "rejected", mode="before")
    @classmethod
    def _tuple_collections(cls, value: object, info: ValidationInfo) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError(f"{info.field_name} must be an array")
        return tuple(value)


class RecordTestEvidenceReply(_DurableBundleReply):
    action: Literal["record_test_evidence"]


class ExecuteTestBindingReply(_DurableBundleReply):
    """Durable execution outcome with the attested run summary.

    ``run_id`` is the deterministic transaction identity of the run and
    ``outcome`` / ``failure_class`` / ``evidence_id`` describe the one
    committed TestEvidence (read back from the durable after record).
    """

    action: Literal["execute_test_binding"]
    run_id: StrictStr = Field(min_length=1)
    evidence_id: StrictStr = Field(min_length=1)
    outcome: OutcomeValue
    failure_class: FailureClassValue | None = None


class TestFixModificationReply(_FrozenReply):
    """One proposal modification (mechanical or candidate) in a fixed shape."""

    kind: StrictStr = Field(min_length=1)
    auto_applicable: StrictBool
    binding_delta: Mapping[str, object]
    detail: StrictStr = Field(min_length=1)


class TestFixStepFindingReply(_FrozenReply):
    """One of the eight fixed step findings, with its modification when any."""

    step: StrictInt = Field(ge=1, le=8)
    kind: Literal["mechanical", "candidate", "miss"]
    modification: TestFixModificationReply | None = None
    detail: StrictStr = Field(min_length=1)


class TestFixHistoryScopeReply(_FrozenReply):
    """The five repository-scope booleans of the analysis."""

    shallow: StrictBool
    sparse: StrictBool
    submodules_uninitialized: StrictBool
    lfs_objects_missing: StrictBool
    remote_refs_present: StrictBool


class TestFixAnalyzeReply(_FrozenReply):
    """The analysis outcome with the proposal identity and its eight bound values.

    ``proposal_digest`` is the proposal document digest the apply endpoint
    consumes; ``proposal_id`` derives from the workspace and request identity.
    A resolved (already executable) binding still records its no-op analysis
    so repeated request ids replay deterministically.
    """

    __test__ = False  # pytest must not collect a wire DTO named like a test class

    action: Literal["test_fix_analyze"]
    proposal_id: StrictStr = Field(min_length=1)
    proposal_digest: StrictStr = Field(min_length=1)
    binding_id: StrictStr = Field(min_length=1)
    binding_revision: StrictInt = Field(ge=1)
    resolved: StrictBool
    classification: StrictStr | None = None
    modifications: tuple[TestFixModificationReply, ...]
    source_commit: StrictStr = Field(min_length=1)
    index_tree_or_digest: StrictStr = Field(min_length=1)
    worktree_fingerprint: StrictStr = Field(min_length=1)
    catalog_adapter_id: StrictStr | None = None
    catalog_adapter_version: StrictStr | None = None
    catalog_digest: StrictStr = Field(min_length=1)
    history_scope: TestFixHistoryScopeReply
    step_findings: tuple[TestFixStepFindingReply, ...]

    @field_validator("modifications", "step_findings", mode="before")
    @classmethod
    def _tuple_findings(cls, value: object, info: ValidationInfo) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError(f"{info.field_name} must be an array")
        return tuple(value)


class TestFixApplyReply(_DurableBundleReply):
    """Durable apply outcome with the repaired binding identity.

    ``binding_revision`` is the new TestBinding revision after the mechanical
    rewrite and ``classification`` the proposal classification (None when the
    proposal carried a mechanical fix).
    """

    __test__ = False  # pytest must not collect a wire DTO named like a test class

    action: Literal["test_fix_apply"]
    binding_id: StrictStr = Field(min_length=1)
    binding_revision: StrictInt = Field(ge=1)
    classification: StrictStr | None = None


class TestCatalogBindingReply(_FrozenReply):
    """One read-only ResolvedBinding projection with its catalog digest."""

    binding_id: StrictStr = Field(min_length=1)
    test_case_id: StrictStr = Field(min_length=1)
    test_method: StrictStr = Field(min_length=1)
    runner_id: StrictStr | None = None
    paths: tuple[StrictStr, ...]
    missing_paths: tuple[StrictStr, ...]
    selector: StrictStr | None = None
    native_test_id: StrictStr | None = None
    build_command_id: StrictStr | None = None
    evidence_kinds: tuple[StrictStr, ...]
    executable: StrictBool
    reason: StrictStr | None = None
    digest: StrictStr = Field(min_length=1)


class TestCatalogReply(_FrozenReply):
    bindings: tuple[TestCatalogBindingReply, ...]

    @field_validator("bindings", mode="before")
    @classmethod
    def _tuple_bindings(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("bindings must be an array")
        return tuple(value)


class TestCaseMigrationPreviewItemReply(_FrozenReply):
    """One read-only per-item verdict for a legacy lowercase test_case record."""

    legacy_id: StrictStr = Field(min_length=1)
    level: StrictStr | None = None
    verdict: Literal["module", "journey", "ambiguous"]
    core_type: StrictStr | None = None
    definition_status: StrictStr | None = None
    projected_fields: Mapping[str, object] | None = None
    invalid_fields: tuple[StrictStr, ...]
    reason: StrictStr | None = None


class TestCaseMigrationPreviewReply(_FrozenReply):
    items: tuple[TestCaseMigrationPreviewItemReply, ...]
    all_convertible: StrictBool

    @field_validator("items", mode="before")
    @classmethod
    def _tuple_items(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("items must be an array")
        return tuple(value)


class MigrateTestCaseReply(_FrozenReply):
    """The durable outcome of one converted (or exactly replayed) test_case."""

    action: Literal["migrate_test_case"]
    transaction_id: StrictStr
    transaction_hash: StrictStr
    idempotent: StrictBool
    test_case_id: StrictStr = Field(min_length=1)
    core_type: StrictStr = Field(min_length=1)
    repo_path: StrictStr = Field(min_length=1)
    changes: tuple[BundleChangeReply, ...] = Field(min_length=1, max_length=64)

    @field_validator("transaction_id")
    @classmethod
    def _valid_transaction_id(cls, value: str) -> str:
        if _MCP_TRANSACTION_ID.fullmatch(value) is None:
            raise ValueError("transaction_id must be an MCP transaction ID")
        return value

    @field_validator("transaction_hash")
    @classmethod
    def _valid_transaction_hash(cls, value: str) -> str:
        if _TRANSACTION_HASH.fullmatch(value) is None:
            raise ValueError("transaction_hash must be sha256 plus 64 lowercase hex digits")
        return value

    @field_validator("changes", mode="before")
    @classmethod
    def _tuple_changes(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("changes must be an array")
        return tuple(value)


class MigratePlanReply(_DurableBundleReply):
    action: Literal["migrate_plan"]


class RecoveryReply(_FrozenReply):
    committed_transactions: tuple[StrictStr, ...]
    cleaned_transactions: tuple[StrictStr, ...]
    quarantined_transactions: tuple[StrictStr, ...]

    @field_validator(
        "committed_transactions", "cleaned_transactions", "quarantined_transactions", mode="before"
    )
    @classmethod
    def _tuple_transactions(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("transaction collections must be arrays")
        return tuple(value)


class SteerRecordReply(_FrozenReply):
    """One stored LocalSteer projection (never a repository path or raw YAML)."""

    id: StrictStr = Field(min_length=1)
    subject_type: Literal["plan", "stage", "task"]
    subject_id: StrictStr = Field(min_length=1)
    prior_state: Literal["blocked", "rework_required"]
    decision: Literal["retry", "skip", "replan", "escalate"]
    reason: StrictStr = Field(min_length=1)
    sequence: StrictInt = Field(ge=1)
    created_at: StrictStr = Field(min_length=1)


class SteerTransferReply(_FrozenReply):
    """The durable outcome of one steer transfer.

    ``cleared_reason`` names the reason field the transfer cleared
    (``blocked_reason`` / ``rework_reason``), and ``idempotent``
    distinguishes a first transfer from an exact request-id replay.
    """

    transaction_id: StrictStr
    after_status: StrictStr = Field(min_length=1)
    cleared_reason: StrictStr | None = None
    idempotent: StrictBool

    @field_validator("transaction_id")
    @classmethod
    def _valid_transaction_id(cls, value: str) -> str:
        if _MCP_TRANSACTION_ID.fullmatch(value) is None:
            raise ValueError("transaction_id must be an MCP transaction ID")
        return value


class SteerReply(_FrozenReply):
    """One recorded steer decision with its optional transfer outcome.

    ``replan`` / ``escalate`` record decisions only, so ``transfer`` is
    absent; ``retry`` / ``skip`` commit one execution-status transaction and
    carry its durable identity.
    """

    action: Literal["steer_apply"]
    steer: SteerRecordReply
    transfer: SteerTransferReply | None = None

    @model_serializer
    def _omit_missing_transfer(self) -> dict[str, object]:
        serialized = {name: getattr(self, name) for name in type(self).model_fields}
        if serialized.get("transfer") is None:
            serialized.pop("transfer")
        return serialized


class SteerSuggestionReply(_FrozenReply):
    """The deterministic classification for one stuck subject (read-only)."""

    subject_type: Literal["plan", "stage", "task"]
    subject_id: StrictStr = Field(min_length=1)
    current_state: Literal["blocked", "rework_required"]
    reason_present: StrictBool
    retry_count: StrictInt = Field(ge=0)
    suggested_decision: Literal["retry", "skip", "replan", "escalate"] | None = None
    available_decisions: tuple[Literal["retry", "skip", "replan", "escalate"], ...]
    basis: tuple[StrictStr, ...]

    @field_validator("available_decisions", "basis", mode="before")
    @classmethod
    def _tuple_collections(cls, value: object, info: ValidationInfo) -> tuple[object, ...]:
        field_name = info.field_name
        if field_name is None:  # pragma: no cover - Pydantic always names field validators.
            raise TypeError("tuple validator requires a field name")
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
            raise TypeError(f"{field_name} must be an array")
        return tuple(value)

    @model_validator(mode="after")
    def _suggested_within_available(self) -> SteerSuggestionReply:
        if (
            self.suggested_decision is not None
            and self.suggested_decision not in self.available_decisions
        ):
            raise ValueError("suggested_decision must be one of the available decisions")
        return self


class SteerListReply(_FrozenReply):
    """Every recorded steer decision in stable subject order."""

    steers: tuple[SteerRecordReply, ...]

    @field_validator("steers", mode="before")
    @classmethod
    def _tuple_steers(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("steers must be an array")
        return tuple(value)


class PlanReadyFrontierRequest(StrictArgs):
    """Input for the read-only ready frontier of one Plan.

    ``mode`` selects the frontier rule set; today both modes compute the
    ordinary frontier, and the extreme eligibility rules land with the
    extreme capability.  The request carries no write authority.
    """

    plan_id: StrictStr = Field(min_length=1)
    mode: Literal["normal", "extreme"] = "normal"


class PlanReadyFrontierStageReply(_FrozenReply):
    """One PlanStage's readiness projection under the §2.3 ① frontier rules."""

    stage_id: StrictStr = Field(min_length=1)
    dependency_ready: StrictBool
    entry_ready: StrictBool  # dependency_ready ∧ entry_conditions == []
    blocked_dependency_ids: tuple[StrictStr, ...]
    reason: Literal[
        "ready",
        "entry_conditions_pending",
        "blocked_by_results",
        "status_not_activatable",
        "plan_not_active",
        "invalid_graph",
    ]

    @field_validator("blocked_dependency_ids", mode="before")
    @classmethod
    def _tuple_blocked_dependency_ids(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("blocked_dependency_ids must be an array")
        return tuple(value)


class PlanReadyFrontierReply(_FrozenReply):
    """The ready frontier of one Plan projected from the committed snapshot.

    Read-only: the handler computes it from the committed snapshot with no
    workspace lock, no journal write, and no local revision change.
    ``dependency_ready_stage_ids`` and ``ready_stage_ids`` are two separate
    sets: a Stage with non-empty ``entry_conditions`` stays dependency-ready
    only, because the machine cannot evaluate those conditions.  An invalid
    graph (cycle / self reference / cross-Plan / duplicate dependency) is
    diagnosable but not executable: both lists are empty and the Plan's
    diagnostics pass through unchanged.  ``extreme_parallel_enabled`` mirrors
    the project manifest capability; an extreme request against a manifest
    without it returns ``false`` instead of an error — the command surface
    gates extreme execution.
    """

    plan_id: StrictStr = Field(min_length=1)
    mode: Literal["normal", "extreme"]
    extreme_parallel_enabled: StrictBool
    plan_execution_status: StrictStr | None = None
    dependency_ready_stage_ids: tuple[StrictStr, ...]
    ready_stage_ids: tuple[StrictStr, ...]
    stages: tuple[PlanReadyFrontierStageReply, ...]
    graph_valid: StrictBool
    diagnostics: tuple[PlanDagDiagnosticReply, ...]

    @field_validator(
        "dependency_ready_stage_ids",
        "ready_stage_ids",
        "stages",
        "diagnostics",
        mode="before",
    )
    @classmethod
    def _tuple_collections(cls, value: object, info: ValidationInfo) -> tuple[object, ...]:
        field_name = info.field_name
        if field_name is None:  # pragma: no cover - Pydantic always names field validators.
            raise TypeError("tuple validator requires a field name")
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
            raise TypeError(f"{field_name} must be an array")
        return tuple(value)


class StartFrontierRequest(StrictArgs):
    """One closed whole-frontier activation of an active Plan.

    The action accepts only the Plan identity, the parallel-execution
    concurrency, and the durable idempotency identity.  The frontier itself
    is recomputed under the workspace write lock (plan active, cancellation
    fence, graph validity) and the binding set is derived from committed
    records — never from caller input.
    """

    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    plan_id: StrictStr = Field(min_length=1)
    concurrency: StrictInt = Field(default=4, ge=1, le=64)


class StartFrontierBindingResultReply(_FrozenReply):
    """One dispatched TestBinding's attested evidence outcome during a frontier run."""

    stage_id: StrictStr = Field(min_length=1)
    binding_id: StrictStr = Field(min_length=1)
    evidence_id: StrictStr = Field(min_length=1)
    outcome: StrictStr = Field(min_length=1)
    failure_class: StrictStr | None = None


class StartFrontierReply(_FrozenReply):
    """The durable outcome of one whole-frontier activation.

    The single v3 bundle — one ``planned → active`` update per ready stage —
    commits atomically with one ``transaction_id``; the binding runs land
    outside the lock through the stdlib executor.  ``empty_frontier`` is a
    successful no-op result (nothing was activated, so there is no
    transaction hash); ``errors`` lists executor-level dispatch failures
    without inventing record state.
    """

    transaction_id: StrictStr
    transaction_hash: StrictStr | None = None
    idempotent: StrictBool
    activated_stage_ids: tuple[StrictStr, ...]
    binding_results: tuple[StartFrontierBindingResultReply, ...]
    empty_frontier: StrictBool
    errors: tuple[StrictStr, ...]

    @field_validator("transaction_id")
    @classmethod
    def _valid_transaction_id(cls, value: str) -> str:
        if _MCP_TRANSACTION_ID.fullmatch(value) is None:
            raise ValueError("transaction_id must be an MCP transaction ID")
        return value

    @field_validator(
        "activated_stage_ids",
        "binding_results",
        "errors",
        mode="before",
    )
    @classmethod
    def _tuple_collections(cls, value: object, info: ValidationInfo) -> tuple[object, ...]:
        field_name = info.field_name
        if field_name is None:  # pragma: no cover - Pydantic always names field validators.
            raise TypeError("tuple validator requires a field name")
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
            raise TypeError(f"{field_name} must be an array")
        return tuple(value)

    @model_validator(mode="after")
    def _empty_frontier_bound_to_no_transaction_hash(self) -> StartFrontierReply:
        if self.empty_frontier and self.transaction_hash is not None:
            raise ValueError("empty-frontier replies carry no transaction hash")
        if not self.empty_frontier and self.transaction_hash is None:
            raise ValueError("activation replies require the committed transaction hash")
        return self


class ExtremePrepareRequestDto(_ClosedTaggedAction):
    """One closed extreme analysis action (design §11).

    ``extreme_prepare`` analyzes one Plan's direct dependency edges under the
    per-node extreme rules (``speculative_start_forbidden`` Stages never
    become mock proposals) and persists one preparation per Plan.  Only the
    Plan identity and the concurrency bound are admitted — never a
    repository path, raw YAML, storage selector, or generic mutation list.
    """

    action: Literal["extreme_prepare"]
    plan_id: StrictStr = Field(min_length=1)
    max_concurrent_agents: StrictInt = Field(default=4, ge=1, le=64)


class ExtremeAddMockRequestDto(_ClosedTaggedAction):
    """One closed mock-binding action.

    ``extreme_add_mock`` binds one content-addressed mock artifact to one
    exact ``(consumer_stage_id, dependency_stage_id)`` mock gap of a
    preparation.  ``payload`` is the artifact's JSON-compatible content (the
    digest is computed over its canonical YAML); ``contract_digest`` is
    recorded but not yet verified.
    """

    action: Literal["extreme_add_mock"]
    preparation_id: StrictStr = Field(min_length=1)
    consumer_stage_id: StrictStr = Field(min_length=1)
    dependency_stage_id: StrictStr = Field(min_length=1)
    payload: Mapping[str, object]
    contract_digest: StrictStr | None = Field(default=None, min_length=1)


class ExtremeStartRequestDto(_ClosedTaggedAction):
    """One closed extreme activation of an active Plan on frozen inputs.

    Only the Plan and preparation identities, the expected preparation
    revision (the CAS input), the parallel-execution concurrency, and the
    durable idempotency identity are admitted — never a repository path,
    raw YAML, or generic mutation list.  The claim set and the frozen
    dependency inputs are recomputed under the workspace write lock, never
    taken from caller input.
    """

    action: Literal["extreme_start"]
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    plan_id: StrictStr = Field(min_length=1)
    preparation_id: StrictStr = Field(min_length=1)
    expected_preparation_revision: StrictInt = Field(ge=0)
    concurrency: StrictInt = Field(default=4, ge=1, le=64)


ExtremeActionDto = Annotated[
    ExtremePrepareRequestDto | ExtremeAddMockRequestDto | ExtremeStartRequestDto,
    Field(discriminator="action"),
]
ExtremeActionName = Literal["extreme_prepare", "extreme_add_mock", "extreme_start"]


class ExtremeRequest(RootModel[ExtremeActionDto], ArgModelBase):
    """One closed extreme scheduling action without status patching.

    Extreme objects are local: ``extreme_prepare`` and ``extreme_add_mock``
    write only ``{state_root}/local/extreme/`` and produce no record command,
    v3 journal transaction, or core-record revision; ``extreme_start`` is the
    sole exception — it activates every claimed Stage through the durable
    journal with dependency inputs frozen at activation.  The reply carries
    the projected preparation state, with the transaction identity and the
    frozen worker assignments only for a successful start.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)

    def model_dump_one_level(self) -> dict[str, object]:
        return cast(dict[str, object], self.root.model_dump(mode="python", exclude_unset=True))

    @property
    def action(self) -> ExtremeActionName:
        return self.root.action


class ExtremeInspectRequest(StrictArgs):
    """Input for the read-only per-stage extreme gap classification.

    The request carries no write authority: ``extreme_inspect`` reads the
    Plan's preparation and classifies every Stage against the committed
    snapshot without a workspace lock, a journal write, or a local revision
    change.
    """

    plan_id: StrictStr = Field(min_length=1)


class ExtremeDependencyInputReply(_FrozenReply):
    """One direct-dependency binding frozen at extreme activation (§2.3 ⑤).

    ``source=result`` carries only ``result_id``; ``source=mock`` always
    carries ``mock_digest`` with an optional ``contract_digest``.  The stage
    form is the only shape this phase emits — the task discriminator belongs
    to a later Task-level slice, and the shape mirrors the domain
    ``DependencyInput`` purity so the reply and the recorded StageResult
    cannot diverge.
    """

    dependency_stage_id: StrictStr = Field(min_length=1)
    source: Literal["result", "mock"]
    result_id: StrictStr | None = Field(default=None, min_length=1)
    mock_digest: StrictStr | None = Field(default=None, min_length=1)
    contract_digest: StrictStr | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _source_binds_only_its_own_fields(self) -> ExtremeDependencyInputReply:
        if self.source == "result":
            if self.result_id is None:
                raise ValueError("a result input must carry a result_id")
            if self.mock_digest is not None or self.contract_digest is not None:
                raise ValueError("a result input never carries mock fields")
        else:
            if self.mock_digest is None:
                raise ValueError("a mock input must carry a mock_digest")
            if self.result_id is not None:
                raise ValueError("a mock input never carries a result_id")
        return self

    @model_serializer
    def _omit_absent_fields(self) -> dict[str, object]:
        serialized = {name: getattr(self, name) for name in type(self).model_fields}
        for name in ("result_id", "mock_digest", "contract_digest"):
            if serialized.get(name) is None:
                serialized.pop(name)
        return serialized


class ExtremeWorkerAssignmentReply(_FrozenReply):
    """One claimed Stage's frozen dependency inputs of one extreme start.

    ``dependency_inputs`` carries every direct dependency exactly once in
    graph-stable order and never changes while the worker runs (frozen at
    activation, no hot-swap); a later StageResult of the Stage records the
    same items item-for-item.
    """

    consumer_stage_id: StrictStr = Field(min_length=1)
    status_before: StrictStr = Field(min_length=1)
    dependency_inputs: tuple[ExtremeDependencyInputReply, ...]

    @field_validator("dependency_inputs", mode="before")
    @classmethod
    def _tuple_dependency_inputs(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("dependency_inputs must be an array")
        return tuple(value)


class ExtremeReply(_FrozenReply):
    """One closed extreme scheduling outcome.

    ``extreme_prepare`` and ``extreme_add_mock`` return the projected
    preparation (revision, status, bound mock digests) with no transaction
    identity; ``extreme_start`` additionally returns the committed
    transaction identity, the activated stage set, and the frozen worker
    assignments — every claimed Stage's dependency inputs, identical to what
    its later StageResult will record.  ``empty_frontier`` is a successful
    no-op (nothing was claimed, so no transaction hash).
    """

    action: ExtremeActionName
    preparation_id: StrictStr = Field(min_length=1)
    revision: StrictInt = Field(ge=0)
    status: Literal[
        "analyzing",
        "repair_needed",
        "ready",
        "starting",
        "running",
        "completed",
        "invalidated",
        "discarded",
    ]
    mock_digests: tuple[StrictStr, ...]
    worker_assignments: tuple[ExtremeWorkerAssignmentReply, ...] = ()
    transaction_id: StrictStr | None = None
    transaction_hash: StrictStr | None = None
    idempotent: StrictBool | None = None
    start_action_id: StrictStr | None = None
    activated_stage_ids: tuple[StrictStr, ...] | None = None
    empty_frontier: StrictBool | None = None
    errors: tuple[StrictStr, ...] | None = None

    @field_validator("transaction_id")
    @classmethod
    def _valid_transaction_id(cls, value: str | None) -> str | None:
        if value is not None and _MCP_TRANSACTION_ID.fullmatch(value) is None:
            raise ValueError("transaction_id must be an MCP transaction ID")
        return value

    @field_validator("mock_digests", "worker_assignments", mode="before")
    @classmethod
    def _tuple_collections(cls, value: object, info: ValidationInfo) -> tuple[object, ...]:
        field_name = info.field_name
        if field_name is None:  # pragma: no cover - Pydantic always names field validators.
            raise TypeError("tuple validator requires a field name")
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
            raise TypeError(f"{field_name} must be an array")
        return tuple(value)

    @field_validator("activated_stage_ids", "errors", mode="before")
    @classmethod
    def _optional_tuple_collections(
        cls, value: object, info: ValidationInfo
    ) -> tuple[object, ...] | None:
        if value is None:
            return None
        field_name = info.field_name
        if field_name is None:  # pragma: no cover - Pydantic always names field validators.
            raise TypeError("tuple validator requires a field name")
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
            raise TypeError(f"{field_name} must be an array")
        return tuple(value)

    @model_validator(mode="after")
    def _empty_frontier_bound_to_no_transaction_hash(self) -> ExtremeReply:
        if self.empty_frontier is None:
            return self
        if self.empty_frontier and self.transaction_hash is not None:
            raise ValueError("empty-frontier replies carry no transaction hash")
        if not self.empty_frontier and self.transaction_hash is None:
            raise ValueError("activation replies require the committed transaction hash")
        return self

    @model_serializer
    def _omit_absent_start_fields(self) -> dict[str, object]:
        serialized = {name: getattr(self, name) for name in type(self).model_fields}
        for name in (
            "transaction_id",
            "transaction_hash",
            "idempotent",
            "start_action_id",
            "activated_stage_ids",
            "empty_frontier",
            "errors",
        ):
            if serialized.get(name) is None:
                serialized.pop(name)
        return serialized


class ExtremeInspectIssueReply(_FrozenReply):
    """One read-side classification row of one consumer Stage (design §15.4).

    ``repairable`` names the open gap — a missing mock
    (``kind=mock_needed``, add-mock guidance) or a
    ``speculative_start_forbidden`` Stage waiting for its real direct
    dependency (``kind=waiting_for_dependency``, note "等待直接依赖").
    ``not_supported`` is reserved for real resource problems and is never
    emitted this phase (design §11).
    """

    consumer_stage_id: StrictStr = Field(min_length=1)
    dependency_stage_id: StrictStr | None = Field(default=None, min_length=1)
    classification: Literal["ready", "repairable", "warning", "not_supported"]
    kind: Literal["mock_needed", "waiting_for_dependency"] | None = None
    note: StrictStr = Field(min_length=1)


class ExtremeMockBindingReply(_FrozenReply):
    """One mock binding as exposed per consumer edge."""

    consumer_stage_id: StrictStr = Field(min_length=1)
    dependency_stage_id: StrictStr = Field(min_length=1)
    mock_digest: StrictStr = Field(min_length=1)
    contract_digest: StrictStr | None = Field(default=None, min_length=1)


class ExtremeInspectReply(_FrozenReply):
    """The read-only per-stage extreme gap classification of one Plan.

    ``extreme_parallel_enabled`` mirrors the project manifest capability: a
    manifest without the capability returns a marker reply (``false``, no
    preparation fields) instead of an error — the command surface gates
    extreme execution (design §15.1, the UI hides the extreme view on
    false).  With the capability, a Plan without a preparation returns the
    empty view; otherwise every Stage classifies ``ready`` or ``repairable``
    with its mock binding summary.
    """

    plan_id: StrictStr = Field(min_length=1)
    extreme_parallel_enabled: StrictBool
    preparation_id: StrictStr | None = Field(default=None, min_length=1)
    status: (
        Literal[
            "analyzing",
            "repair_needed",
            "ready",
            "starting",
            "running",
            "completed",
            "invalidated",
            "discarded",
        ]
        | None
    ) = None
    issues: tuple[ExtremeInspectIssueReply, ...]
    mock_bindings: tuple[ExtremeMockBindingReply, ...]

    @field_validator("issues", "mock_bindings", mode="before")
    @classmethod
    def _tuple_collections(cls, value: object, info: ValidationInfo) -> tuple[object, ...]:
        field_name = info.field_name
        if field_name is None:  # pragma: no cover - Pydantic always names field validators.
            raise TypeError("tuple validator requires a field name")
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
            raise TypeError(f"{field_name} must be an array")
        return tuple(value)


WorktreeId = str  # attached -> catalog UUID text; unattached -> wt-<sha256[:16]>


class WorktreeListRequest(EmptyRequest):
    """Input for ``asgs_worktree_list``: enumerate the configured repository."""


class WorktreeCatalogReply(_FrozenReply):
    """The attached workspace identity of one enumerated worktree, if any."""

    project_id: UUID
    workspace_id: UUID
    project_name: StrictStr = Field(min_length=1)


class WorktreeAsgsReply(_FrozenReply):
    """The working-tree manifest summary of one controlled worktree, if any.

    ``controlled`` is always true when this payload is present; uncontrolled
    worktrees carry ``asgs=None`` on the entry instead.  ``branch_mode`` is
    read from the worktree-local runtime manifest (``{state_root}/runtime.yaml``,
    canonical ``.asgs/runtime.yaml``, gitignored runtime data, never committed):
    the file readable → its value, absent/unreadable → ``None``.
    ``controlled``/``manifest_present`` are information only, not a control
    basis.
    """

    controlled: StrictBool
    manifest_present: StrictBool
    branch_mode: StrictStr | None = None
    project_id: UUID | None = None
    project_name: StrictStr | None = None
    state_root: StrictStr | None = None
    engine_version: StrictStr | None = None


class WorktreeEntryReply(_FrozenReply):
    """One enumerated worktree: porcelain status flags plus enrichment.

    ``catalog`` is the attached workspace (by resolved root, never created
    here) and ``asgs`` the working-tree manifest summary of controlled
    worktrees.  A failed porcelain block yields ``error`` while the rest of
    the list stays intact (per-item isolation, never a whole-list failure).
    """

    id: WorktreeId | None = None
    path_abs: StrictStr
    path_rel: StrictStr | None = None  # relative to the main worktree root; cross-drive -> None
    branch: StrictStr | None = None  # detached -> None; unborn -> None
    head_commit_id: StrictStr | None = None  # unborn/unreadable -> None
    detached: StrictBool
    unborn: StrictBool
    locked: StrictBool
    locked_reason: StrictStr | None = None
    prunable: StrictBool
    prunable_reason: StrictStr | None = None
    catalog: WorktreeCatalogReply | None = None
    asgs: WorktreeAsgsReply | None = None
    error: StrictStr | None = None


class WorktreeListReply(_FrozenReply):
    """Every worktree of the configured repository with its status flags."""

    main_worktree_id: WorktreeId
    worktrees: tuple[WorktreeEntryReply, ...]

    @field_validator("worktrees", mode="before")
    @classmethod
    def _tuple_worktrees(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("worktrees must be an array")
        return tuple(value)


class WorktreeQueryRequestDto(StrictArgs):
    """Input for ``asgs_worktree_query``: one whitelisted worktree id + resource.

    ``worktree_id`` accepts only enumerated id shapes (canonical UUID text or
    the ``wt-`` derived form); there is no client path surface.  ``None``
    addresses the bound worktree of the process, when one exists.
    """

    worktree_id: StrictStr | None = Field(default=None, min_length=1)
    resource: Literal[
        "architecture",
        "plans",
        "stages",
        "tasks",
        "test_cases",
        "todo",
        "agents_md",
    ]

    @field_validator("worktree_id")
    @classmethod
    def _require_enumerated_id_shape(cls, value: str | None) -> str | None:
        if value is None or _WORKTREE_DERIVED_ID.fullmatch(value) is not None:
            return value
        return canonical_uuid_text(value)


class WorktreeQueryReply(_FrozenReply):
    """One whitelisted resource of one worktree's committed snapshot.

    The reply always carries the captured commit facts (``commit_id`` and
    ``branch``, None only when HEAD itself is unavailable) and the per-block
    read errors; resources are projected item-level, never in a workspace
    meta envelope (unattached worktrees have no workspace_id).
    """

    worktree_id: WorktreeId
    path_abs: StrictStr
    commit_id: StrictStr | None = None
    branch: StrictStr | None = None
    resource: StrictStr
    payload: dict[str, object]
    errors: tuple[dict[str, object], ...] = ()

    @field_validator("errors", mode="before")
    @classmethod
    def _tuple_errors(cls, value: object) -> tuple[object, ...]:
        if not isinstance(value, (list, tuple)):
            raise TypeError("errors must be an array")
        return tuple(value)


class FileOpenRequestDto(ArgModelBase):
    """One closed file gateway open action.

    ``file_open`` validates the repository-relative path against the file
    gateway's member set and returns an opaque handle token for subsequent
    read/write/close operations.  ``mode="write"`` creates the file with
    O_CREAT (parent directories are never created) and truncates it
    immediately at open — the destructive, non-idempotent semantics the tool
    annotation warns about.  ``rel_path`` is validated in the handler (not by
    a pydantic validator) so invalid paths surface as the
    ``INVALID_REPO_PATH`` domain error instead of a pydantic validation
    envelope.  The base is ``ArgModelBase`` (tool input model protocol) with
    the ``_ClosedTaggedAction`` config — closed, frozen, strict.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    action: Literal["file_open"]
    workspace_id: (
        CanonicalUuidText  # v1 required; binding default addressing follows the pwd design
    )
    request_id: StrictStr = Field(min_length=1, max_length=128)
    rel_path: StrictStr  # repository-relative path; handler-level normalize (plan section 3.4)
    mode: Literal["read", "write"]  # write: O_CREAT creates, open truncates, parents never created


class FileReadRequestDto(ArgModelBase):
    """One closed file gateway read action through an open read handle.

    ``limit`` bounds a single read to the 8 MiB experience cap; larger
    single reads are refused by the DTO itself.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    action: Literal["file_read"]
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    handle_id: StrictStr
    limit: StrictInt = Field(
        ge=1, le=8388608
    )  # single-read cap (experience value, spec section 8.6)


class FileWriteRequestDto(ArgModelBase):
    """One closed file gateway write action through an open write handle.

    The payload is strict UTF-8 text; binary content awaits the v1.1 base64
    channel.  Writes are not idempotent — last write wins and no workspace
    write lock is held (the caller may hold ``WorkspaceWriteLock`` explicitly).
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    action: Literal["file_write"]
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    handle_id: StrictStr
    content: StrictStr


class FileCloseRequestDto(ArgModelBase):
    """One closed file gateway close action: the explicit handle release."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    action: Literal["file_close"]
    workspace_id: CanonicalUuidText
    request_id: StrictStr = Field(min_length=1, max_length=128)
    handle_id: StrictStr


class FileOpenReply(_FrozenReply):
    """The successful open result: the opaque handle token and open-time size."""

    handle_id: StrictStr
    size: StrictInt


class FileReadReply(_FrozenReply):
    """One strict UTF-8 text read through an open read handle."""

    content: StrictStr


class FileWriteReply(_FrozenReply):
    """One write acknowledgement with the byte count accepted by the fd."""

    bytes_written: StrictInt


class FileCloseReply(_FrozenReply):
    """The closed empty reply of an explicit handle release."""


TOOL_ANNOTATIONS: dict[str, ToolAnnotations] = {
    "asgs_status": ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True),
    "asgs_query": ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True),
    "asgs_node": ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True),
    "asgs_explore": ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True),
    "asgs_audit_adoption": ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True
    ),
    "asgs_workspace_attach": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False
    ),
    "asgs_agent_declare": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False
    ),
    "asgs_record_create": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True
    ),
    "asgs_create_requirement": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True
    ),
    "asgs_record_update": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True
    ),
    "asgs_record_delete": ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=True
    ),
    "asgs_plan_bundle": ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=True
    ),
    "asgs_definition_lifecycle": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True
    ),
    "asgs_execution_status": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True
    ),
    "asgs_completion": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True
    ),
    "asgs_record_test_evidence": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True
    ),
    "asgs_migrate_plan": ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=True
    ),
    "asgs_test_catalog": ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True
    ),
    "asgs_execute_test_binding": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True
    ),
    "asgs_test_fix_analyze": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True
    ),
    "asgs_test_fix_apply": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True
    ),
    "asgs_test_case_migration_preview": ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True
    ),
    "asgs_migrate_test_case": ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=True
    ),
    "asgs_recover_transactions": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True
    ),
    "asgs_architecture_query": ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True
    ),
    "asgs_architecture_mutate": ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=False
    ),
    "asgs_approval": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False
    ),
    "asgs_approval_pending_list": ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True
    ),
    "asgs_cancel_plan": ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=True
    ),
    "asgs_todo": ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False),
    "asgs_todo_list": ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True
    ),
    "asgs_todo_preview": ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True
    ),
    "asgs_todo_import": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True
    ),
    "asgs_steer": ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True),
    "asgs_steer_classify": ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True
    ),
    "asgs_steer_list": ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True
    ),
    "asgs_plan_ready_frontier": ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True
    ),
    "asgs_start_frontier": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True
    ),
    "asgs_extreme": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False
    ),
    "asgs_extreme_inspect": ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True
    ),
    "asgs_worktree_list": ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True
    ),
    "asgs_worktree_query": ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True
    ),
    "asgs_file_open": ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=False
    ),
    "asgs_file_read": ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True
    ),
    "asgs_file_write": ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=False
    ),
    "asgs_file_close": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False
    ),
    "asgs_feedback_health": ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True
    ),
    "asgs_feedback_create": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False
    ),
    "asgs_feedback_list": ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True
    ),
    "asgs_feedback_get": ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True
    ),
    "asgs_feedback_triage": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False
    ),
    "asgs_feedback_resolve": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False
    ),
    "asgs_feedback_reject": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False
    ),
    "asgs_feedback_import_markdown": ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False
    ),
}

WRITE_AND_RECOVERY_TOOL_NAMES = frozenset(
    {
        "asgs_agent_declare",
        "asgs_record_create",
        "asgs_create_requirement",
        "asgs_record_update",
        "asgs_record_delete",
        "asgs_plan_bundle",
        "asgs_definition_lifecycle",
        "asgs_execution_status",
        "asgs_completion",
        "asgs_record_test_evidence",
        "asgs_migrate_plan",
        "asgs_execute_test_binding",
        "asgs_test_fix_apply",
        "asgs_migrate_test_case",
        "asgs_recover_transactions",
        "asgs_approval",
        "asgs_cancel_plan",
        "asgs_todo",
        "asgs_todo_import",
        "asgs_steer",
        "asgs_start_frontier",
        "asgs_extreme",
        "asgs_file_write",
    }
)


__all__ = [
    "AgentDeclareReply",
    "AgentDeclareRequest",
    "AppendOperationDto",
    "ApprovalActionName",
    "ApprovalPendingListReply",
    "ApprovalPendingListRequestDto",
    "ApprovalReply",
    "ApprovalRequest",
    "ArchitectureArchivedReply",
    "ArchitectureCreateGuideRequestDto",
    "ArchitectureGetGuideRequestDto",
    "ArchitectureGetLinksReply",
    "ArchitectureGetLinksRequestDto",
    "ArchitectureGuideReply",
    "ArchitectureGuideSummaryReply",
    "ArchitectureLinkMaterialRequestDto",
    "ArchitectureLinksReply",
    "ArchitectureListGuidesReply",
    "ArchitectureListGuidesRequestDto",
    "ArchitectureMutateActionDto",
    "ArchitectureMutateActionName",
    "ArchitectureMutateRequest",
    "ArchitectureQueryActionDto",
    "ArchitectureQueryActionName",
    "ArchitectureQueryRequest",
    "ArchitectureReplaceGuideRequestDto",
    "ArchitectureUnlinkMaterialRequestDto",
    "ArchitectureUpdateSectionRequestDto",
    "ArchitectureArchiveGuideRequestDto",
    "AttachRequest",
    "AuditRequest",
    "BlockedExecutionStatusActionDto",
    "BundleChangeReply",
    "CancelPlanActionDto",
    "CancelPlanReply",
    "CancelPlanRequest",
    "CancelPlanRequestDto",
    "CanonicalUuidText",
    "CompletePlanRequestDto",
    "CompleteStageRequestDto",
    "CompleteTaskRequestDto",
    "CompletionActionName",
    "CompletionReply",
    "CompletionRequest",
    "CreateRequest",
    "CreateRequirementRequest",
    "CurrentRecordCard",
    "DeleteRequest",
    "DefinitionLifecycleActionDto",
    "DefinitionLifecycleReply",
    "DefinitionLifecycleRequest",
    "DurableRecordReply",
    "EmptyRequest",
    "EvidenceKindValue",
    "ExecuteTestBindingReply",
    "ExecuteTestBindingRequest",
    "ExecuteTestBindingRequestDto",
    "ExecutionStatusActionDto",
    "ExecutionStatusReply",
    "ExecutionStatusRequest",
    "ExploreMatchReply",
    "ExploreReply",
    "ExploreRequest",
    "FileCloseReply",
    "FileCloseRequestDto",
    "FileOpenReply",
    "FileOpenRequestDto",
    "FileReadReply",
    "FileReadRequestDto",
    "FileWriteReply",
    "FileWriteRequestDto",
    "ExtremeActionDto",
    "ExtremeActionName",
    "ExtremeAddMockRequestDto",
    "ExtremeDependencyInputReply",
    "ExtremeInspectIssueReply",
    "ExtremeInspectReply",
    "ExtremeInspectRequest",
    "ExtremeMockBindingReply",
    "ExtremePrepareRequestDto",
    "ExtremeReply",
    "ExtremeRequest",
    "ExtremeStartRequestDto",
    "ExtremeWorkerAssignmentReply",
    "FailureClassValue",
    "HistoricalRecordCard",
    "JsonValue",
    "MutationReply",
    "MigratePlanReply",
    "MigratePlanRequest",
    "MigrateTestCaseReply",
    "MigrateTestCaseRequest",
    "MigrateTestCaseRequestDto",
    "NodeRecordReply",
    "NodeReply",
    "NodeRequest",
    "OutcomeValue",
    "PlanAfterStateDagReply",
    "PlanBundleReply",
    "PlanBundleRequest",
    "PlanDagDiagnosticEdgeReply",
    "PlanDagDiagnosticReply",
    "PlanReadyFrontierReply",
    "PlanReadyFrontierRequest",
    "PlanReadyFrontierStageReply",
    "QueryReply",
    "QueryRequestDto",
    "RecordOperation",
    "RecoverRequest",
    "RecordTestEvidenceReply",
    "RecordTestEvidenceRequest",
    "RecordTestEvidenceRequestDto",
    "RecoveryReply",
    "ReferenceEdgeReply",
    "RemoveOperationDto",
    "ReplaceOperationDto",
    "ResubmitStaleApprovalDto",
    "ReworkExecutionStatusActionDto",
    "SetApprovalPendingDto",
    "SetApprovalStateDto",
    "SetOperationDto",
    "StartFrontierBindingResultReply",
    "StartFrontierReply",
    "StartFrontierRequest",
    "StatusReply",
    "StatusRequest",
    "SteerApplyActionDto",
    "SteerApplyRequest",
    "SteerApplyRequestDto",
    "SteerClassifyRequestDto",
    "SteerListReply",
    "SteerListRequestDto",
    "SteerRecordReply",
    "SteerReply",
    "SteerSuggestionReply",
    "SteerTransferReply",
    "StrictArgs",
    "TOOL_ANNOTATIONS",
    "TestCatalogBindingReply",
    "TestCatalogReply",
    "TestCatalogRequestDto",
    "TestFixAnalyzeReply",
    "TestFixAnalyzeRequest",
    "TestFixAnalyzeRequestDto",
    "TestFixApplyReply",
    "TestFixApplyRequest",
    "TestFixApplyRequestDto",
    "TestFixHistoryScopeReply",
    "TestFixModificationReply",
    "TestFixStepFindingReply",
    "TestCaseMigrationPreviewItemReply",
    "TestCaseMigrationPreviewReply",
    "TestCaseMigrationPreviewRequestDto",
    "TodoActionName",
    "TodoActionReply",
    "TodoDumpFinishedRequestDto",
    "TodoImportReply",
    "TodoImportRequestDto",
    "TodoListReply",
    "TodoListRequestDto",
    "TodoMigrationItemReply",
    "TodoPreviewReply",
    "TodoPreviewRequestDto",
    "TodoRequest",
    "TodoUndoFinishedRequestDto",
    "TodoValidationFailureReply",
    "UnsetOperationDto",
    "UpdateRequest",
    "WRITE_AND_RECOVERY_TOOL_NAMES",
    "WhereClauseDto",
    "WorktreeAsgsReply",
    "WorktreeCatalogReply",
    "WorktreeEntryReply",
    "WorktreeId",
    "WorktreeListReply",
    "WorktreeListRequest",
    "WorktreeQueryReply",
    "WorktreeQueryRequestDto",
    "WorkspaceAttachReply",
    "canonical_uuid_text",
    "execution_status_reason",
]
