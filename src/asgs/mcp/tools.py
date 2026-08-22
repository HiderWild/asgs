"""Stateless business handlers for one exact-root ASGS MCP process."""

from __future__ import annotations

import sys
import traceback
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast
from uuid import UUID, uuid4

from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase
from mcp.types import CallToolResult

from asgs.application import AdoptionAuditApplication, AsgsApplication
from asgs.approval.models import ApprovalView
from asgs.approval.service import (
    approval_pending_list,
    resubmit_stale_approval,
    set_approval_pending,
    set_approval_state,
)
from asgs.architecture.models import (
    LINKS_SCHEMA,
    ArchitectureLinkSet,
    ArchitectureMaterial,
    ArchitectureSubject,
)
from asgs.architecture.service import (
    archive_guide,
    create_guide,
    get_guide,
    get_links,
    link_material,
    list_guides,
    replace_guide,
    unlink_material,
    update_section,
)
from asgs.architecture.todo_links import get_todo_links, replace_todo_links
from asgs.cancellation.service import cancel_plan
from asgs.commands import (
    AppendOperation,
    CreateRecordCommand,
    DeleteRecordCommand,
    RecordOperation,
    RemoveOperation,
    ReplaceOperation,
    SetOperation,
    UnsetOperation,
    UpdateRecordCommand,
)
from asgs.core_records.completion_service import (
    complete_plan,
    complete_stage,
    complete_task,
    plan_completion_evidence,
    record_test_evidence,
)
from asgs.core_records.execution_service import ExecutionStatusAction, execution_status_action
from asgs.core_records.service import (
    activate_contract,
    retire_agent_profile,
    retire_contract,
    retire_requirement,
    retire_test_case,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.execution.apply import test_fix_apply
from asgs.execution.catalog import catalog_digest, resolve_binding
from asgs.execution.proposals import (
    ProposalDocument,
    ProposalModification,
    read_proposal,
    record_proposal,
)
from asgs.execution.scheduler import start_frontier
from asgs.execution.service import execute_test_binding
from asgs.execution.test_fixer import analyze_test_binding
from asgs.extreme.models import PreparationView
from asgs.extreme.service import (
    extreme_add_mock,
    extreme_inspect,
    extreme_prepare,
    extreme_start,
)
from asgs.extreme.store import ExtremePreparationStore
from asgs.file_gateway.membership import MemberSet, build_member_set, validate_and_open
from asgs.file_gateway.service import FileGateway
from asgs.local_store.store import LocalStore
from asgs.mcp.config import ExactRoot, McpConfig
from asgs.mcp.errors import domain_error_result, internal_error_result, result_from_payload
from asgs.mcp.models import (
    ActivateContractRequestDto,
    AddPlanStageRequestDto,
    AgentDeclareReply,
    AgentDeclareRequest,
    AppendOperationDto,
    ApprovalPendingListReply,
    ApprovalPendingListRequestDto,
    ApprovalReply,
    ApprovalRequest,
    ArchitectureArchivedReply,
    ArchitectureArchiveGuideRequestDto,
    ArchitectureCreateGuideRequestDto,
    ArchitectureGetGuideRequestDto,
    ArchitectureGetLinksReply,
    ArchitectureGetLinksRequestDto,
    ArchitectureGuideReply,
    ArchitectureLinkMaterialRequestDto,
    ArchitectureLinksReply,
    ArchitectureListGuidesReply,
    ArchitectureListGuidesRequestDto,
    ArchitectureMutateRequest,
    ArchitectureQueryRequest,
    ArchitectureReplaceGuideRequestDto,
    ArchitectureUnlinkMaterialRequestDto,
    ArchitectureUpdateSectionRequestDto,
    AttachRequest,
    AuditRequest,
    CancelPlanReply,
    CancelPlanRequest,
    CompletePlanRequestDto,
    CompleteStageRequestDto,
    CompleteTaskRequestDto,
    CompletionReply,
    CompletionRequest,
    CreatePlanWithStagesRequestDto,
    CreateRequest,
    CreateRequirementRequest,
    DefinitionLifecycleReply,
    DefinitionLifecycleRequest,
    DeletePlanStageRequestDto,
    DeletePlanWithStagesRequestDto,
    DeleteRequest,
    ExecuteTestBindingReply,
    ExecuteTestBindingRequest,
    ExecutionStatusReply,
    ExecutionStatusRequest,
    ExploreReply,
    ExploreRequest,
    ExtremeActionName,
    ExtremeAddMockRequestDto,
    ExtremeDependencyInputReply,
    ExtremeInspectIssueReply,
    ExtremeInspectReply,
    ExtremeInspectRequest,
    ExtremeMockBindingReply,
    ExtremePrepareRequestDto,
    ExtremeReply,
    ExtremeRequest,
    ExtremeStartRequestDto,
    ExtremeWorkerAssignmentReply,
    FileCloseReply,
    FileCloseRequestDto,
    FileOpenReply,
    FileOpenRequestDto,
    FileReadReply,
    FileReadRequestDto,
    FileWriteReply,
    FileWriteRequestDto,
    MigratePlanReply,
    MigratePlanRequest,
    MigrateTestCaseReply,
    MigrateTestCaseRequest,
    MutationReply,
    NodeReply,
    NodeRequest,
    PlanBundleReply,
    PlanBundleRequest,
    PlanReadyFrontierReply,
    PlanReadyFrontierRequest,
    QueryReply,
    QueryRequestDto,
    RecordTestEvidenceReply,
    RecordTestEvidenceRequest,
    RecoverRequest,
    RecoveryReply,
    RemoveOperationDto,
    ReplaceOperationDto,
    ResubmitStaleApprovalDto,
    RetireAgentProfileRequestDto,
    RetireContractRequestDto,
    RetireRequirementRequestDto,
    RetireTestCaseRequestDto,
    SetApprovalPendingDto,
    SetApprovalStateDto,
    SetOperationDto,
    StartFrontierBindingResultReply,
    StartFrontierReply,
    StartFrontierRequest,
    StatusReply,
    StatusRequest,
    SteerApplyRequest,
    SteerClassifyRequestDto,
    SteerListReply,
    SteerListRequestDto,
    SteerReply,
    SteerSuggestionReply,
    TestCaseMigrationPreviewReply,
    TestCaseMigrationPreviewRequestDto,
    TestCatalogReply,
    TestCatalogRequestDto,
    TestFixAnalyzeReply,
    TestFixAnalyzeRequest,
    TestFixApplyReply,
    TestFixApplyRequest,
    TodoActionName,
    TodoActionReply,
    TodoDumpFinishedRequestDto,
    TodoImportReply,
    TodoImportRequestDto,
    TodoListReply,
    TodoListRequestDto,
    TodoPreviewReply,
    TodoPreviewRequestDto,
    TodoRequest,
    TodoUndoFinishedRequestDto,
    UnsetOperationDto,
    UpdatePlanStructureRequestDto,
    UpdateRequest,
    WorkspaceAttachReply,
    WorktreeAsgsReply,
    WorktreeCatalogReply,
    WorktreeEntryReply,
    WorktreeListReply,
    WorktreeListRequest,
    WorktreeQueryReply,
    WorktreeQueryRequestDto,
    execution_status_reason,
)
from asgs.migration.planner import MigratePlanCommand, migrate_plan
from asgs.migration.test_case_migration import (
    migrate_test_case,
    preview_test_case_migration,
)
from asgs.paths import normalize_repo_path
from asgs.plans.commands import (
    AddPlanStageCommand,
    CreatePlanWithStagesCommand,
    DeletePlanStageCommand,
    DeletePlanWithStagesCommand,
    UpdatePlanStructureCommand,
)
from asgs.plans.frontier import compute_ready_frontier
from asgs.plans.service import (
    add_plan_stage,
    create_plan_with_stages,
    delete_plan_stage,
    delete_plan_with_stages,
    update_plan_structure,
)
from asgs.project import ProjectContext, load_project_context
from asgs.query import Operator, QueryRequest, WhereClause
from asgs.records import LoadedRecord
from asgs.steer.models import LocalSteer, SteerError
from asgs.steer.service import classify_steer, record_steer, steer_list
from asgs.steer.store import SteerStore
from asgs.todo.service import (
    branch_deque,
    dump_todo_finished,
    import_todo_migration,
    preview_todo_migration,
    undo_todo_finished,
)
from asgs.transactions import commit_mcp_record_command, recover_mcp_transactions
from asgs.transactions.bundle_writer import McpBundleCommitResult
from asgs.transactions.locking import WorkspaceWriteLock, record_revision
from asgs.transactions.mcp_models import derive_mcp_transaction_id
from asgs.visualization.git_snapshot import CommittedProjectSnapshotLoader
from asgs.workspaces import Workspace, WorkspaceCatalog
from asgs.worktree.agent_identity import (
    AgentDeclarationState,
    declared_at_now,
    record_declaration,
)
from asgs.worktree.branch_mode import enforce_write_plane
from asgs.worktree.enumeration import WorktreeEnumerator
from asgs.worktree.query import WorktreeQueryService
from asgs.worktree.resolver import (
    WorktreeEntry,
    WorktreeId,
    project_entries,
    resolve_id,
)
from asgs.worktree.write_target import WRITE_ADDRESSING, open_write_context


@dataclass(frozen=True)
class ToolDependencies:
    """Only process-fixed authority; opened project state is never cached."""

    exact_root: ExactRoot
    catalog_path: Path
    actor: str
    bound_worktree_id: WorktreeId | None = None  # process-level pwd binding, immutable
    file_gateway: FileGateway | None = None
    # The process-fixed file gateway (file gateway plan task 3).  ``from_config``
    # wires the real gateway with the membership validator; the gateway is lazy
    # (zero threads and no git calls until the first file request), so
    # construction costs nothing.  The None default keeps direct-construction
    # test fixtures working; handlers fail closed when it is absent.
    agent_type_declaration: AgentDeclarationState = field(default_factory=AgentDeclarationState)
    # Process-level mutable declaration state (audit metadata, never authority).
    # ``from_config`` seeds it from the startup declaration; direct-construction
    # fixtures get a fresh explorer state.

    @classmethod
    def from_config(cls, config: McpConfig) -> ToolDependencies:
        return cls(
            exact_root=ExactRoot(config.project_root),
            catalog_path=config.catalog_path,
            actor=config.actor,
            bound_worktree_id=config.bound_worktree_id,
            file_gateway=FileGateway(
                catalog_path=config.catalog_path,
                fixed_root=ExactRoot(config.project_root),
                validator=_MembershipValidator(),
            ),
            agent_type_declaration=AgentDeclarationState(agent_type=config.agent_type),
        )

    def catalog(self) -> WorkspaceCatalog:
        """Create a fresh catalog facade for one business invocation."""
        return WorkspaceCatalog(self.catalog_path)


class _MembershipValidator:
    """Real ``PathValidator`` binding the membership module (gateway plan T2).

    The T2 module exposes ``build_member_set`` / ``validate_and_open`` as
    module functions; this adapter presents them in the object shape the
    gateway service's protocol consumes.  Constructed once per process in
    ``ToolDependencies.from_config``.
    """

    def build_member_set(
        self,
        *,
        worktree_root: Path,
        fixed_root: ProjectContext,
        catalog: WorkspaceCatalog,
    ) -> object:
        return build_member_set(worktree_root=worktree_root, fixed_root=fixed_root, catalog=catalog)

    def validate_and_open(
        self,
        member_set: object,
        worktree_root: Path,
        rel_path: str,
        mode: Literal["read", "write"],
    ) -> tuple[int, Path]:
        return validate_and_open(cast(MemberSet, member_set), worktree_root, rel_path, mode)


_BusinessOperation = Callable[
    [ProjectContext, ArgModelBase, ToolDependencies], Mapping[str, object]
]


def dispatch_after_open(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
    operation: _BusinessOperation,
) -> Mapping[str, object]:
    """Dispatch hook kept separate so exact-root ordering is directly testable."""
    return operation(context, request, dependencies)


def invoke_business(
    request: ArgModelBase,
    dependencies: ToolDependencies,
    operation: _BusinessOperation,
) -> CallToolResult:
    """Open the configured root first and return one explicit MCP result envelope."""
    try:
        addressing = WRITE_ADDRESSING.get(operation.__name__)
        if addressing == "write_context":
            context = open_write_context(dependencies)  # bound-first / fixed-root fallback
            enforce_write_plane(dependencies, context, operation, request)
        else:
            # Read-only tools and fixed_root/self write tools keep the fixed root.
            # ``fixed_root`` (workspace_attach) is exempt from branch-mode
            # protection (plan ruling 8); ``self`` (file_open) judges its write
            # mode once inside its own handler.
            context = dependencies.exact_root.open()
        payload = dispatch_after_open(context, request, dependencies, operation)
        return result_from_payload(payload, is_error=False)
    except AsgsError as error:
        return domain_error_result(error)
    except Exception:  # noqa: BLE001 - top-level MCP error boundary: convert any unexpected failure to a structured result
        correlation_id = str(uuid4())
        traceback.print_exc(file=sys.stderr)
        return internal_error_result(correlation_id)


def _status(
    context: ProjectContext,
    _request: ArgModelBase,
    _dependencies: ToolDependencies,
) -> Mapping[str, object]:
    application = AsgsApplication.open(context.root)
    return StatusReply.from_domain(application.status()).model_dump(mode="json")


def _query(
    context: ProjectContext,
    request: ArgModelBase,
    _dependencies: ToolDependencies,
) -> Mapping[str, object]:
    dto = cast(QueryRequestDto, request)
    projection = tuple(dict.fromkeys(("id", "type", *dto.select))) if dto.select else ()
    domain_request = QueryRequest(
        record_type=dto.record_type,
        where=tuple(
            WhereClause(
                field=clause.field,
                operator=Operator(clause.operator),
                value=clause.value,
            )
            for clause in dto.where
        ),
        select=projection,
        limit=dto.limit,
    )
    application = AsgsApplication.open(context.root)
    return QueryReply.from_domain(application.query(domain_request)).model_dump(mode="json")


def _node(
    context: ProjectContext,
    request: ArgModelBase,
    _dependencies: ToolDependencies,
) -> Mapping[str, object]:
    dto = cast(NodeRequest, request)
    application = AsgsApplication.open(context.root)
    return NodeReply.from_domain(application.node(dto.record_id)).model_dump(mode="json")


def _explore(
    context: ProjectContext,
    request: ArgModelBase,
    _dependencies: ToolDependencies,
) -> Mapping[str, object]:
    dto = cast(ExploreRequest, request)
    application = AsgsApplication.open(context.root)
    return ExploreReply.from_domain(application.explore(dto.text, limit=dto.limit)).model_dump(
        mode="json"
    )


def _audit_adoption(
    context: ProjectContext,
    _request: ArgModelBase,
    _dependencies: ToolDependencies,
) -> Mapping[str, object]:
    application = AdoptionAuditApplication.open(context.root)
    return application.report.model_dump(mode="json")


def _fixed_root_workspace_error() -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_WORKSPACE,
        "Invalid ASGS workspace identity.",
        details={"operation": "fixed_root"},
    )


def _workspace_attach(
    context: ProjectContext,
    _request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    workspace = dependencies.catalog().attach(context.root)
    if (
        workspace.project_id != context.manifest.project_id
        or workspace.root.resolve() != context.root.resolve()
    ):
        raise _fixed_root_workspace_error()
    return WorkspaceAttachReply(
        project_id=workspace.project_id,
        workspace_id=workspace.workspace_id,
        project_name=workspace.project_name,
        branch=workspace.branch,
        root=".",
    ).model_dump(mode="json")


def _declaration_target(context: ProjectContext, dependencies: ToolDependencies) -> ProjectContext:
    """Resolve the audit target context: the bound worktree, else the fixed root.

    ``asgs_agent_declare`` is separately exempt from the ``WRITE_ADDRESSING``
    route table (plan §3.1/§3.3): it only writes local audit metadata, so it
    does its own bound-first addressing instead of the generic write-context
    resolver.  The received context (opened from the fixed root) is used
    directly when the process is not bound.
    """
    bound_id = dependencies.bound_worktree_id
    if bound_id is None:
        return context
    entries = _worktree_entries(context, dependencies)
    entry = resolve_id(bound_id, entries, bound_id=None)
    return load_project_context(Path(entry.path_abs))


def _agent_declare(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Record one agent type declaration and update the process-level state.

    The declaration is audit metadata only and never gates permissions; the
    audit entry (``source="tool"``) is appended to the target worktree's
    local audit log.
    """
    dto = cast(AgentDeclareRequest, request)
    target = _declaration_target(context, dependencies)
    state = dependencies.agent_type_declaration
    with state.lock:
        state.agent_type = dto.agent_type
        recorded_at = declared_at_now()
        path = record_declaration(
            target,
            actor=dependencies.actor,
            agent_type=dto.agent_type,
            worktree_id=dependencies.bound_worktree_id,
            source="tool",
        )
    return AgentDeclareReply(
        agent_type=dto.agent_type,
        worktree_id=dependencies.bound_worktree_id,
        recorded_at=recorded_at,
        path_abs=str(path),
    ).model_dump(mode="json")


def _domain_operation(dto: object) -> RecordOperation:
    if isinstance(dto, SetOperationDto):
        return SetOperation(field=dto.field, value=dto.value)
    if isinstance(dto, ReplaceOperationDto):
        return ReplaceOperation(field=dto.field, value=dto.value)
    if isinstance(dto, UnsetOperationDto):
        return UnsetOperation(field=dto.field)
    if isinstance(dto, AppendOperationDto):
        return AppendOperation(field=dto.field, value=dto.value)
    if isinstance(dto, RemoveOperationDto):
        return RemoveOperation(field=dto.field, value=dto.value)
    raise TypeError("unsupported MCP record operation")


def _record_create(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    dto = cast(CreateRequest, request)
    command = CreateRecordCommand(
        workspace_id=UUID(dto.workspace_id),
        request_id=dto.request_id,
        record_type=dto.record_type,
        record_id=dto.record_id,
        expected_revision=dto.expected_revision,
        fields=dto.fields,
    )
    result = commit_mcp_record_command(
        context,
        dependencies.catalog(),
        command,
        dependencies.actor,
    )
    return MutationReply.from_domain(result).model_dump(mode="json")


def _create_requirement(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Create one Requirement with the server-forced active lifecycle."""
    dto = cast(CreateRequirementRequest, request)
    fields = dict(dto.fields)
    fields["lifecycle_status"] = "active"
    command = CreateRecordCommand(
        workspace_id=UUID(dto.workspace_id),
        request_id=dto.request_id,
        record_type="Requirement",
        record_id=dto.record_id,
        expected_revision=dto.expected_revision,
        fields=fields,
    )
    result = commit_mcp_record_command(
        context,
        dependencies.catalog(),
        command,
        dependencies.actor,
    )
    return MutationReply.from_domain(result).model_dump(mode="json")


def _record_update(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    dto = cast(UpdateRequest, request)
    command = UpdateRecordCommand(
        workspace_id=UUID(dto.workspace_id),
        request_id=dto.request_id,
        record_type=dto.record_type,
        record_id=dto.record_id,
        expected_revision=dto.expected_revision,
        operations=tuple(_domain_operation(operation) for operation in dto.operations),
    )
    result = commit_mcp_record_command(
        context,
        dependencies.catalog(),
        command,
        dependencies.actor,
    )
    return MutationReply.from_domain(result).model_dump(mode="json")


def _record_delete(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    dto = cast(DeleteRequest, request)
    command = DeleteRecordCommand(
        workspace_id=UUID(dto.workspace_id),
        request_id=dto.request_id,
        record_type=dto.record_type,
        record_id=dto.record_id,
        expected_revision=dto.expected_revision,
    )
    result = commit_mcp_record_command(
        context,
        dependencies.catalog(),
        command,
        dependencies.actor,
    )
    return MutationReply.from_domain(result).model_dump(mode="json")


def _plan_bundle(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed MCP Plan action to exactly one existing plan service."""
    dto = cast(PlanBundleRequest, request).root
    workspace_id = UUID(dto.workspace_id)
    # Omitted optional stage fields must stay omitted when the independently
    # validated domain DTO is rebuilt; serializing defaults as explicit nulls
    # would change the closed action's meaning.
    data = dto.model_dump(mode="python", exclude_unset=True)
    data["workspace_id"] = workspace_id
    if type(dto) is CreatePlanWithStagesRequestDto:
        create_command = CreatePlanWithStagesCommand.model_validate(data)
        result = create_plan_with_stages(context, dependencies.catalog(), create_command)
        return _plan_bundle_reply(dto.action, dto.plan.plan_id, result)
    if type(dto) is AddPlanStageRequestDto:
        add_command = AddPlanStageCommand.model_validate(data)
        result = add_plan_stage(context, dependencies.catalog(), add_command)
        return _plan_bundle_reply(dto.action, dto.plan_id, result)
    if type(dto) is UpdatePlanStructureRequestDto:
        update_command = UpdatePlanStructureCommand.model_validate(data)
        result = update_plan_structure(context, dependencies.catalog(), update_command)
        return _plan_bundle_reply(dto.action, dto.plan_id, result)
    if type(dto) is DeletePlanStageRequestDto:
        delete_stage_command = DeletePlanStageCommand.model_validate(data)
        result = delete_plan_stage(context, dependencies.catalog(), delete_stage_command)
        return _plan_bundle_reply(dto.action, dto.plan_id, result)
    if type(dto) is DeletePlanWithStagesRequestDto:
        delete_plan_command = DeletePlanWithStagesCommand.model_validate(data)
        result = delete_plan_with_stages(context, dependencies.catalog(), delete_plan_command)
        return _plan_bundle_reply(dto.action, dto.plan_id, result)
    # The discriminated request model closes this union before this handler.
    raise TypeError("unsupported MCP Plan bundle action")  # pragma: no cover


def _plan_bundle_reply(
    action: str,
    plan_id: str,
    result: McpBundleCommitResult,
) -> Mapping[str, object]:
    """Return the stable, registry-independent durable Plan action envelope."""
    return PlanBundleReply.from_domain(
        {
            "action": action,
            "transaction_id": result.transaction_id,
            "transaction_hash": result.transaction_hash,
            "recovered_transactions": result.recovered_transactions,
            "idempotent": result.idempotent,
            "changes": result.changes,
            # Every successful plan service action has passed final DAG validation.
            # Keep the durable replay response Registry-independent and never expose
            # the raw transaction plan or mutation list used to establish that fact.
            "after_state_dag": {"plan_id": plan_id, "diagnostics": ()},
        }
    ).model_dump(mode="json")


def _definition_lifecycle(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed lifecycle tag without admitting generic status patches."""
    dto = cast(DefinitionLifecycleRequest, request).root
    workspace_id = UUID(dto.workspace_id)
    catalog = dependencies.catalog()
    if type(dto) is RetireRequirementRequestDto:
        result = retire_requirement(
            context,
            catalog,
            workspace_id,
            request_id=dto.request_id,
            requirement_id=dto.record_id,
            expected_revision=dto.expected_revision,
        )
        return _definition_lifecycle_reply(dto.action, result)
    if type(dto) is RetireAgentProfileRequestDto:
        result = retire_agent_profile(
            context,
            catalog,
            workspace_id,
            request_id=dto.request_id,
            profile_id=dto.record_id,
            expected_revision=dto.expected_revision,
        )
        return _definition_lifecycle_reply(dto.action, result)
    if type(dto) is RetireTestCaseRequestDto:
        result = retire_test_case(
            context,
            catalog,
            workspace_id,
            request_id=dto.request_id,
            test_case_id=dto.record_id,
            expected_revision=dto.expected_revision,
        )
        return _definition_lifecycle_reply(dto.action, result)
    if type(dto) is ActivateContractRequestDto:
        result = activate_contract(
            context,
            catalog,
            workspace_id,
            request_id=dto.request_id,
            contract_id=dto.record_id,
            expected_revision=dto.expected_revision,
        )
        return _definition_lifecycle_reply(dto.action, result)
    if type(dto) is RetireContractRequestDto:
        result = retire_contract(
            context,
            catalog,
            workspace_id,
            request_id=dto.request_id,
            contract_id=dto.record_id,
            expected_revision=dto.expected_revision,
        )
        return _definition_lifecycle_reply(dto.action, result)
    # The discriminated request model closes this union before this handler.
    raise TypeError("unsupported MCP definition lifecycle action")  # pragma: no cover


def _definition_lifecycle_reply(
    action: str,
    result: McpBundleCommitResult,
) -> Mapping[str, object]:
    """Return the stable durable lifecycle envelope without raw bundle details."""
    return DefinitionLifecycleReply.from_domain(
        {
            "action": action,
            "transaction_id": result.transaction_id,
            "transaction_hash": result.transaction_hash,
            "recovered_transactions": result.recovered_transactions,
            "idempotent": result.idempotent,
            "changes": result.changes,
        }
    ).model_dump(mode="json")


def _execution_status(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed execution-status tag to the shared service."""
    dto = cast(ExecutionStatusRequest, request).root
    result = execution_status_action(
        context,
        dependencies.catalog(),
        UUID(dto.workspace_id),
        request_id=dto.request_id,
        action=dto.action,
        record_id=dto.record_id,
        expected_revision=dto.expected_revision,
        reason=execution_status_reason(dto),
    )
    return ExecutionStatusReply.from_domain(
        {
            "action": dto.action,
            "transaction_id": result.transaction_id,
            "transaction_hash": result.transaction_hash,
            "recovered_transactions": result.recovered_transactions,
            "idempotent": result.idempotent,
            "changes": result.changes,
        }
    ).model_dump(mode="json")


def _cancel_plan(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed cancellation tag to the shared cancellation service.

    The same ``request_id`` flows through the prepared CancellationAction and
    the durable record bundle; a replay returns the original transaction id
    without rewriting either.
    """
    dto = cast(CancelPlanRequest, request).root
    reply = cancel_plan(
        context,
        dependencies.catalog(),
        LocalStore(context.state_root),
        UUID(dto.workspace_id),
        request_id=dto.request_id,
        plan_id=dto.plan_id,
        expected_revision=dto.expected_revision,
        expected_head=dto.expected_head,
    )
    return CancelPlanReply(
        action="cancel_plan",
        transaction_id=reply.transaction_id,
        action_id=reply.action_id,
        status=reply.status,
        cancelled_count=reply.cancelled_count,
        idempotent=reply.idempotent,
    ).model_dump(mode="json")


def _completion(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed completion tag to the shared completion service."""
    dto = cast(CompletionRequest, request).root
    workspace_id = UUID(dto.workspace_id)
    catalog = dependencies.catalog()
    evidence_ids: tuple[str, ...] | None = None
    if type(dto) is CompleteTaskRequestDto:
        result = complete_task(
            context,
            catalog,
            workspace_id,
            request_id=dto.request_id,
            task_id=dto.task_id,
            expected_revision=dto.expected_revision,
            result_id=dto.result_id,
            outcome=dto.outcome,
            test_evidence_ids=dto.test_evidence_ids,
            observed_at=dto.observed_at,
            summary=dto.summary,
            failure_class=dto.failure_class,
        )
        action: str = "complete_task"
    elif type(dto) is CompleteStageRequestDto:
        result = complete_stage(
            context,
            catalog,
            workspace_id,
            request_id=dto.request_id,
            stage_id=dto.stage_id,
            expected_revision=dto.expected_revision,
            result_id=dto.result_id,
            outcome=dto.outcome,
            test_evidence_ids=dto.test_evidence_ids,
            observed_at=dto.observed_at,
            summary=dto.summary,
            failure_class=dto.failure_class,
        )
        action = "complete_stage"
    elif type(dto) is CompletePlanRequestDto:
        result = complete_plan(
            context,
            catalog,
            workspace_id,
            request_id=dto.request_id,
            plan_id=dto.plan_id,
            expected_revision=dto.expected_revision,
        )
        action = "complete_plan"
        # The aggregate is the deduplicated union of every Stage's
        # current-valid StageResult evidence, read back from the durable
        # after-state (the Plan itself carries no PlanResult).
        opened = AsgsApplication.open(context.root)
        evidence_ids = plan_completion_evidence(opened.records, dto.plan_id)
    else:  # pragma: no cover - the discriminated request model closes this union.
        raise TypeError("unsupported MCP completion action")
    payload: dict[str, object] = {
        "action": action,
        "transaction_id": result.transaction_id,
        "transaction_hash": result.transaction_hash,
        "recovered_transactions": result.recovered_transactions,
        "idempotent": result.idempotent,
        "changes": result.changes,
    }
    if evidence_ids is not None:
        payload["evidence_ids"] = evidence_ids
    return CompletionReply.from_domain(payload).model_dump(mode="json")


def _record_test_evidence(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed system-only TestEvidence create."""
    dto = cast(RecordTestEvidenceRequest, request).root
    result = record_test_evidence(
        context,
        dependencies.catalog(),
        UUID(dto.workspace_id),
        request_id=dto.request_id,
        evidence_id=dto.evidence_id,
        test_case_id=dto.test_case_id,
        test_binding_id=dto.test_binding_id,
        outcome=dto.outcome,
        evidence_kind=dto.evidence_kind,
        observed_at=dto.observed_at,
        artifact_location=dto.artifact_location,
        artifact_digest=dto.artifact_digest,
        failure_class=dto.failure_class,
    )
    return RecordTestEvidenceReply.from_domain(
        {
            "action": "record_test_evidence",
            "transaction_id": result.transaction_id,
            "transaction_hash": result.transaction_hash,
            "recovered_transactions": result.recovered_transactions,
            "idempotent": result.idempotent,
            "changes": result.changes,
        }
    ).model_dump(mode="json")


def _migrate_plan(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed migration action to the shared per-Plan service."""
    dto = cast(MigratePlanRequest, request).root
    command = MigratePlanCommand(
        workspace_id=UUID(dto.workspace_id),
        request_id=dto.request_id,
        plan_id=dto.plan_id,
    )
    result = migrate_plan(context, dependencies.catalog(), command)
    return MigratePlanReply.from_domain(
        {
            "action": dto.action,
            "transaction_id": result.transaction_id,
            "transaction_hash": result.transaction_hash,
            "recovered_transactions": result.recovered_transactions,
            "idempotent": result.idempotent,
            "changes": result.changes,
        }
    ).model_dump(mode="json")


def _recover_transactions(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    dto = cast(RecoverRequest, request)
    result = recover_mcp_transactions(
        context,
        dependencies.catalog(),
        UUID(dto.workspace_id),
    )
    return RecoveryReply.from_domain(result).model_dump(mode="json")


def _test_case_migration_preview(
    context: ProjectContext,
    _request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Project the read-only per-item verdict for every legacy test_case."""
    result = preview_test_case_migration(context, dependencies.catalog())
    return TestCaseMigrationPreviewReply.from_domain(result).model_dump(mode="json")


def _migrate_test_case(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed per-item migration action to the shared service."""
    dto = cast(MigrateTestCaseRequest, request).root
    result = migrate_test_case(
        context,
        dependencies.catalog(),
        workspace_id=UUID(dto.workspace_id),
        request_id=dto.request_id,
        test_case_id=dto.test_case_id,
    )
    return MigrateTestCaseReply.from_domain(
        {
            "action": dto.action,
            "transaction_id": result.transaction_id,
            "transaction_hash": result.transaction_hash,
            "idempotent": result.idempotent,
            "test_case_id": result.test_case_id,
            "core_type": result.core_type,
            "repo_path": result.repo_path,
            "changes": result.changes,
        }
    ).model_dump(mode="json")


def _todo_links_not_found(subject_kind: str, subject_id: str) -> AsgsError:
    return AsgsError(
        ErrorCode.RECORD_NOT_FOUND,
        "Architecture link set was not found.",
        details={"subject_kind": subject_kind, "subject_id": subject_id},
    )


def _asset_revision_conflict(expected: int, actual: int) -> AsgsError:
    return AsgsError(
        ErrorCode.REVISION_CONFLICT,
        "Architecture asset revision does not match the expected revision.",
        details={"expected": expected, "actual": actual},
    )


@contextmanager
def _architecture_write_lock(context: ProjectContext) -> Iterator[None]:
    """Hold the same workspace write lock that the core record writer uses."""
    lock_path = context.state_root / "tmp" / "locks" / "write.lock"
    with WorkspaceWriteLock(lock_path):
        yield


def _todo_link_material(
    context: ProjectContext,
    subject: ArchitectureSubject,
    material: ArchitectureMaterial,
    expected_revision: int | None,
) -> ArchitectureLinkSet:
    """Append one material to a Todo's local link set atomically.

    The local adapter exposes only get/replace, so this boundary composes the
    read-modify-write under the same workspace write lock that the Git link
    service holds.  The caller can never select another storage adapter.
    """
    with _architecture_write_lock(context):
        current = get_todo_links(context, subject.id)
        if expected_revision is not None:
            if current is None:
                raise _todo_links_not_found(subject.kind, subject.id)
            if current.asset_revision != expected_revision:
                raise _asset_revision_conflict(expected_revision, current.asset_revision)
            next_revision = expected_revision + 1
        elif current is not None:
            next_revision = current.asset_revision + 1
        else:
            next_revision = 1
        materials = current.materials if current is not None else ()
        if any(
            existing.guide_id == material.guide_id and existing.section_ids == material.section_ids
            for existing in materials
        ):
            raise AsgsError(
                ErrorCode.INVALID_STATE_TRANSITION,
                "This material is already attached to the subject.",
                details={"subject_kind": subject.kind, "subject_id": subject.id},
            )
        updated = ArchitectureLinkSet(
            schema=LINKS_SCHEMA,
            asset_revision=next_revision,
            subject=subject,
            materials=(*materials, material),
        )
        return replace_todo_links(context, updated, expected_revision)


def _todo_unlink_material(
    context: ProjectContext,
    subject: ArchitectureSubject,
    guide_id: str,
    section_ids: tuple[str, ...],
    expected_revision: int,
) -> ArchitectureLinkSet:
    """Remove one material from a Todo's local link set atomically.

    Removing the last material deletes the whole local link document, because
    the fixed link schema requires at least one material; the caller re-queries
    to observe the absent set, mirroring the Git link service.
    """
    with _architecture_write_lock(context):
        current = get_todo_links(context, subject.id)
        if current is None:
            raise _todo_links_not_found(subject.kind, subject.id)
        if current.asset_revision != expected_revision:
            raise _asset_revision_conflict(expected_revision, current.asset_revision)
        remaining = tuple(
            material
            for material in current.materials
            if not (material.guide_id == guide_id and material.section_ids == section_ids)
        )
        if len(remaining) == len(current.materials):
            raise AsgsError(
                ErrorCode.RECORD_NOT_FOUND,
                "Link material was not found.",
                details={"guide_id": guide_id, "section_ids": list(section_ids)},
            )
        if not remaining:
            LocalStore(context.state_root).delete(f"todo-links/{subject.id}.yaml")
            return current
        updated = ArchitectureLinkSet(
            schema=LINKS_SCHEMA,
            asset_revision=expected_revision + 1,
            subject=subject,
            materials=remaining,
        )
        return replace_todo_links(context, updated, expected_revision)


def _architecture_query(
    context: ProjectContext,
    request: ArgModelBase,
    _dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed read-only architecture asset action.

    ``subject.kind=Todo`` routes to the local adapter; every other permitted
    kind routes to Git architecture assets.  The reply carries structured
    guide/link documents only, never local filesystem paths.
    """
    dto = cast(ArchitectureQueryRequest, request).root
    if type(dto) is ArchitectureListGuidesRequestDto:
        return ArchitectureListGuidesReply.from_domain({"guides": list_guides(context)}).model_dump(
            mode="json"
        )
    if type(dto) is ArchitectureGetGuideRequestDto:
        return ArchitectureGuideReply(guide=get_guide(context, dto.guide_id)).model_dump(
            mode="json"
        )
    if type(dto) is ArchitectureGetLinksRequestDto:
        if dto.subject.kind == "Todo":
            links = get_todo_links(context, dto.subject.id)
        else:
            links = get_links(context, dto.subject.kind, dto.subject.id)
        return ArchitectureGetLinksReply(links=links).model_dump(mode="json")
    # The discriminated request model closes this union before this handler.
    raise TypeError("unsupported MCP architecture query action")  # pragma: no cover


def _architecture_mutate(
    context: ProjectContext,
    request: ArgModelBase,
    _dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed architecture asset mutation to the Task 2 service.

    Assets are regenerable data: no durable transaction journal is written and
    no record command is produced.  Responses are structured guide/link
    documents; on an uncertain response the caller re-queries and retries from
    the current asset revision.
    """
    dto = cast(ArchitectureMutateRequest, request).root
    if type(dto) is ArchitectureCreateGuideRequestDto:
        return ArchitectureGuideReply(guide=create_guide(context, dto.guide)).model_dump(
            mode="json"
        )
    if type(dto) is ArchitectureReplaceGuideRequestDto:
        return ArchitectureGuideReply(
            guide=replace_guide(context, dto.guide, dto.expected_revision)
        ).model_dump(mode="json")
    if type(dto) is ArchitectureUpdateSectionRequestDto:
        return ArchitectureGuideReply(
            guide=update_section(context, dto.guide_id, dto.section, dto.expected_revision)
        ).model_dump(mode="json")
    if type(dto) is ArchitectureArchiveGuideRequestDto:
        archive_guide(context, dto.guide_id, dto.expected_revision)
        return ArchitectureArchivedReply(guide_id=dto.guide_id, archived=True).model_dump(
            mode="json"
        )
    if type(dto) is ArchitectureLinkMaterialRequestDto:
        if dto.subject.kind == "Todo":
            links = _todo_link_material(context, dto.subject, dto.material, dto.expected_revision)
        else:
            links = link_material(context, dto.subject, dto.material, dto.expected_revision)
        return ArchitectureLinksReply(links=links).model_dump(mode="json")
    if type(dto) is ArchitectureUnlinkMaterialRequestDto:
        if dto.subject.kind == "Todo":
            links = _todo_unlink_material(
                context, dto.subject, dto.guide_id, dto.section_ids, dto.expected_revision
            )
        else:
            links = unlink_material(
                context, dto.subject, dto.guide_id, dto.section_ids, dto.expected_revision
            )
        return ArchitectureLinksReply(links=links).model_dump(mode="json")
    # The discriminated request model closes this union before this handler.
    raise TypeError("unsupported MCP architecture mutate action")  # pragma: no cover


def _test_catalog(
    context: ProjectContext,
    _request: ArgModelBase,
    _dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Project one read-only ResolvedBinding projection for every TestBinding."""
    opened = AsgsApplication.open(context.root)
    bindings: list[dict[str, object]] = []
    for record in sorted(opened.records.by_id.values(), key=lambda item: item.record_id):
        if record.type != "TestBinding":
            continue
        resolved = resolve_binding(record, context)
        bindings.append(
            {
                "binding_id": resolved.binding_id,
                "test_case_id": resolved.test_case_id,
                "test_method": resolved.test_method,
                "runner_id": resolved.runner_id,
                "paths": resolved.paths,
                "missing_paths": resolved.missing_paths,
                "selector": resolved.selector,
                "native_test_id": resolved.native_test_id,
                "build_command_id": resolved.build_command_id,
                "evidence_kinds": resolved.evidence_kinds,
                "executable": resolved.executable,
                "reason": resolved.reason,
                "digest": catalog_digest(resolved),
            }
        )
    return TestCatalogReply.from_domain({"bindings": bindings}).model_dump(mode="json")


def _execute_test_binding_reply(
    action: str,
    result: McpBundleCommitResult,
) -> Mapping[str, object]:
    """Return the stable durable execution envelope.

    The committed TestEvidence's durable after record supplies the attested
    run outcome; the deterministic transaction identity is the run id.
    """
    if not result.changes:
        raise ValueError("execution result committed no changes")
    change = result.changes[0]
    after = change.after_record
    if after is None or change.record_type != "TestEvidence":
        raise ValueError("execution result must commit one TestEvidence create")
    outcome = after.data.get("outcome")
    failure_class = after.data.get("failure_class")
    if type(outcome) is not str:
        raise ValueError("execution evidence carries no attested outcome")
    return ExecuteTestBindingReply.from_domain(
        {
            "action": action,
            "transaction_id": result.transaction_id,
            "transaction_hash": result.transaction_hash,
            "recovered_transactions": result.recovered_transactions,
            "idempotent": result.idempotent,
            "changes": result.changes,
            "run_id": result.transaction_id,
            "evidence_id": change.record_id,
            "outcome": outcome,
            "failure_class": failure_class,
        }
    ).model_dump(mode="json")


def _execute_test_binding(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed execution action to the shared execution service."""
    dto = cast(ExecuteTestBindingRequest, request).root
    result = execute_test_binding(
        context,
        dependencies.catalog(),
        UUID(dto.workspace_id),
        request_id=dto.request_id,
        binding_id=dto.binding_id,
        expected_revision=dto.expected_revision,
        evidence_id=dto.evidence_id,
        observed_at=dto.observed_at,
        timeout_s=dto.timeout_s,
    )
    return _execute_test_binding_reply(dto.action, result)


def _test_fix_analyze_payload(action: str, document: ProposalDocument) -> Mapping[str, object]:
    """Project one recorded proposal document into the fixed analyze reply.

    The reply carries the proposal identity plus the full eight bound values
    of the document, so the caller can hand ``proposal_digest`` straight to
    ``asgs_test_fix_apply``.
    """

    def modification(item: ProposalModification) -> dict[str, object]:
        return {
            "kind": item.kind,
            "auto_applicable": item.auto_applicable,
            "binding_delta": dict(item.binding_delta),
            "detail": item.detail,
        }

    return {
        "action": action,
        "proposal_id": document.proposal_id,
        "proposal_digest": document.proposal_digest,
        "binding_id": document.binding_id,
        "binding_revision": document.binding_revision,
        "resolved": document.resolved,
        "classification": document.classification,
        "modifications": [modification(item) for item in document.modifications],
        "source_commit": document.source_commit,
        "index_tree_or_digest": document.index_tree_or_digest,
        "worktree_fingerprint": document.worktree_fingerprint,
        "catalog_adapter_id": document.catalog_adapter_id,
        "catalog_adapter_version": document.catalog_adapter_version,
        "catalog_digest": document.catalog_digest,
        "history_scope": {
            "shallow": document.history_scope.shallow,
            "sparse": document.history_scope.sparse,
            "submodules_uninitialized": document.history_scope.submodules_uninitialized,
            "lfs_objects_missing": document.history_scope.lfs_objects_missing,
            "remote_refs_present": document.history_scope.remote_refs_present,
        },
        "step_findings": [
            {
                "step": item.step,
                "kind": item.kind,
                "modification": (
                    modification(item.modification) if item.modification is not None else None
                ),
                "detail": item.detail,
            }
            for item in document.step_findings
        ],
    }


def _test_fix_analyze(
    context: ProjectContext,
    request: ArgModelBase,
    _dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed analysis action to the shared TestFixer service.

    The analysis is strictly read-only against the repository; the recorded
    proposal lands under ``{state_root}/local/test_fix/proposals/`` (Git
    ignored) so the apply endpoint can consume its digest idempotently.
    """
    dto = cast(TestFixAnalyzeRequest, request).root
    opened = AsgsApplication.open(context.root)
    analysis = analyze_test_binding(context, opened, dto.binding_id)
    proposal_id = derive_mcp_transaction_id(UUID(dto.workspace_id), dto.request_id)
    # The proposal protocol declares settable members while the frozen
    # TestFixAnalysis only ever supplies reads; record_proposal never assigns.
    document = record_proposal(
        context.state_root,
        analysis,  # type: ignore[arg-type]
        proposal_id=proposal_id,
    )
    return TestFixAnalyzeReply.from_domain(
        _test_fix_analyze_payload(dto.action, document)
    ).model_dump(mode="json")


def _test_fix_apply(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed apply action to the shared TestFixer service.

    The apply re-checks every bound value (stale / head_changed) before the
    single mechanical TestBinding rewrite, so a forged proposal digest and a
    concurrent repository or record change all refuse with zero writes.
    """
    dto = cast(TestFixApplyRequest, request).root
    result = test_fix_apply(
        context,
        dependencies.catalog(),
        UUID(dto.workspace_id),
        request_id=dto.request_id,
        proposal_digest=dto.proposal_digest,
        expected_checkpoint=dto.expected_checkpoint,
    )
    if not result.changes:
        raise ValueError("test-fix apply committed no changes")
    change = result.changes[0]
    after = change.after_record
    if after is None or change.record_type != "TestBinding":
        raise ValueError("test-fix apply must commit one TestBinding update")
    proposal = read_proposal(
        context.state_root,
        derive_mcp_transaction_id(UUID(dto.workspace_id), dto.request_id),
    )
    return TestFixApplyReply.from_domain(
        {
            "action": dto.action,
            "transaction_id": result.transaction_id,
            "transaction_hash": result.transaction_hash,
            "recovered_transactions": result.recovered_transactions,
            "idempotent": result.idempotent,
            "changes": result.changes,
            "binding_id": after.record_id,
            "binding_revision": record_revision(after.data),
            "classification": proposal.classification,
        }
    ).model_dump(mode="json")


def _approval_view_payload(view: ApprovalView) -> dict[str, object]:
    """Project one ApprovalView into the fixed wire fields.

    ``stale`` is computed by the service, never stored; the projection
    deliberately omits the local-file timestamps and the soft
    ``subject_commit`` credential.
    """
    return {
        "id": view.id,
        "subject_type": view.subject_type,
        "subject_id": view.subject_id,
        "subject_digest": view.subject_digest,
        "state": view.state,
        "revision": view.revision,
        "stale": view.stale,
        "note": view.note,
    }


def _approval(
    context: ProjectContext,
    request: ArgModelBase,
    _dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed Approval tag to the Task 1 approval service.

    The write happens under the workspace write lock and lands only under
    ``{state_root}/local/approvals/``: no record command or v3 journal
    transaction is produced, so the reply carries the projected Approval
    state instead of a transaction identity.
    """
    dto = cast(ApprovalRequest, request).root
    local_store = LocalStore(context.state_root)
    if type(dto) is SetApprovalPendingDto:
        view = set_approval_pending(
            context,
            local_store,
            subject_type=dto.subject_type,
            subject_id=dto.subject_id,
            subject_commit=dto.subject_commit,
        )
    elif type(dto) is SetApprovalStateDto:
        view = set_approval_state(
            context,
            local_store,
            subject_type=dto.subject_type,
            subject_id=dto.subject_id,
            expected_revision=dto.expected_revision,
            state=dto.state,
            note=dto.note,
        )
    elif type(dto) is ResubmitStaleApprovalDto:
        view = resubmit_stale_approval(
            context,
            local_store,
            subject_type=dto.subject_type,
            subject_id=dto.subject_id,
            expected_revision=dto.expected_revision,
        )
    else:  # pragma: no cover - the discriminated request model closes this union.
        raise TypeError("unsupported MCP approval action")
    return ApprovalReply.from_domain(_approval_view_payload(view)).model_dump(mode="json")


def _approval_pending_list(
    context: ProjectContext,
    _request: ArgModelBase,
    _dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Project every current local Approval with its computed stale flag.

    Read-only: no workspace lock, no journal write, and no local revision
    change.
    """
    views = approval_pending_list(context, LocalStore(context.state_root))
    return ApprovalPendingListReply.from_domain(
        {"approvals": [_approval_view_payload(view) for view in views]}
    ).model_dump(mode="json")


def _todo_action_reply(
    action: TodoActionName,
    *,
    branch: str,
    dump_state: Literal["none", "dumped"],
    deque_revision: int,
    transaction_id: str | None,
    add_forbidden: bool,
    op_forbidden: bool,
    finished_count: int | None,
) -> Mapping[str, object]:
    """Return the stable local Todo lifecycle envelope.

    Both lifecycle operations commit one ordinary Task record update through
    the durable journal, so the envelope always carries the transaction
    identity; ``finished_count`` is present only for a dump.
    """
    return TodoActionReply(
        action=action,
        branch=branch,
        dump_state=dump_state,
        deque_revision=deque_revision,
        transaction_id=transaction_id,
        add_forbidden=add_forbidden,
        op_forbidden=op_forbidden,
        finished_count=finished_count,
    ).model_dump(mode="json")


def _todo_dump_finished(
    context: ProjectContext,
    dependencies: ToolDependencies,
    dto: TodoDumpFinishedRequestDto,
) -> Mapping[str, object]:
    """Dump one branch deque's finished trajectory into ``task.exec_traj``.

    The hard condition is an empty active deque with at least one finished
    item: the finished trajectory commits as one ordinary Task record update
    and the deque freezes (``add_forbidden`` / ``op_forbidden``).  A repeated
    dump replays the original result without rewriting anything.
    """
    result = dump_todo_finished(
        context,
        dependencies.catalog(),
        workspace_id=UUID(dto.workspace_id),
        request_id=dto.request_id,
        task_id=dto.task_id,
        expected_revision=dto.expected_revision,
        branch=dto.branch,
    )
    return _todo_action_reply(
        "todo_dump_finished",
        branch=result.branch,
        dump_state="dumped",
        deque_revision=result.deque_revision,
        transaction_id=result.transaction_id,
        add_forbidden=result.add_forbidden,
        op_forbidden=result.op_forbidden,
        finished_count=result.finished_count,
    )


def _todo_undo_finished(
    context: ProjectContext,
    dependencies: ToolDependencies,
    dto: TodoUndoFinishedRequestDto,
) -> Mapping[str, object]:
    """Undo a finished dump: strip ``task.exec_traj`` and unfreeze the deque.

    Only the append right is restored — finished items stay frozen forever.
    The unset commits as one ordinary Task record update; a repeated undo is
    the stable "nothing to undo" error.
    """
    result = undo_todo_finished(
        context,
        dependencies.catalog(),
        workspace_id=UUID(dto.workspace_id),
        request_id=dto.request_id,
        task_id=dto.task_id,
        expected_revision=dto.expected_revision,
        branch=dto.branch,
    )
    return _todo_action_reply(
        "todo_undo_finished",
        branch=result.branch,
        dump_state="none",
        deque_revision=result.deque_revision,
        transaction_id=result.transaction_id,
        add_forbidden=result.add_forbidden,
        op_forbidden=result.op_forbidden,
        finished_count=None,
    )


def _todo(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed Todo lifecycle tag to the branch deque service.

    The two lifecycle operations are the dump and its undo: both commit one
    ordinary Task record update through the durable journal (``exec_traj``
    set and unset) and both stay out of the core-actions editor union.  The
    seal entity is retired; the MCP revision exposes exactly the
    ``todo_dump_finished`` / ``todo_undo_finished`` endpoints.
    """
    dto = cast(TodoRequest, request).root
    if type(dto) is TodoDumpFinishedRequestDto:
        return _todo_dump_finished(context, dependencies, dto)
    if type(dto) is TodoUndoFinishedRequestDto:
        return _todo_undo_finished(context, dependencies, dto)
    # The discriminated request model closes this union before this handler.
    raise TypeError("unsupported MCP todo action")  # pragma: no cover


def _todo_list(
    context: ProjectContext,
    request: ArgModelBase,
    _dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Project one branch deque view for breakpoint recovery.

    Read-only: no workspace lock, no journal write, and no local revision
    change.  The v3 view exposes the gate flags (``add_forbidden`` /
    ``op_forbidden``), the dump mark, and the pure-append ``finished`` list
    alongside the active ``todos``.
    """
    dto = cast(TodoListRequestDto, request)
    view = branch_deque(context, branch=dto.branch)
    return TodoListReply.from_domain(
        {
            "branch": view.branch,
            "owner_branch": view.owner_branch,
            "add_forbidden": view.add_forbidden,
            "op_forbidden": view.op_forbidden,
            "dump_state": view.dump_state,
            "dumped_task_id": view.dumped_task_id,
            "deque_revision": view.deque_revision,
            "todos": [todo.to_data() for todo in view.todos],
            "finished": [todo.to_data() for todo in view.finished],
        }
    ).model_dump(mode="json")


def _todo_preview(
    context: ProjectContext,
    _request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Project the read-only preview of the legacy Git Todo migration.

    Read-only: no workspace lock, no journal write, and no local write of any
    kind.  The v1 ``todo`` records of the committed historical snapshot are
    the migration source (self-hosted carve-out) and stay readable only
    through this preview and the import.
    """
    result = preview_todo_migration(context, dependencies.catalog())
    return TodoPreviewReply.from_domain(
        {
            "total": result.total,
            "importable": result.importable,
            "rejected": result.rejected,
        }
    ).model_dump(mode="json")


def _todo_import(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Import the legacy Git todos into the local deque, idempotently.

    The formalized self-hosted carve-out write: validates the v1 ``todo``
    records of the committed historical snapshot, enqueues the valid ones
    into the local deque marked with the current branch owner, flips the
    ``migration.todo_imported`` flag, and replays the persisted original
    receipt on any repeated call without re-enqueueing.
    """
    dto = cast(TodoImportRequestDto, request)
    result = import_todo_migration(
        context,
        dependencies.catalog(),
        workspace_id=UUID(dto.workspace_id),
        request_id=dto.request_id,
    )
    return TodoImportReply.from_domain(
        {
            "request_id": result.request_id,
            "workspace_id": result.workspace_id,
            "total": result.total,
            "imported": result.imported,
            "rejected": result.rejected,
            "already_imported": result.already_imported,
        }
    ).model_dump(mode="json")


# ---------------------------------------------------------------------------
# Steer decisions (Phase 2 "steer 分类" slice)
# ---------------------------------------------------------------------------

_STEER_SUBJECT_RECORD_TYPES: dict[str, str] = {
    "plan": "Plan",
    "stage": "PlanStage",
    "task": "Task",
}

# The §2.4 ② transfer each decision commits through the execution service:
# retry reactivates the same subject (Task 2 recovery semantics), skip
# cancels the blocked optional Task.  ``replan`` / ``escalate`` record only.
_STEER_TRANSFER_ACTIONS: dict[tuple[str, str], ExecutionStatusAction] = {
    ("stage", "retry"): "start_stage",
    ("task", "retry"): "start_task",
    ("task", "skip"): "cancel_task",
}


@dataclass(frozen=True)
class SteerApplyOutcome:
    """One applied steer decision and its transfer outcome, if any."""

    steer: LocalSteer
    transaction_id: str | None = None
    after_status: str | None = None
    cleared_reason: str | None = None
    idempotent: bool = False


def _steer_subject_record(
    context: ProjectContext, subject_type: str, subject_id: str
) -> LoadedRecord:
    """Return the core record backing one steer subject, or refuse."""
    opened = AsgsApplication.open(context.root)
    record = opened.records.by_id.get(subject_id)
    if record is None or record.type != _STEER_SUBJECT_RECORD_TYPES[subject_type]:
        raise SteerError(
            ErrorCode.INVALID_RECORD,
            "Steer subject record does not exist.",
            details={"subject_type": subject_type, "subject_id": subject_id},
        )
    return record


def _steer_prior_state(record: LoadedRecord) -> str | None:
    """The subject's stuck state, or None when it is not steerable right now.

    ``blocked`` / ``rework_required`` are the only steerable states; the
    value becomes the steer record's ``prior_state`` and the transfer's
    source state.
    """
    status = record.data.get("status")
    if type(status) is not str or status not in ("blocked", "rework_required"):
        return None
    return status


def _not_stuck_error(subject_type: str, subject_id: str, status: object) -> SteerError:
    return SteerError(
        ErrorCode.INVALID_STATE_TRANSITION,
        "Steer subject is not blocked or rework_required.",
        details={"subject_type": subject_type, "subject_id": subject_id, "status": status},
    )


def _steer_decision_applicable(
    subject_type: str,
    prior_state: str,
    decision: str,
    record: LoadedRecord,
) -> bool:
    """The §2.4 ① decision × subject compatibility table, applied up front.

    This pre-check decides whether a decision carries a transfer so an
    incompatible decision cannot transfer anything; ``record_steer``
    re-validates the same table after the transfer as the authoritative
    gate.
    """
    if decision in ("replan", "escalate"):
        return True
    if decision == "retry":
        return subject_type != "plan"
    requirement = record.data.get("completion_requirement") if subject_type == "task" else None
    return subject_type == "task" and prior_state == "blocked" and requirement == "optional"


def steer_apply(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    local_store: LocalStore,
    *,
    subject_type: str,
    subject_id: str,
    decision: str,
    reason: str,
    request_id: str,
    expected_revision: int,
    workspace_id: UUID,
) -> SteerApplyOutcome:
    """Apply one steer decision: validate, transfer, then record (§2.4 ⑤).

    Shared by the MCP ``asgs_steer`` tool and the local core-actions editor
    transport so both boundaries behave identically.  The subject's stuck
    state comes from the live core record; the §2.4 ① table is checked
    before any transfer.  ``retry`` / ``skip`` then commit the transfer
    through the durable-first execution service (``start_stage`` /
    ``start_task`` / ``cancel_task``, the Task 2 recovery semantics) and only
    a committed transfer is followed by the LocalSteer append.  The same
    ``request_id`` runs the transfer, so an exact replay returns the original
    transaction and the original steer record without appending twice — even
    after the subject has recovered, because the journal replay is detected
    before the live-state check.
    """
    record = _steer_subject_record(context, subject_type, subject_id)
    transaction_id: str | None = None
    after_status: str | None = None
    cleared_reason: str | None = None
    idempotent = False
    prior_state = _steer_prior_state(record)
    if prior_state is None:
        # The subject is not stuck right now: the only valid request is an
        # exact replay of an already-committed transfer, whose journal entry
        # replays idempotently.  A never-committed request is rejected by the
        # transfer's own before-state check; record-only decisions never
        # apply to a non-stuck subject.
        if decision not in ("retry", "skip"):
            raise _not_stuck_error(subject_type, subject_id, record.data.get("status"))
        result = execution_status_action(
            context,
            catalog,
            workspace_id,
            request_id=request_id,
            action=_STEER_TRANSFER_ACTIONS[(subject_type, decision)],
            record_id=subject_id,
            expected_revision=expected_revision,
        )
        if not result.idempotent:  # pragma: no cover - a fresh transfer cannot commit here.
            raise _not_stuck_error(subject_type, subject_id, record.data.get("status"))
        original = _matching_steer_record(
            local_store,
            context.state_root,
            subject_type,
            subject_id,
            None,
            decision,
            reason,
        )
        if original is None:  # pragma: no cover - crash between transfer and record.
            raise _not_stuck_error(subject_type, subject_id, record.data.get("status"))
        replay_after, replay_cleared = _steer_transfer_outcome(
            result, subject_type, original.prior_state
        )
        return SteerApplyOutcome(
            steer=original,
            transaction_id=result.transaction_id,
            after_status=replay_after,
            cleared_reason=replay_cleared,
            idempotent=True,
        )
    if not _steer_decision_applicable(subject_type, prior_state, decision, record):
        raise SteerError(
            ErrorCode.INVALID_STATE_TRANSITION,
            "Steer decision is not applicable to this subject (decision_not_applicable).",
            details={
                "subject_type": subject_type,
                "subject_id": subject_id,
                "prior_state": prior_state,
                "decision": decision,
            },
        )
    if decision in ("retry", "skip"):
        result = execution_status_action(
            context,
            catalog,
            workspace_id,
            request_id=request_id,
            action=_STEER_TRANSFER_ACTIONS[(subject_type, decision)],
            record_id=subject_id,
            expected_revision=expected_revision,
        )
        transaction_id = result.transaction_id
        idempotent = result.idempotent
        after, cleared = _steer_transfer_outcome(result, subject_type, prior_state)
        after_status = after
        cleared_reason = cleared
        if idempotent:
            # The subject was re-stuck after the original transfer; the replay
            # returns the original steer record of this exact decision fact.
            original = _matching_steer_record(
                local_store,
                context.state_root,
                subject_type,
                subject_id,
                prior_state,
                decision,
                reason,
            )
            if original is not None:
                return SteerApplyOutcome(
                    steer=original,
                    transaction_id=transaction_id,
                    after_status=after_status,
                    cleared_reason=cleared_reason,
                    idempotent=True,
                )
    steer = record_steer(
        context,
        local_store,
        subject_type=subject_type,
        subject_id=subject_id,
        prior_state=prior_state,
        decision=decision,
        reason=reason,
    )
    return SteerApplyOutcome(
        steer=steer,
        transaction_id=transaction_id,
        after_status=after_status,
        cleared_reason=cleared_reason,
        idempotent=idempotent,
    )


def _steer_transfer_outcome(
    result: McpBundleCommitResult, subject_type: str, prior_state: str
) -> tuple[str, str | None]:
    """The committed after status and the reason field the transfer cleared.

    The cleared field is read from the durable after record: a recovery
    transfer removes the before state's reason field, so its absence there is
    the evidence that it was cleared — a plain cancel (skip) leaves the
    reason in place and reports ``None``.
    """
    if not result.changes:
        raise ValueError("steer transfer committed no changes")
    change = result.changes[0]
    after = change.after_record
    if after is None or change.record_type != _STEER_SUBJECT_RECORD_TYPES[subject_type]:
        raise ValueError("steer transfer must commit one subject update")
    status = after.data.get("status")
    if type(status) is not str:
        raise ValueError("steer transfer after record carries no status")
    reason_field = "blocked_reason" if prior_state == "blocked" else "rework_reason"
    cleared = reason_field if after.data.get(reason_field) is None else None
    return status, cleared


def _matching_steer_record(
    local_store: LocalStore,
    state_root: Path,
    subject_type: str,
    subject_id: str,
    prior_state: str | None,
    decision: str,
    reason: str,
) -> LocalSteer | None:
    """The earliest stored record of this exact decision fact, if any.

    An idempotent transfer replay reuses the original steer record: the
    earliest event with the same subject, decision, and reason is the
    original fact (``prior_state`` narrows the match when the live subject is
    still stuck and the before state is known).  A missing match means the
    transfer committed but the record was never appended (a crash between
    the two steps), which the caller surfaces as a non-stuck refusal.
    """
    events = SteerStore(local_store, state_root).list(
        subject_type=subject_type, subject_id=subject_id
    )
    for event in events:
        if event.decision != decision or event.reason != reason:
            continue
        if prior_state is not None and event.prior_state != prior_state:
            continue
        return event
    return None


def _steer_reply(outcome: SteerApplyOutcome) -> Mapping[str, object]:
    """Return the stable steer envelope with the optional transfer outcome."""
    payload: dict[str, object] = {"action": "steer_apply", "steer": outcome.steer}
    if outcome.transaction_id is not None:
        payload["transfer"] = {
            "transaction_id": outcome.transaction_id,
            "after_status": outcome.after_status,
            "cleared_reason": outcome.cleared_reason,
            "idempotent": outcome.idempotent,
        }
    return SteerReply.from_domain(payload).model_dump(mode="json")


def _steer_apply(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed steer decision to the shared steer application."""
    dto = cast(SteerApplyRequest, request).root
    outcome = steer_apply(
        context,
        dependencies.catalog(),
        LocalStore(context.state_root),
        subject_type=dto.subject_type,
        subject_id=dto.subject_id,
        decision=dto.decision,
        reason=dto.reason,
        request_id=dto.request_id,
        expected_revision=dto.expected_revision,
        workspace_id=UUID(dto.workspace_id),
    )
    return _steer_reply(outcome)


def _steer_classify(
    context: ProjectContext,
    request: ArgModelBase,
    _dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Suggest the deterministic steer decision for one stuck subject.

    Read-only: no workspace lock, no journal write, and no local revision
    change.  ``retry_count`` is the count of the subject's recorded ``retry``
    decisions (the rule 2 input).
    """
    dto = cast(SteerClassifyRequestDto, request)
    record = _steer_subject_record(context, dto.subject_type, dto.subject_id)
    prior_state = _steer_prior_state(record)
    if prior_state is None:
        raise _not_stuck_error(dto.subject_type, dto.subject_id, record.data.get("status"))
    local_store = LocalStore(context.state_root)
    views = steer_list(
        context, local_store, subject_type=dto.subject_type, subject_id=dto.subject_id
    )
    retry_count = sum(1 for view in views if view.decision == "retry")
    requirement = cast(
        str | None,
        record.data.get("completion_requirement") if dto.subject_type == "task" else None,
    )
    reason_field = "blocked_reason" if prior_state == "blocked" else "rework_reason"
    suggestion = classify_steer(
        dto.subject_type,
        prior_state,
        completion_requirement=requirement,
        reason_present=bool(record.data.get(reason_field)),
        retry_count=retry_count,
    )
    return SteerSuggestionReply.from_domain(
        {
            "subject_type": suggestion.subject_type,
            "subject_id": dto.subject_id,
            "current_state": suggestion.current_state,
            "reason_present": suggestion.reason_present,
            "retry_count": suggestion.retry_count,
            "suggested_decision": suggestion.suggested_decision,
            "available_decisions": suggestion.available_decisions,
            "basis": suggestion.basis,
        }
    ).model_dump(mode="json")


def _steer_list(
    context: ProjectContext,
    request: ArgModelBase,
    _dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """List recorded steer decisions, optionally filtered by subject.

    Read-only: no workspace lock, no journal write, and no local revision
    change.
    """
    dto = cast(SteerListRequestDto, request)
    views = steer_list(
        context,
        LocalStore(context.state_root),
        subject_type=dto.subject_type,
        subject_id=dto.subject_id,
    )
    return SteerListReply.from_domain({"steers": views}).model_dump(mode="json")


def _frontier_workspace(context: ProjectContext, catalog: WorkspaceCatalog) -> Workspace:
    """One catalog workspace of the exact project (the committed snapshot source)."""
    for workspace in catalog.list_all():
        if workspace.project_id == context.manifest.project_id:
            return workspace
    raise AsgsError(
        ErrorCode.WORKSPACE_NOT_FOUND,
        "ASGS workspace not found for the project frontier.",
        details={"project_id": str(context.manifest.project_id)},
    )


def _plan_ready_frontier(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Project the dependency-ready and entry-ready frontier of one Plan.

    Read-only: the frontier is computed over the committed snapshot with no
    workspace lock, no journal write, and no local revision change.
    ``extreme_parallel_enabled`` mirrors the project manifest's
    ``extreme_parallel`` capability (absent today → False); an extreme
    request against a manifest without the capability returns the ordinary
    frontier with ``false`` instead of an error — the command surface gates
    extreme execution (design §15.1).
    """
    dto = cast(PlanReadyFrontierRequest, request)
    workspace = _frontier_workspace(context, dependencies.catalog())
    snapshot = CommittedProjectSnapshotLoader().load(workspace)
    plan = snapshot.records.by_id.get(dto.plan_id)
    if plan is None or plan.type != "Plan":
        raise AsgsError(
            ErrorCode.RECORD_NOT_FOUND,
            "Plan does not exist in the committed snapshot.",
            details={"plan_id": dto.plan_id},
        )
    view = compute_ready_frontier(snapshot.records, dto.plan_id, mode=dto.mode)
    return PlanReadyFrontierReply.from_domain(
        {
            "plan_id": view.plan_id,
            "mode": view.mode,
            "extreme_parallel_enabled": bool(getattr(context.manifest, "extreme_parallel", False)),
            "plan_execution_status": view.plan_execution_status,
            "dependency_ready_stage_ids": view.dependency_ready_stage_ids,
            "ready_stage_ids": view.ready_stage_ids,
            "stages": tuple(
                {
                    "stage_id": stage.stage_id,
                    "dependency_ready": stage.dependency_ready,
                    "entry_ready": stage.entry_ready,
                    "blocked_dependency_ids": stage.blocked_dependency_ids,
                    "reason": stage.reason,
                }
                for stage in view.stages
            ),
            "graph_valid": view.graph_valid,
            "diagnostics": tuple(
                {
                    "code": diagnostic.code.value,
                    "reason": diagnostic.reason,
                    "plan_id": diagnostic.plan_id,
                    "stage_ids": diagnostic.stage_ids,
                    **(
                        {
                            "edge": {
                                "dependency_stage_id": diagnostic.edge.dependency_stage_id,
                                "dependent_stage_id": diagnostic.edge.dependent_stage_id,
                            }
                        }
                        if diagnostic.edge is not None
                        else {}
                    ),
                }
                for diagnostic in view.diagnostics
            ),
        }
    ).model_dump(mode="json")


def asgs_status(request: StatusRequest, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _status)


def asgs_query(request: QueryRequestDto, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _query)


def asgs_node(request: NodeRequest, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _node)


def asgs_explore(request: ExploreRequest, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _explore)


def asgs_audit_adoption(request: AuditRequest, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _audit_adoption)


def asgs_workspace_attach(request: AttachRequest, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _workspace_attach)


def asgs_agent_declare(
    request: AgentDeclareRequest, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _agent_declare)


def asgs_record_create(request: CreateRequest, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _record_create)


def asgs_create_requirement(
    request: CreateRequirementRequest, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _create_requirement)


def asgs_record_update(request: UpdateRequest, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _record_update)


def asgs_record_delete(request: DeleteRequest, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _record_delete)


def asgs_plan_bundle(request: PlanBundleRequest, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _plan_bundle)


def asgs_definition_lifecycle(
    request: DefinitionLifecycleRequest, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _definition_lifecycle)


def asgs_execution_status(
    request: ExecutionStatusRequest, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _execution_status)


def asgs_completion(request: CompletionRequest, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _completion)


def asgs_cancel_plan(request: CancelPlanRequest, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _cancel_plan)


def asgs_record_test_evidence(
    request: RecordTestEvidenceRequest, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _record_test_evidence)


def asgs_migrate_plan(
    request: MigratePlanRequest, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _migrate_plan)


def asgs_test_catalog(
    request: TestCatalogRequestDto, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _test_catalog)


def asgs_execute_test_binding(
    request: ExecuteTestBindingRequest, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _execute_test_binding)


def asgs_test_fix_analyze(
    request: TestFixAnalyzeRequest, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _test_fix_analyze)


def asgs_test_fix_apply(
    request: TestFixApplyRequest, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _test_fix_apply)


def asgs_test_case_migration_preview(
    request: TestCaseMigrationPreviewRequestDto, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _test_case_migration_preview)


def asgs_migrate_test_case(
    request: MigrateTestCaseRequest, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _migrate_test_case)


def asgs_recover_transactions(
    request: RecoverRequest, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _recover_transactions)


def asgs_architecture_query(
    request: ArchitectureQueryRequest, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _architecture_query)


def asgs_architecture_mutate(
    request: ArchitectureMutateRequest, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _architecture_mutate)


def asgs_approval(request: ApprovalRequest, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _approval)


def asgs_approval_pending_list(
    request: ApprovalPendingListRequestDto, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _approval_pending_list)


def asgs_todo(request: TodoRequest, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _todo)


def asgs_todo_list(request: TodoListRequestDto, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _todo_list)


def asgs_todo_preview(
    request: TodoPreviewRequestDto, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _todo_preview)


def asgs_todo_import(
    request: TodoImportRequestDto, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _todo_import)


def asgs_steer(request: SteerApplyRequest, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _steer_apply)


def asgs_steer_classify(
    request: SteerClassifyRequestDto, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _steer_classify)


def asgs_steer_list(request: SteerListRequestDto, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _steer_list)


def _start_frontier(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed whole-frontier activation to the shared scheduler."""
    dto = cast(StartFrontierRequest, request)
    result = start_frontier(
        context,
        dependencies.catalog(),
        UUID(dto.workspace_id),
        request_id=dto.request_id,
        plan_id=dto.plan_id,
        concurrency=dto.concurrency,
    )
    return StartFrontierReply(
        transaction_id=result.transaction_id,
        transaction_hash=result.transaction_hash,
        idempotent=result.idempotent,
        activated_stage_ids=result.activated_stage_ids,
        binding_results=tuple(
            StartFrontierBindingResultReply(
                stage_id=item.stage_id,
                binding_id=item.binding_id,
                evidence_id=item.evidence_id,
                outcome=item.outcome,
                failure_class=item.failure_class,
            )
            for item in result.binding_results
        ),
        empty_frontier=result.empty_frontier,
        errors=result.errors,
    ).model_dump(mode="json")


def asgs_plan_ready_frontier(
    request: PlanReadyFrontierRequest, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _plan_ready_frontier)


def asgs_start_frontier(
    request: StartFrontierRequest, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _start_frontier)


def _extreme_preparation_reply(
    action: ExtremeActionName,
    view: PreparationView,
) -> Mapping[str, object]:
    """Project one prepare/add-mock outcome without a transaction identity."""
    return ExtremeReply(
        action=action,
        preparation_id=view.preparation_id,
        revision=view.revision,
        status=view.status,
        mock_digests=view.mock_digests,
        worker_assignments=(),
    ).model_dump(mode="json")


def _extreme(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Translate one closed extreme scheduling tag to the B2/B3 services."""
    dto = cast(ExtremeRequest, request).root
    if type(dto) is ExtremePrepareRequestDto:
        view = extreme_prepare(
            context,
            LocalStore(context.state_root),
            plan_id=dto.plan_id,
            max_concurrent_agents=dto.max_concurrent_agents,
        )
        return _extreme_preparation_reply("extreme_prepare", view)
    if type(dto) is ExtremeAddMockRequestDto:
        view = extreme_add_mock(
            context,
            LocalStore(context.state_root),
            preparation_id=dto.preparation_id,
            consumer_stage_id=dto.consumer_stage_id,
            dependency_stage_id=dto.dependency_stage_id,
            payload=dict(dto.payload),
            contract_digest=dto.contract_digest,
        )
        return _extreme_preparation_reply("extreme_add_mock", view)
    if type(dto) is ExtremeStartRequestDto:
        result = extreme_start(
            context,
            dependencies.catalog(),
            UUID(dto.workspace_id),
            request_id=dto.request_id,
            plan_id=dto.plan_id,
            preparation_id=dto.preparation_id,
            expected_preparation_revision=dto.expected_preparation_revision,
            concurrency=dto.concurrency,
        )
        # The reply projects the preparation's post-action state (the start
        # advanced it under the lock); the frozen worker assignments are the
        # durable start action's own.
        store = ExtremePreparationStore(LocalStore(context.state_root), context.state_root)
        current = store.get_preparation(dto.preparation_id)
        if current is None:
            raise AsgsError(
                ErrorCode.INVALID_RECORD,
                "The extreme preparation is missing after the start.",
                details={"preparation_id": dto.preparation_id},
            )
        return ExtremeReply(
            action="extreme_start",
            preparation_id=result.preparation_id,
            revision=current.revision,
            status=current.status,
            mock_digests=current.mock_digests,
            worker_assignments=tuple(
                ExtremeWorkerAssignmentReply(
                    consumer_stage_id=assignment.consumer_stage_id,
                    status_before=assignment.status_before,
                    dependency_inputs=tuple(
                        ExtremeDependencyInputReply(
                            dependency_stage_id=item.dependency_stage_id,
                            source=item.source,
                            result_id=item.result_id,
                            mock_digest=item.mock_digest,
                            contract_digest=item.contract_digest,
                        )
                        for item in assignment.dependency_inputs
                    ),
                )
                for assignment in result.worker_assignments
            ),
            transaction_id=result.transaction_id,
            transaction_hash=result.transaction_hash,
            idempotent=result.idempotent,
            start_action_id=result.start_action_id,
            activated_stage_ids=result.activated_stage_ids,
            empty_frontier=result.empty_frontier,
            errors=result.errors,
        ).model_dump(mode="json")
    # The discriminated request model closes this union before this handler.
    raise TypeError("unsupported MCP extreme action")  # pragma: no cover


def _extreme_inspect(
    context: ProjectContext,
    request: ArgModelBase,
    _dependencies: ToolDependencies,
) -> Mapping[str, object]:
    """Project the read-only per-stage extreme gap classification.

    Against a manifest without the ``extreme_parallel`` capability the reply
    is the ``enabled=false`` marker (the UI hides the extreme view); the
    command surface gates extreme execution.  Read-only: no workspace lock,
    no journal write, and no local revision change.
    """
    dto = cast(ExtremeInspectRequest, request)
    if context.manifest.extreme_parallel is not True:
        return ExtremeInspectReply(
            plan_id=dto.plan_id,
            extreme_parallel_enabled=False,
            issues=(),
            mock_bindings=(),
        ).model_dump(mode="json")
    view = extreme_inspect(context, LocalStore(context.state_root), plan_id=dto.plan_id)
    if view is None:
        return ExtremeInspectReply(
            plan_id=dto.plan_id,
            extreme_parallel_enabled=True,
            issues=(),
            mock_bindings=(),
        ).model_dump(mode="json")
    return ExtremeInspectReply(
        plan_id=view.plan_id,
        extreme_parallel_enabled=True,
        preparation_id=view.preparation_id,
        status=view.status,
        issues=tuple(
            ExtremeInspectIssueReply(
                consumer_stage_id=issue.consumer_stage_id,
                dependency_stage_id=issue.dependency_stage_id,
                classification=issue.classification,
                kind=issue.kind,
                note=issue.note,
            )
            for issue in view.issues
        ),
        mock_bindings=tuple(
            ExtremeMockBindingReply(
                consumer_stage_id=consumer_stage_id,
                dependency_stage_id=binding.dependency_stage_id,
                mock_digest=binding.mock_digest,
                contract_digest=binding.contract_digest,
            )
            for (consumer_stage_id, _dependency_stage_id), binding in view.mock_bindings.items()
        ),
    ).model_dump(mode="json")


def asgs_extreme(request: ExtremeRequest, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _extreme)


def asgs_extreme_inspect(
    request: ExtremeInspectRequest, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _extreme_inspect)


def _worktree_not_found(worktree_id: WorktreeId | None) -> AsgsError:
    return AsgsError(
        ErrorCode.WORKTREE_NOT_FOUND,
        "ASGS worktree not found.",
        details={"worktree_id": worktree_id},
    )


def _catalog_entries(dependencies: ToolDependencies) -> dict[Path, Workspace]:
    """Read-only catalog projection keyed by resolved worktree root."""
    return {workspace.root: workspace for workspace in dependencies.catalog().list_all()}


def _worktree_entries(
    context: ProjectContext, dependencies: ToolDependencies
) -> tuple[WorktreeEntry, ...]:
    """Enumerate and enrich every worktree of the configured repository."""
    return project_entries(
        WorktreeEnumerator().enumerate(context.root),
        _catalog_entries(dependencies),
        main_root=context.root,
    )


def _worktree_entry_reply(entry: WorktreeEntry) -> WorktreeEntryReply:
    """Project one enriched entry into the fixed wire shape."""
    catalog = entry.catalog
    summary = entry.manifest_summary
    probe = entry.probe
    return WorktreeEntryReply(
        id=entry.id,
        path_abs=entry.path_abs,
        path_rel=entry.path_rel,
        branch=probe.branch,
        head_commit_id=probe.head_commit_id,
        detached=probe.detached,
        unborn=probe.unborn,
        locked=probe.locked,
        locked_reason=probe.locked_reason,
        prunable=probe.prunable,
        prunable_reason=probe.prunable_reason,
        catalog=(
            WorktreeCatalogReply(
                project_id=catalog.project_id,
                workspace_id=catalog.workspace_id,
                project_name=catalog.project_name,
            )
            if catalog is not None
            else None
        ),
        asgs=(
            WorktreeAsgsReply(
                controlled=True,
                manifest_present=summary is not None,
                branch_mode=entry.branch_mode,
                project_id=summary.project_id if summary is not None else None,
                project_name=summary.project_name if summary is not None else None,
                state_root=summary.state_root if summary is not None else None,
                engine_version=summary.engine_version if summary is not None else None,
            )
            if entry.controlled
            else None
        ),
        error=entry.error,
    )


def _worktree_list(
    context: ProjectContext,
    _request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    entries = _worktree_entries(context, dependencies)
    main = entries[0] if entries else None
    if main is None or main.id is None:  # pragma: no cover - the main block always parses
        raise _worktree_not_found(None)
    return WorktreeListReply(
        main_worktree_id=main.id,
        worktrees=tuple(_worktree_entry_reply(entry) for entry in entries),
    ).model_dump(mode="json")


def _worktree_query(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    dto = cast(WorktreeQueryRequestDto, request)
    entry = resolve_id(
        dto.worktree_id,
        _worktree_entries(context, dependencies),
        bound_id=dependencies.bound_worktree_id,
    )
    worktree_id = cast(WorktreeId, entry.id)  # resolve_id only matches entries by id
    service = WorktreeQueryService()
    committed = service.read(Path(entry.path_abs), worktree_id=worktree_id)
    return WorktreeQueryReply(
        worktree_id=worktree_id,
        path_abs=entry.path_abs,
        commit_id=committed.commit_id,
        branch=committed.branch,
        resource=dto.resource,
        payload=dict(service.resource(committed, dto.resource)),
        errors=tuple(
            {
                "reason": error.reason,
                "message": error.message,
                "details": dict(error.details),
            }
            for error in committed.errors
        ),
    ).model_dump(mode="json")


def asgs_worktree_list(
    request: WorktreeListRequest, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _worktree_list)


def asgs_worktree_query(
    request: WorktreeQueryRequestDto, dependencies: ToolDependencies
) -> CallToolResult:
    return invoke_business(request, dependencies, _worktree_query)


def _file_gateway(dependencies: ToolDependencies) -> FileGateway:
    """Return the process-fixed file gateway, failing closed when unwired."""
    gateway = dependencies.file_gateway
    if gateway is None:  # pragma: no cover - from_config always wires the gateway
        raise AsgsError(
            ErrorCode.FILE_GATEWAY_UNAVAILABLE,
            "File gateway is not configured for this process.",
            details={"operation": "file_gateway_missing"},
        )
    return gateway


def _file_open_write_target(dependencies: ToolDependencies, workspace_id: str) -> ProjectContext:
    """Resolve a file-open ``workspace_id`` to its target project context.

    ``asgs_file_open`` is self-addressed: the addressed workspace is the
    target, never the opened fixed root.  The catalog workspace's root is the
    target worktree; a non-ASGS root fails closed the same way write-target
    resolution does.
    """
    for workspace in dependencies.catalog().list_all():
        if str(workspace.workspace_id) == workspace_id:
            return load_project_context(workspace.root)
    raise AsgsError(
        ErrorCode.WORKSPACE_NOT_FOUND,
        "ASGS workspace not found.",
        details={"workspace_id": workspace_id, "operation": "file_gateway_write_plane"},
    )


def _file_open(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    dto = cast(FileOpenRequestDto, request)
    if dto.mode == "write":
        # One-time write-plane determination for the self-addressed write open
        # (plan section 3.4): judge the ``general`` plane against the addressed
        # workspace's branch mode exactly once; file_write/file_close never
        # re-judge (the handle was already admitted at open).
        target = _file_open_write_target(dependencies, dto.workspace_id)
        enforce_write_plane(dependencies, target, _file_open, dto)
    # Handler-level normalize keeps INVALID_REPO_PATH a domain error (plan
    # section 3.4): a pydantic field_validator would wrap AsgsError into a
    # pydantic validation envelope.  The gateway re-validates on open as
    # defense in depth.
    rel_path = normalize_repo_path(dto.rel_path)
    result = _file_gateway(dependencies).open(UUID(dto.workspace_id), rel_path, dto.mode)
    return FileOpenReply(handle_id=result.handle_id, size=result.size).model_dump(mode="json")


def _file_read(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    dto = cast(FileReadRequestDto, request)
    content = _file_gateway(dependencies).read(UUID(dto.workspace_id), dto.handle_id, dto.limit)
    # The gateway already validated strict UTF-8 (FILE_DECODE_ERROR otherwise);
    # strict decode here cannot fail.
    return FileReadReply(content=content.decode("utf-8")).model_dump(mode="json")


def _file_write(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    dto = cast(FileWriteRequestDto, request)
    written = _file_gateway(dependencies).write(
        UUID(dto.workspace_id), dto.handle_id, dto.content.encode("utf-8")
    )
    return FileWriteReply(bytes_written=written).model_dump(mode="json")


def _file_close(
    context: ProjectContext,
    request: ArgModelBase,
    dependencies: ToolDependencies,
) -> Mapping[str, object]:
    dto = cast(FileCloseRequestDto, request)
    _file_gateway(dependencies).close(UUID(dto.workspace_id), dto.handle_id)
    return FileCloseReply().model_dump(mode="json")


def asgs_file_open(request: FileOpenRequestDto, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _file_open)


def asgs_file_read(request: FileReadRequestDto, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _file_read)


def asgs_file_write(request: FileWriteRequestDto, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _file_write)


def asgs_file_close(request: FileCloseRequestDto, dependencies: ToolDependencies) -> CallToolResult:
    return invoke_business(request, dependencies, _file_close)


__all__ = [
    "SteerApplyOutcome",
    "ToolDependencies",
    "asgs_agent_declare",
    "asgs_approval",
    "asgs_approval_pending_list",
    "asgs_architecture_mutate",
    "asgs_architecture_query",
    "asgs_audit_adoption",
    "asgs_cancel_plan",
    "asgs_completion",
    "asgs_create_requirement",
    "asgs_definition_lifecycle",
    "asgs_execute_test_binding",
    "asgs_execution_status",
    "asgs_explore",
    "asgs_extreme",
    "asgs_extreme_inspect",
    "asgs_file_close",
    "asgs_file_open",
    "asgs_file_read",
    "asgs_file_write",
    "asgs_migrate_plan",
    "asgs_migrate_test_case",
    "asgs_node",
    "asgs_plan_bundle",
    "asgs_query",
    "asgs_record_create",
    "asgs_record_delete",
    "asgs_record_test_evidence",
    "asgs_record_update",
    "asgs_recover_transactions",
    "asgs_start_frontier",
    "asgs_status",
    "asgs_steer",
    "asgs_steer_classify",
    "asgs_steer_list",
    "asgs_test_case_migration_preview",
    "asgs_test_catalog",
    "asgs_test_fix_analyze",
    "asgs_test_fix_apply",
    "asgs_todo",
    "asgs_todo_import",
    "asgs_todo_list",
    "asgs_todo_preview",
    "asgs_workspace_attach",
    "asgs_worktree_list",
    "asgs_worktree_query",
    "invoke_business",
    "steer_apply",
]
