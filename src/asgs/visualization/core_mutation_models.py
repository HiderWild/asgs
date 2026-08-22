"""Closed local-editor wire models for constrained core record actions.

The local visualization transport has its own top-level tagged union rather
than accepting repository paths, YAML, transaction plans, or raw mutation
bundles.  The Plan and lifecycle alternatives deliberately reuse the already
closed Task 6 action DTOs; handlers still rebuild their domain commands before
calling the established services.
"""

from __future__ import annotations

from typing import Annotated, Literal, TypeAlias
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    StrictBool,
    StrictInt,
    StrictStr,
    model_serializer,
)

from asgs.commands import JsonValue
from asgs.mcp.models import (
    ActivateContractRequestDto,
    AddPlanStageRequestDto,
    BlockPlanRequestDto,
    BlockStageRequestDto,
    BlockTaskRequestDto,
    CancelPlanRequestDto,
    CancelStageRequestDto,
    CancelTaskRequestDto,
    CompletePlanRequestDto,
    CompleteStageRequestDto,
    CompleteTaskRequestDto,
    CreatePlanWithStagesRequestDto,
    CreateRequest,
    DeletePlanStageRequestDto,
    DeletePlanWithStagesRequestDto,
    DeleteRequest,
    ExecuteTestBindingRequestDto,
    MigrateTestCaseRequestDto,
    PausePlanRequestDto,
    PauseStageRequestDto,
    PauseTaskRequestDto,
    RecordTestEvidenceRequestDto,
    ResubmitStaleApprovalDto,
    TestFixApplyRequestDto,
    ResumePlanRequestDto,
    ResumeStageRequestDto,
    ResumeTaskRequestDto,
    RetireAgentProfileRequestDto,
    RetireContractRequestDto,
    RetireRequirementRequestDto,
    RetireTestCaseRequestDto,
    ReworkStageRequestDto,
    ReworkTaskRequestDto,
    SetApprovalPendingDto,
    SetApprovalStateDto,
    StartPlanRequestDto,
    StartStageRequestDto,
    StartTaskRequestDto,
    SteerApplyRequestDto,
    SteerRecordReply,
    SteerTransferReply,
    UpdatePlanStructureRequestDto,
    UpdateRequest,
)
from asgs.visualization.models_v2 import CorePlanV2, PlanStageV2, ServiceMetaV2


class _CoreMutationModel(BaseModel):
    """Strict immutable base for the local editor's public action shapes."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


CoreStaticRecordType: TypeAlias = Literal[
    "Requirement",
    "Task",
    "AgentBootstrapProfile",
    "HttpContract",
    "CliContract",
    "EventContract",
    "FileContract",
    "CallableContract",
    "ModuleTestCase",
    "UserJourneyTestCase",
    "TestBinding",
]
CORE_STATIC_RECORD_TYPES = frozenset(
    {
        "Requirement",
        "Task",
        "AgentBootstrapProfile",
        "HttpContract",
        "CliContract",
        "EventContract",
        "FileContract",
        "CallableContract",
        "ModuleTestCase",
        "UserJourneyTestCase",
        "TestBinding",
    }
)


class CreateRecordAction(CreateRequest):
    """Create one permitted static definition, still subject to domain policy."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    action: Literal["create_record"]
    record_type: CoreStaticRecordType


class UpdateRecordAction(UpdateRequest):
    """Update one permitted static definition, never a lifecycle bypass."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    action: Literal["update_record"]
    record_type: CoreStaticRecordType


class DeleteRecordAction(DeleteRequest):
    """Delete one permitted static definition at an expected revision."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    action: Literal["delete_record"]
    record_type: CoreStaticRecordType


CoreMutationAction = Annotated[
    CreateRecordAction
    | UpdateRecordAction
    | DeleteRecordAction
    | CreatePlanWithStagesRequestDto
    | AddPlanStageRequestDto
    | UpdatePlanStructureRequestDto
    | DeletePlanStageRequestDto
    | DeletePlanWithStagesRequestDto
    | RetireRequirementRequestDto
    | RetireAgentProfileRequestDto
    | RetireTestCaseRequestDto
    | ActivateContractRequestDto
    | RetireContractRequestDto
    | StartPlanRequestDto
    | PausePlanRequestDto
    | ResumePlanRequestDto
    | BlockPlanRequestDto
    | StartStageRequestDto
    | PauseStageRequestDto
    | ResumeStageRequestDto
    | BlockStageRequestDto
    | ReworkStageRequestDto
    | CancelStageRequestDto
    | CancelPlanRequestDto
    | StartTaskRequestDto
    | PauseTaskRequestDto
    | ResumeTaskRequestDto
    | BlockTaskRequestDto
    | ReworkTaskRequestDto
    | CancelTaskRequestDto
    | CompleteTaskRequestDto
    | CompleteStageRequestDto
    | CompletePlanRequestDto
    | RecordTestEvidenceRequestDto
    | ExecuteTestBindingRequestDto
    | TestFixApplyRequestDto
    | MigrateTestCaseRequestDto
    | SetApprovalPendingDto
    | SetApprovalStateDto
    | ResubmitStaleApprovalDto
    | SteerApplyRequestDto,
    Field(discriminator="action"),
]

CoreMutationActionName: TypeAlias = Literal[
    "create_record",
    "update_record",
    "delete_record",
    "create_plan_with_stages",
    "add_plan_stage",
    "update_plan_structure",
    "delete_plan_stage",
    "delete_plan_with_stages",
    "retire_requirement",
    "retire_agent_profile",
    "retire_test_case",
    "activate_contract",
    "retire_contract",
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
    "cancel_plan",
    "start_task",
    "pause_task",
    "resume_task",
    "block_task",
    "rework_task",
    "cancel_task",
    "complete_task",
    "complete_stage",
    "complete_plan",
    "record_test_evidence",
    "execute_test_binding",
    "test_fix_apply",
    "migrate_test_case",
    "set_approval_pending",
    "set_approval_state",
    "resubmit_stale_approval",
    "steer_apply",
]


class CoreMutationRequest(RootModel[CoreMutationAction]):
    """One typed local editor action, with no generic raw mutation surface."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, strict=True)


class CoreRecordDefinition(_CoreMutationModel):
    """One current static definition card without repository bytes or metadata."""

    record_id: StrictStr = Field(min_length=1)
    record_type: CoreStaticRecordType
    revision: StrictInt = Field(ge=0)
    fields: dict[StrictStr, JsonValue]


class WorkingTreeCorePlan(CorePlanV2):
    """One current Plan card with its durable working-tree revision."""

    revision: StrictInt = Field(ge=0)


class WorkingTreePlanStage(PlanStageV2):
    """One current PlanStage card with its durable working-tree revision."""

    revision: StrictInt = Field(ge=0)


class CoreRecordsResponse(_CoreMutationModel):
    """The editor's current working-tree core projection, never a Git snapshot."""

    meta: ServiceMetaV2
    workspace_id: UUID
    source: Literal["working_tree"] = "working_tree"
    committed_visible: Literal[False] = False
    definitions: tuple[CoreRecordDefinition, ...]
    plans: tuple[WorkingTreeCorePlan, ...] = ()
    stages: tuple[WorkingTreePlanStage, ...] = ()


class CoreMutationChange(_CoreMutationModel):
    """A compact durable after-state outcome, without record bytes or paths."""

    operation: Literal["create", "update", "delete"]
    record_id: StrictStr = Field(min_length=1)
    record_type: StrictStr = Field(min_length=1)
    revision: StrictInt = Field(ge=0)
    state: Literal["present", "deleted"]


class CoreMutationResponse(_CoreMutationModel):
    """Durable constrained-write result that is intentionally not committed-visible."""

    meta: ServiceMetaV2
    action: CoreMutationActionName
    transaction_id: StrictStr = Field(min_length=1)
    transaction_hash: StrictStr = Field(min_length=1)
    recovered_transactions: tuple[StrictStr, ...]
    idempotent: StrictBool
    committed_visible: Literal[False] = False
    changes: tuple[CoreMutationChange, ...] = Field(min_length=1, max_length=64)


class CoreApprovalResponse(_CoreMutationModel):
    """One local Approval outcome with no durable journal identity.

    Approval is a local object under ``{state_root}/local/approvals/``: the
    closed action never produces a transaction or record change, so the reply
    carries the projected Approval state instead of fabricated transaction
    identity.
    """

    meta: ServiceMetaV2
    action: Literal["set_approval_pending", "set_approval_state", "resubmit_stale_approval"]
    id: StrictStr = Field(min_length=1)
    subject_type: Literal["requirement", "plan"]
    subject_id: StrictStr = Field(min_length=1)
    subject_digest: StrictStr = Field(min_length=1)
    state: Literal["pending", "approved", "changes_requested", "rejected", "withdrawn"]
    revision: StrictInt = Field(ge=0)
    stale: StrictBool
    note: StrictStr | None = None


class CoreCancellationResponse(_CoreMutationModel):
    """One durable plan-cancellation outcome with its cancellation envelope.

    The cascade bundle (1 Plan update + every incomplete Stage/Task update)
    commits through the v3 journal (``transaction_id``) while the
    CancellationAction itself lives in the local area; the reply carries the
    action status and the cancelled-member count, never the raw bundle.
    """

    meta: ServiceMetaV2
    action: Literal["cancel_plan"]
    transaction_id: StrictStr = Field(min_length=1)
    action_id: StrictStr = Field(min_length=1)
    status: Literal["prepared", "ready", "running", "cleanup_pending", "completed", "failed"]
    cancelled_count: StrictInt = Field(ge=1)
    idempotent: StrictBool


class CoreSteerResponse(_CoreMutationModel):
    """One recorded steer decision with its optional transfer outcome.

    Steer records are local objects under ``{state_root}/local/steers/``;
    ``retry`` / ``skip`` additionally commit one ordinary execution-status
    transaction through the v3 journal, so the reply carries the projected
    steer record and, when a transfer ran, the durable transaction identity
    and the after status — never a raw mutation list.
    """

    meta: ServiceMetaV2
    action: Literal["steer_apply"]
    steer: SteerRecordReply
    transfer: SteerTransferReply | None = None

    @model_serializer
    def _omit_missing_transfer(self) -> dict[str, object]:
        serialized = {name: getattr(self, name) for name in type(self).model_fields}
        if serialized.get("transfer") is None:
            serialized.pop("transfer")
        return serialized


__all__ = [
    "CORE_STATIC_RECORD_TYPES",
    "CoreApprovalResponse",
    "CoreCancellationResponse",
    "CoreMutationAction",
    "CoreMutationActionName",
    "CoreMutationChange",
    "CoreRecordDefinition",
    "CoreRecordsResponse",
    "CoreMutationRequest",
    "CoreMutationResponse",
    "CoreStaticRecordType",
    "CoreSteerResponse",
    "CreateRecordAction",
    "DeleteRecordAction",
    "UpdateRecordAction",
    "WorkingTreeCorePlan",
    "WorkingTreePlanStage",
]
