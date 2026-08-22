"""Strict public response models for the read-only V2 visualization API."""

from __future__ import annotations

from typing import Annotated, Literal, Union
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, model_validator

from asgs.visualization.git_snapshot import CommittedSnapshotMeta

_SEMVER = r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$"
_COMMIT_ID = r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$"
_COMMIT_SHORT_ID = r"^[0-9a-fA-F]{12}$"

LinkStateV2 = Literal["connected", "disconnected", "missing"]

NonEmptyString = Annotated[StrictStr, Field(min_length=1)]
OptionalNonEmptyString = NonEmptyString | None
CommitId = Annotated[StrictStr, Field(pattern=_COMMIT_ID)]
CommitShortId = Annotated[StrictStr, Field(pattern=_COMMIT_SHORT_ID)]

PlanStatus = Literal["draft", "active", "paused", "completed", "cancelled"]
TodoStatus = Literal["pending", "active", "in_progress", "blocked", "done", "cancelled"]
TaskStatus = Literal[
    "planned", "active", "in_progress", "blocked", "completed", "cancelled", "skipped"
]
Priority = Literal["low", "medium", "high", "critical"]
ModuleStatus = Literal["active", "planned", "deprecated"]
BusinessFlowStatus = Literal["active", "planned", "deprecated"]
TestCaseStatus = Literal["draft", "active", "deprecated"]
TestLevel = Literal["module", "subsystem", "product"]
CorePlanExecutionStatus = Literal["not_started", "active", "paused", "completed", "cancelled"]
CoreRecordStatus = Literal[
    "active",
    "retired",
    "provisional",
    "planned",
    "blocked",
    "completed",
    "rework_required",
    "cancelled",
]
CoreLifecycleStatus = Literal["active", "retired"]
CoreContractType = Literal[
    "HttpContract",
    "CliContract",
    "EventContract",
    "FileContract",
    "CallableContract",
]
CoreTestCaseType = Literal["ModuleTestCase", "UserJourneyTestCase"]
CoreTestMethod = Literal["manual", "script", "framework_test", "binary", "hybrid"]
RequirementRequestType = Literal[
    "new_feature",
    "behavior_change",
    "bug_fix",
    "performance_target",
    "stability_problem",
    "security_problem",
    "platform_support",
    "data_migration",
]
VerificationMethod = Literal[
    "module_test",
    "user_journey",
    "measurement",
    "manual_inspection",
]
EvidenceKind = Literal[
    "assertion_report",
    "ui_observation",
    "backend_effect",
    "real_resource_access",
    "measurement",
    "manual_observation",
    "build_result",
    "artifact",
]
PlanGraphDiagnosticCode = Literal[
    "invalid_record",
    "invalid_reference",
    "dependency_cycle",
    "dependency_cross_plan",
]


class _V2ResponseModel(BaseModel):
    """Common wire constraints for every V2 response component."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ServiceMetaV2(_V2ResponseModel):
    """Release identity present in every V2 success and error envelope."""

    api_version: Literal["v2"] = "v2"
    asgs_version: StrictStr = Field(pattern=_SEMVER)


class SnapshotMetaV2(ServiceMetaV2):
    """Public stable identity for one committed project snapshot."""

    project_id: UUID
    workspace_id: UUID
    commit_id: CommitId
    commit_short_id: CommitShortId
    commit_subject: StrictStr
    branch: NonEmptyString

    @model_validator(mode="after")
    def _short_commit_matches_commit(self) -> SnapshotMetaV2:
        if self.commit_short_id.lower() != self.commit_id[:12].lower():
            raise ValueError("commit_short_id must equal the first 12 commit_id characters")
        return self

    @classmethod
    def from_committed_snapshot_meta(cls, meta: CommittedSnapshotMeta) -> SnapshotMetaV2:
        """Map only immutable committed-snapshot metadata into the public V2 shape."""
        return cls(
            asgs_version=meta.asgs_version,
            project_id=meta.project_id,
            workspace_id=meta.workspace_id,
            commit_id=meta.commit_id,
            commit_short_id=meta.commit_short_id,
            commit_subject=meta.commit_subject,
            branch=meta.branch,
        )


class ErrorBodyV2(_V2ResponseModel):
    """One stable structured API error."""

    code: NonEmptyString
    message: NonEmptyString
    details: object = None


class ErrorResponseV2(_V2ResponseModel):
    """A V2 error envelope, always versioned through service metadata."""

    meta: ServiceMetaV2
    error: ErrorBodyV2


class HealthResponseV2(_V2ResponseModel):
    """The Git-free V2 health response."""

    meta: ServiceMetaV2
    status: Literal["ok"] = "ok"
    mode: Literal["read_only"] = "read_only"


class WriteTokenResponseV2(_V2ResponseModel):
    """One ephemeral process-local token for the constrained local editor."""

    meta: ServiceMetaV2
    write_token: NonEmptyString


class WorktreeV2(_V2ResponseModel):
    """Live Git availability facts for one catalog worktree without a local path.

    ``link_state`` is the read-time three-state link: ``connected`` when the
    real worktree is present and probeable, ``disconnected`` when the business
    face registered the branch but no real worktree exists (the committed tree
    still resolves), and ``missing`` when the target branch or checkout can no
    longer be found.
    """

    workspace_id: UUID
    link_state: LinkStateV2
    available: StrictBool
    branch: OptionalNonEmptyString = None
    head_commit_id: CommitId | None = None

    @model_validator(mode="after")
    def _availability_matches_git_facts(self) -> WorktreeV2:
        branch_present = self.branch is not None
        head_present = self.head_commit_id is not None
        if branch_present != head_present:
            raise ValueError(
                "branch and head_commit_id must either both be present or both be null"
            )
        facts_present = branch_present
        if self.available != facts_present:
            raise ValueError("available must exactly match branch and head_commit_id availability")
        if self.link_state == "connected" and not self.available:
            raise ValueError("connected worktrees must be available")
        if self.link_state != "connected" and self.available:
            raise ValueError("disconnected and missing worktrees cannot be available")
        return self


class RepositoryV2(_V2ResponseModel):
    """One project and its independently probed catalog worktrees."""

    project_id: UUID
    project_name: NonEmptyString
    worktrees: tuple[WorktreeV2, ...]


class RepositoriesResponseV2(_V2ResponseModel):
    """The non-atomic catalog overview for all registered repositories."""

    meta: ServiceMetaV2
    repositories: tuple[RepositoryV2, ...]


class PlanV2(_V2ResponseModel):
    """One full plan resource."""

    id: NonEmptyString
    summary: NonEmptyString
    status: PlanStatus


class TodoV2(_V2ResponseModel):
    """One full TODO resource."""

    id: NonEmptyString
    summary: NonEmptyString
    status: TodoStatus
    priority: Priority
    module_id: OptionalNonEmptyString = None


class TaskV2(_V2ResponseModel):
    """One full task resource."""

    id: NonEmptyString
    summary: NonEmptyString
    status: TaskStatus
    plan_id: OptionalNonEmptyString = None
    module_id: OptionalNonEmptyString = None


class ModuleV2(_V2ResponseModel):
    """One declarative project module."""

    id: NonEmptyString
    name: NonEmptyString
    summary: OptionalNonEmptyString = None
    kind: OptionalNonEmptyString = None
    status: ModuleStatus
    parent_module_id: OptionalNonEmptyString = None
    inputs: tuple[NonEmptyString, ...] = ()
    outputs: tuple[NonEmptyString, ...] = ()


class BusinessFlowV2(_V2ResponseModel):
    """One declared interaction between two modules."""

    id: NonEmptyString
    name: NonEmptyString
    source_module_id: NonEmptyString
    target_module_id: NonEmptyString
    data: NonEmptyString
    status: BusinessFlowStatus


class TestCaseV2(_V2ResponseModel):
    """One declarative test asset, without test-run results."""

    __test__ = False

    id: NonEmptyString
    summary: NonEmptyString
    status: TestCaseStatus
    level: TestLevel
    module_id: OptionalNonEmptyString = None
    inputs: tuple[NonEmptyString, ...]
    expected_outputs: tuple[NonEmptyString, ...]
    required_properties: tuple[NonEmptyString, ...]
    failure_conditions: tuple[NonEmptyString, ...]


class CorePlanV2(_V2ResponseModel):
    """One committed Phase 1C Plan definition card."""

    id: NonEmptyString
    summary: NonEmptyString
    description: NonEmptyString
    requirement_ids: tuple[NonEmptyString, ...]
    execution_status: CorePlanExecutionStatus


class UserStoryV2(_V2ResponseModel):
    """One embedded User Story of a Requirement definition card."""

    story_id: NonEmptyString
    actor: NonEmptyString
    situation: NonEmptyString
    action: NonEmptyString
    expected_result: NonEmptyString


class AcceptanceCriterionV2(_V2ResponseModel):
    """One embedded Acceptance Criterion of a Requirement definition card."""

    criterion_id: NonEmptyString
    description: NonEmptyString
    verification_method: VerificationMethod
    required_evidence_kinds: tuple[EvidenceKind, ...]


class PlanRequirementV2(_V2ResponseModel):
    """The Requirement fields needed beside a committed Plan DAG.

    Cards show the display-relevant requirement fields; the full definition
    (``request_details``, ``must_not_*``) is published by
    :class:`RequirementDefinitionV2` in the definitions resource.
    """

    id: NonEmptyString
    summary: NonEmptyString
    description: NonEmptyString
    request_type: RequirementRequestType
    user_stories: tuple[UserStoryV2, ...]
    acceptance_criteria: tuple[AcceptanceCriterionV2, ...]
    lifecycle_status: CoreLifecycleStatus


class PlanStageV2(_V2ResponseModel):
    """One immutable committed PlanStage card."""

    id: NonEmptyString
    plan_id: NonEmptyString
    ordinal: StrictInt = Field(ge=1)
    summary: NonEmptyString
    description: NonEmptyString
    status: CoreRecordStatus
    depends_on_stage_ids: tuple[NonEmptyString, ...]
    # Legacy PlanStages predate the opt-out flag. The read model publishes the
    # conservative effective value rather than making a browser infer absence.
    speculative_start_forbidden: StrictBool = False


class PlanTaskV2(_V2ResponseModel):
    """One immutable committed core Task card."""

    id: NonEmptyString
    stage_id: NonEmptyString
    summary: NonEmptyString
    description: NonEmptyString
    status: CoreRecordStatus


class PlanGraphNodeV2(_V2ResponseModel):
    """One PlanStage node in a committed DAG projection."""

    stage_id: NonEmptyString
    plan_id: NonEmptyString
    dependency_ids: tuple[NonEmptyString, ...]


class PlanGraphEdgeV2(_V2ResponseModel):
    """One dependency-to-dependent edge in a committed DAG projection."""

    dependency_stage_id: NonEmptyString
    dependent_stage_id: NonEmptyString


class PlanGraphComponentV2(_V2ResponseModel):
    """One weakly connected PlanStage component."""

    stage_ids: tuple[NonEmptyString, ...]


class PlanGraphDiagnosticV2(_V2ResponseModel):
    """One retained legacy PlanStage graph diagnostic."""

    code: PlanGraphDiagnosticCode
    reason: NonEmptyString
    plan_id: NonEmptyString
    stage_ids: tuple[NonEmptyString, ...]
    edge: PlanGraphEdgeV2 | None = None


class PlanGraphV2(_V2ResponseModel):
    """The deterministic, diagnostic-only DAG for one committed Plan."""

    plan_id: NonEmptyString
    nodes: tuple[PlanGraphNodeV2, ...]
    edges: tuple[PlanGraphEdgeV2, ...]
    components: tuple[PlanGraphComponentV2, ...]
    isolated_stage_ids: tuple[NonEmptyString, ...]
    readiness_available: Literal[False] = False
    diagnostics: tuple[PlanGraphDiagnosticV2, ...]


class NewFeatureRequestV2(_V2ResponseModel):
    """One request_details variant: a new capability request."""

    request_type: Literal["new_feature"]
    desired_behavior: NonEmptyString
    affected_users: tuple[NonEmptyString, ...]


class BehaviorChangeRequestV2(_V2ResponseModel):
    """One request_details variant: an existing behavior change request."""

    request_type: Literal["behavior_change"]
    current_behavior: NonEmptyString
    expected_behavior: NonEmptyString


class BugFixRequestV2(_V2ResponseModel):
    """One request_details variant: a defect fix request."""

    request_type: Literal["bug_fix"]
    reproduction_steps: tuple[NonEmptyString, ...]
    actual_result: NonEmptyString
    expected_result: NonEmptyString
    affected_environments: tuple[NonEmptyString, ...]


class PerformanceTargetRequestV2(_V2ResponseModel):
    """One request_details variant: a measurable performance target."""

    request_type: Literal["performance_target"]
    metric: NonEmptyString
    current_value: NonEmptyString
    target_value: NonEmptyString
    unit: NonEmptyString
    measurement_environment: NonEmptyString


class StabilityProblemRequestV2(_V2ResponseModel):
    """One request_details variant: a stability problem request."""

    request_type: Literal["stability_problem"]
    failure_pattern: NonEmptyString
    triggering_conditions: tuple[NonEmptyString, ...]
    expected_reliability: NonEmptyString


class SecurityProblemRequestV2(_V2ResponseModel):
    """One request_details variant: a security problem request."""

    request_type: Literal["security_problem"]
    affected_boundary: NonEmptyString
    observable_risk: NonEmptyString
    protected_detail_refs: tuple[NonEmptyString, ...]


class PlatformSupportRequestV2(_V2ResponseModel):
    """One request_details variant: a platform support request."""

    request_type: Literal["platform_support"]
    target_platforms: tuple[NonEmptyString, ...]
    current_support: NonEmptyString
    expected_support: NonEmptyString


class DataMigrationRequestV2(_V2ResponseModel):
    """One request_details variant: a data migration request."""

    request_type: Literal["data_migration"]
    source_data: NonEmptyString
    target_format: NonEmptyString
    compatibility_period: NonEmptyString
    recovery_method: NonEmptyString


RequestDetailsV2 = Annotated[
    Union[
        NewFeatureRequestV2,
        BehaviorChangeRequestV2,
        BugFixRequestV2,
        PerformanceTargetRequestV2,
        StabilityProblemRequestV2,
        SecurityProblemRequestV2,
        PlatformSupportRequestV2,
        DataMigrationRequestV2,
    ],
    Field(discriminator="request_type"),
]


class PathRestrictionV2(_V2ResponseModel):
    """One must_not_change restriction: protected path rule."""

    rule_id: NonEmptyString
    kind: Literal["path"]
    path_rule: NonEmptyString
    description: NonEmptyString
    reason: OptionalNonEmptyString = None


class BehaviorRestrictionV2(_V2ResponseModel):
    """One must_not_change restriction: protected behavior."""

    rule_id: NonEmptyString
    kind: Literal["behavior"]
    description: NonEmptyString
    reason: OptionalNonEmptyString = None


class InterfaceRestrictionV2(_V2ResponseModel):
    """One must_not_change restriction: protected interface."""

    rule_id: NonEmptyString
    kind: Literal["interface"]
    description: NonEmptyString
    reason: OptionalNonEmptyString = None


class DataRestrictionV2(_V2ResponseModel):
    """One must_not_change restriction: protected data."""

    rule_id: NonEmptyString
    kind: Literal["data"]
    description: NonEmptyString
    reason: OptionalNonEmptyString = None


ChangeRestrictionV2 = Annotated[
    Union[
        PathRestrictionV2,
        BehaviorRestrictionV2,
        InterfaceRestrictionV2,
        DataRestrictionV2,
    ],
    Field(discriminator="kind"),
]


class RequirementDefinitionV2(_V2ResponseModel):
    """A committed Requirement definition card with its full field set."""

    id: NonEmptyString
    type: Literal["Requirement"]
    summary: NonEmptyString
    description: NonEmptyString
    request_type: RequirementRequestType
    request_details: RequestDetailsV2
    user_stories: tuple[UserStoryV2, ...]
    acceptance_criteria: tuple[AcceptanceCriterionV2, ...]
    must_not_happen: tuple[NonEmptyString, ...]
    must_not_change: tuple[ChangeRestrictionV2, ...]
    lifecycle_status: CoreLifecycleStatus


class AgentProfileDefinitionV2(_V2ResponseModel):
    """A committed AgentBootstrapProfile definition card."""

    id: NonEmptyString
    type: Literal["AgentBootstrapProfile"]
    name: NonEmptyString
    purpose: NonEmptyString
    status: CoreRecordStatus


class ContractDefinitionV2(_V2ResponseModel):
    """A committed InterfaceContract card preserving its exact contract type."""

    id: NonEmptyString
    type: CoreContractType
    owner_component_id: NonEmptyString
    version: NonEmptyString
    status: CoreRecordStatus


class TestCaseDefinitionV2(_V2ResponseModel):
    """A committed core TestCase definition card."""

    __test__ = False

    id: NonEmptyString
    type: CoreTestCaseType
    summary: NonEmptyString
    purpose: NonEmptyString
    definition_status: CoreLifecycleStatus


class TestBindingDefinitionV2(_V2ResponseModel):
    """A committed TestBinding card with only the Phase 1C binding state."""

    id: NonEmptyString
    type: Literal["TestBinding"]
    test_case_id: NonEmptyString
    test_method: CoreTestMethod
    binding_state: Literal["unchecked"] = "unchecked"


class OverviewSummaryV2(_V2ResponseModel):
    """The fixed, server-owned count semantics for the V2 overview.

    ``open_work_item_count`` aggregates every unfinished work item (open TODO,
    open task and open core Task); the per-type TODO detail lives in the
    ``open_todos`` preview.  The ``core_*`` counts are the Phase 1C type
    families of the same committed snapshot, so the dashboard never mixes
    legacy and core counts from different reads.
    """

    active_plan_count: StrictInt = Field(ge=0)
    open_work_item_count: StrictInt = Field(ge=0)
    current_task_count: StrictInt = Field(ge=0)
    module_count: StrictInt = Field(ge=0)
    flow_count: StrictInt = Field(ge=0)
    active_test_case_count: StrictInt = Field(ge=0)
    core_plan_count: StrictInt = Field(ge=0)
    core_active_plan_count: StrictInt = Field(ge=0)
    core_task_count: StrictInt = Field(ge=0)
    core_open_task_count: StrictInt = Field(ge=0)
    core_requirement_count: StrictInt = Field(ge=0)
    core_test_case_count: StrictInt = Field(ge=0)


class PlanPreviewV2(_V2ResponseModel):
    """The bounded active-plan preview shown on the overview."""

    total_count: StrictInt = Field(ge=0)
    items: tuple[PlanV2, ...]

    @model_validator(mode="after")
    def _count_contains_preview(self) -> PlanPreviewV2:
        if self.total_count < len(self.items):
            raise ValueError("total_count cannot be smaller than the preview")
        return self


class TodoPreviewV2(_V2ResponseModel):
    """The bounded open-TODO preview shown on the overview."""

    total_count: StrictInt = Field(ge=0)
    items: tuple[TodoV2, ...]

    @model_validator(mode="after")
    def _count_contains_preview(self) -> TodoPreviewV2:
        if self.total_count < len(self.items):
            raise ValueError("total_count cannot be smaller than the preview")
        return self


class TaskPreviewV2(_V2ResponseModel):
    """The bounded current-task preview shown on the overview."""

    total_count: StrictInt = Field(ge=0)
    items: tuple[TaskV2, ...]

    @model_validator(mode="after")
    def _count_contains_preview(self) -> TaskPreviewV2:
        if self.total_count < len(self.items):
            raise ValueError("total_count cannot be smaller than the preview")
        return self


class CorePlanPreviewV2(_V2ResponseModel):
    """The bounded active core-Plan preview shown on the overview."""

    total_count: StrictInt = Field(ge=0)
    items: tuple[CorePlanV2, ...]

    @model_validator(mode="after")
    def _count_contains_preview(self) -> CorePlanPreviewV2:
        if self.total_count < len(self.items):
            raise ValueError("total_count cannot be smaller than the preview")
        return self


class OverviewResponseV2(_V2ResponseModel):
    """A fixed-count, bounded-preview overview from one committed snapshot."""

    meta: SnapshotMetaV2
    project_name: NonEmptyString
    summary: OverviewSummaryV2
    active_plans: PlanPreviewV2
    open_todos: TodoPreviewV2
    current_tasks: TaskPreviewV2
    active_core_plans: CorePlanPreviewV2


class ProjectStructureResponseV2(_V2ResponseModel):
    """The flat, UI-assembled project module structure."""

    meta: SnapshotMetaV2
    modules: tuple[ModuleV2, ...]
    flows: tuple[BusinessFlowV2, ...]


class PlansResponseV2(_V2ResponseModel):
    """The legacy and core Plan collections plus committed DAG diagnostics."""

    meta: SnapshotMetaV2
    plans: tuple[PlanV2 | CorePlanV2, ...]
    requirements: tuple[PlanRequirementV2, ...] = ()
    stages: tuple[PlanStageV2, ...] = ()
    tasks: tuple[PlanTaskV2, ...] = ()
    graphs: tuple[PlanGraphV2, ...] = ()


class DefinitionsResponseV2(_V2ResponseModel):
    """The committed Phase 1C definition cards from one snapshot."""

    meta: SnapshotMetaV2
    requirements: tuple[RequirementDefinitionV2, ...]
    agent_profiles: tuple[AgentProfileDefinitionV2, ...]
    contracts: tuple[ContractDefinitionV2, ...]
    test_cases: tuple[TestCaseDefinitionV2, ...]
    test_bindings: tuple[TestBindingDefinitionV2, ...]


class TodosResponseV2(_V2ResponseModel):
    """The complete TODO collection for one snapshot."""

    meta: SnapshotMetaV2
    todos: tuple[TodoV2, ...]


class TasksResponseV2(_V2ResponseModel):
    """The complete task collection for one snapshot."""

    meta: SnapshotMetaV2
    tasks: tuple[TaskV2, ...]


class TestCasesResponseV2(_V2ResponseModel):
    """The complete declarative test-case collection for one snapshot."""

    __test__ = False

    meta: SnapshotMetaV2
    test_cases: tuple[TestCaseV2, ...]


__all__ = [
    "AcceptanceCriterionV2",
    "AgentProfileDefinitionV2",
    "BehaviorChangeRequestV2",
    "BehaviorRestrictionV2",
    "BugFixRequestV2",
    "BusinessFlowV2",
    "BusinessFlowStatus",
    "ChangeRestrictionV2",
    "CommitId",
    "CommitShortId",
    "ContractDefinitionV2",
    "CoreContractType",
    "CoreLifecycleStatus",
    "CorePlanExecutionStatus",
    "CorePlanPreviewV2",
    "CoreRecordStatus",
    "CoreTestCaseType",
    "CoreTestMethod",
    "CorePlanV2",
    "DataMigrationRequestV2",
    "DataRestrictionV2",
    "DefinitionsResponseV2",
    "ErrorBodyV2",
    "ErrorResponseV2",
    "EvidenceKind",
    "HealthResponseV2",
    "InterfaceRestrictionV2",
    "LinkStateV2",
    "ModuleStatus",
    "ModuleV2",
    "NewFeatureRequestV2",
    "OverviewResponseV2",
    "OverviewSummaryV2",
    "PathRestrictionV2",
    "PerformanceTargetRequestV2",
    "PlanPreviewV2",
    "PlanGraphComponentV2",
    "PlanGraphDiagnosticCode",
    "PlanGraphDiagnosticV2",
    "PlanGraphEdgeV2",
    "PlanGraphNodeV2",
    "PlanGraphV2",
    "PlanRequirementV2",
    "PlanStageV2",
    "PlanStatus",
    "PlanTaskV2",
    "PlanV2",
    "PlansResponseV2",
    "PlatformSupportRequestV2",
    "Priority",
    "ProjectStructureResponseV2",
    "RepositoriesResponseV2",
    "RequestDetailsV2",
    "RequirementDefinitionV2",
    "RequirementRequestType",
    "RepositoryV2",
    "SecurityProblemRequestV2",
    "ServiceMetaV2",
    "SnapshotMetaV2",
    "StabilityProblemRequestV2",
    "TaskPreviewV2",
    "TaskStatus",
    "TaskV2",
    "TasksResponseV2",
    "TestCaseStatus",
    "TestCaseDefinitionV2",
    "TestCaseV2",
    "TestBindingDefinitionV2",
    "TestCasesResponseV2",
    "TestLevel",
    "TodoPreviewV2",
    "TodoStatus",
    "TodoV2",
    "TodosResponseV2",
    "UserStoryV2",
    "VerificationMethod",
    "WorktreeV2",
    "WriteTokenResponseV2",
]
