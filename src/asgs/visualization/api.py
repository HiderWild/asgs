"""Starlette routes for the local read-only visualization API."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
import hmac
import json
import secrets
from typing import Literal, cast
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ValidationError
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from asgs.application import AsgsApplication
from asgs.approval.models import ApprovalView
from asgs.approval.service import (
    resubmit_stale_approval,
    set_approval_pending,
    set_approval_state,
)
from asgs.cancellation.models import CancelPlanReply as DomainCancelPlanReply
from asgs.cancellation.service import cancel_plan
from asgs.commands import (
    CreateRecordCommand,
    DeleteRecordCommand,
    RecordBundleCommand,
    UpdateRecordCommand,
)
from asgs.core_records.completion_service import (
    complete_plan,
    complete_stage,
    complete_task,
    record_test_evidence,
)
from asgs.core_records.execution_service import execution_status_action
from asgs.core_records.service import (
    activate_contract,
    retire_agent_profile,
    retire_contract,
    retire_requirement,
    retire_test_case,
)
from asgs.errors import AsgsError, ErrorCode
from asgs.execution.apply import test_fix_apply
from asgs.execution.service import execute_test_binding
from asgs.local_store.store import LocalStore
from asgs.mcp.models import (
    ActivateContractRequestDto,
    AddPlanStageRequestDto,
    CancelPlanRequestDto,
    CompletePlanRequestDto,
    CompleteStageRequestDto,
    CompleteTaskRequestDto,
    CreatePlanWithStagesRequestDto,
    DeletePlanStageRequestDto,
    DeletePlanWithStagesRequestDto,
    ExecuteTestBindingRequestDto,
    ExecutionStatusActionDto,
    MigrateTestCaseRequestDto,
    RecordTestEvidenceRequestDto,
    ResubmitStaleApprovalDto,
    RetireAgentProfileRequestDto,
    RetireContractRequestDto,
    RetireRequirementRequestDto,
    RetireTestCaseRequestDto,
    SetApprovalPendingDto,
    SetApprovalStateDto,
    SteerApplyRequestDto,
    SteerRecordReply,
    SteerTransferReply,
    TestFixApplyRequestDto,
    UpdatePlanStructureRequestDto,
    execution_status_reason,
)
from asgs.mcp.tools import steer_apply
from asgs.migration.read_compat import reject_pruned_legacy_lowercase
from asgs.migration.test_case_migration import migrate_test_case
from asgs.plans.commands import (
    AddPlanStageCommand,
    CreatePlanWithStagesCommand,
    DeletePlanStageCommand,
    DeletePlanWithStagesCommand,
    UpdatePlanStructureCommand,
)
from asgs.plans.service import (
    add_plan_stage,
    create_plan_with_stages,
    delete_plan_stage,
    delete_plan_with_stages,
    update_plan_structure,
)
from asgs.project import ProjectContext, load_project_context
from asgs.records import effective_revision, thaw_json
from asgs.worktree.branch_mode import (
    WritePlane,
    enforce_plane,
    lifecycle_plane,
    record_plane,
)
from asgs.transactions.bundle_writer import McpBundleCommitResult, commit_mcp_record_bundle
from asgs.visualization.core_mutation_models import (
    CORE_STATIC_RECORD_TYPES,
    CoreApprovalResponse,
    CoreCancellationResponse,
    CoreMutationAction,
    CoreMutationActionName,
    CoreMutationChange,
    CoreRecordDefinition,
    CoreRecordsResponse,
    CoreMutationRequest,
    CoreMutationResponse,
    CoreSteerResponse,
    CreateRecordAction,
    DeleteRecordAction,
    UpdateRecordAction,
    WorkingTreeCorePlan,
    WorkingTreePlanStage,
)
from asgs.visualization.models import ErrorBody, ErrorResponse, Health, RepositoriesResponse
from asgs.visualization.models_v2 import (
    ErrorBodyV2,
    ErrorResponseV2,
    ServiceMetaV2,
    WriteTokenResponseV2,
)
from asgs.visualization.projection_v2 import project_core_plan_card, project_plan_stage_card
from asgs.visualization.service import VisualizationService
from asgs.visualization.service_v2 import VisualizationServiceV2
from asgs.workspaces import WorkspaceCatalog


_STREAM_RESOURCES = frozenset(
    {"overview", "project-structure", "plans", "todos", "tasks", "test-cases"}
)
_WRITE_TOKEN_PATH = "/api/v2/write-token"
_WRITE_TOKEN_HEADER = "x-asgs-write-token"
_WRITE_TOKEN_HEADER_BYTES = _WRITE_TOKEN_HEADER.encode("ascii")
_JSON_CONTENT_TYPE = "application/json"
_ALLOWED_CORS_METHODS = "GET, POST, OPTIONS"
_ALLOWED_CORS_HEADERS = "Content-Type, X-ASGS-Write-Token"


def _validate_ui_origin(ui_origin: str) -> str:
    """Accept one canonical HTTP loopback origin without a path or credentials."""
    if type(ui_origin) is not str or not ui_origin:
        raise ValueError("ui_origin must be a non-empty string")
    parsed = urlsplit(ui_origin)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "::1"}
        or parsed.port is None
        or not 1 <= parsed.port <= 65535
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("ui_origin must be an exact HTTP loopback origin with a port")
    canonical_host = f"[{parsed.hostname}]" if parsed.hostname == "::1" else parsed.hostname
    canonical = f"http://{canonical_host}:{parsed.port}"
    if ui_origin != canonical:
        raise ValueError("ui_origin must be canonical")
    return canonical


def _single_raw_origin(scope: Scope) -> bytes | None:
    """Return the one raw Origin value, rejecting ambiguous duplicate headers."""
    values = tuple(value for name, value in scope["headers"] if name.lower() == b"origin")
    if len(values) > 1:
        raise ValueError("Origin must be supplied at most once")
    return values[0] if values else None


def _single_raw_header(scope: Scope, name: bytes) -> bytes | None:
    """Return one exact raw header value; duplicates are never a credential value."""
    values = tuple(value for key, value in scope["headers"] if key.lower() == name)
    return values[0] if len(values) == 1 else None


class _ExactOriginCorsMiddleware:
    """Apply CORS only for the one editor origin; never reflect arbitrary origins."""

    def __init__(self, app: ASGIApp, ui_origin: str) -> None:
        self.app = app
        self.ui_origin = ui_origin

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        try:
            origin_bytes = _single_raw_origin(scope)
        except ValueError:
            origin_bytes = None
        headers = {key.lower(): value for key, value in scope["headers"]}
        if origin_bytes == self.ui_origin.encode("ascii") and scope["method"] == "OPTIONS":
            requested_method = headers.get(b"access-control-request-method")
            if requested_method in {b"GET", b"POST", b"OPTIONS"}:
                response_headers = [
                    (b"access-control-allow-origin", origin_bytes),
                    (b"access-control-allow-methods", _ALLOWED_CORS_METHODS.encode("ascii")),
                    (b"access-control-allow-headers", _ALLOWED_CORS_HEADERS.encode("ascii")),
                    (b"vary", b"Origin"),
                ]
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": response_headers,
                    }
                )
                await send({"type": "http.response.body", "body": b""})
                return

        async def send_with_cors(message: Message) -> None:
            if message["type"] == "http.response.start" and origin_bytes == self.ui_origin.encode(
                "ascii"
            ):
                response_headers = list(message.get("headers", []))
                response_headers.append((b"access-control-allow-origin", origin_bytes))
                response_headers.append((b"vary", b"Origin"))
                message["headers"] = response_headers
            await send(message)

        await self.app(scope, receive, send_with_cors)


def _model_response(model: BaseModel, status_code: int = 200) -> JSONResponse:
    return JSONResponse(model.model_dump(mode="json"), status_code=status_code)


def _error_response(
    *, code: str, message: str, details: object = None, status_code: int
) -> JSONResponse:
    return _model_response(
        ErrorResponse(error=ErrorBody(code=code, message=message, details=details)), status_code
    )


def _asgs_error_response(error: AsgsError) -> JSONResponse:
    status_code = 404 if error.code is ErrorCode.WORKSPACE_NOT_FOUND else 422
    return _error_response(
        code=error.code.value,
        message=str(error),
        details=error.details,
        status_code=status_code,
    )


def _error_response_v2(
    meta: ServiceMetaV2,
    *,
    code: str,
    message: str,
    details: object = None,
    status_code: int,
) -> JSONResponse:
    return _model_response(
        ErrorResponseV2(
            meta=meta,
            error=ErrorBodyV2(code=code, message=message, details=details),
        ),
        status_code,
    )


def _asgs_error_response_v2(error: AsgsError, meta: ServiceMetaV2) -> JSONResponse:
    if error.code in {
        ErrorCode.WORKSPACE_NOT_FOUND,
        ErrorCode.COMMITTED_ASGS_STATE_NOT_FOUND,
    }:
        status_code = 404
    elif error.code in {ErrorCode.GIT_HEAD_UNAVAILABLE, ErrorCode.GIT_HEAD_CHANGED}:
        status_code = 409
    elif error.code in {ErrorCode.WRITE_FORBIDDEN}:
        status_code = 403
    else:
        status_code = 422
    return _error_response_v2(
        meta,
        code=error.code.value,
        message=str(error),
        details=error.details,
        status_code=status_code,
    )


def _validation_error_response_v2(meta: ServiceMetaV2) -> JSONResponse:
    return _error_response_v2(
        meta,
        code=ErrorCode.INVALID_RECORD.value,
        message="Invalid ASGS record.",
        status_code=422,
    )


def _path_uuid(request: Request, name: str) -> UUID | None:
    value = request.path_params[name]
    try:
        return UUID(value)
    except (AttributeError, TypeError, ValueError):
        return None


def _core_mutation_change(
    *,
    operation: Literal["create", "update", "delete"],
    record_id: str,
    record_type: str,
    revision: int,
    state: Literal["present", "deleted"],
) -> CoreMutationChange:
    """Build one path-free durable after-state card for the local editor."""
    return CoreMutationChange(
        operation=operation,
        record_id=record_id,
        record_type=record_type,
        revision=revision,
        state=state,
    )


def _bundle_mutation_response(
    meta: ServiceMetaV2,
    *,
    action: CoreMutationActionName,
    result: McpBundleCommitResult,
) -> CoreMutationResponse:
    """Map high-level Plan/lifecycle durable changes without a raw bundle surface."""
    return CoreMutationResponse(
        meta=meta,
        action=action,
        transaction_id=result.transaction_id,
        transaction_hash=result.transaction_hash,
        recovered_transactions=tuple(result.recovered_transactions),
        idempotent=result.idempotent,
        committed_visible=False,
        changes=tuple(
            _core_mutation_change(
                operation=change.operation,
                record_id=change.record_id,
                record_type=change.record_type,
                revision=change.revision,
                state=change.state,
            )
            for change in result.changes
        ),
    )


def _approval_response(
    meta: ServiceMetaV2,
    *,
    action: Literal["set_approval_pending", "set_approval_state", "resubmit_stale_approval"],
    view: ApprovalView,
) -> CoreApprovalResponse:
    """Map one local Approval outcome without fabricated transaction identity."""
    return CoreApprovalResponse(
        meta=meta,
        action=action,
        id=view.id,
        subject_type=view.subject_type,
        subject_id=view.subject_id,
        subject_digest=view.subject_digest,
        state=view.state,
        revision=view.revision,
        stale=view.stale,
        note=view.note,
    )


def _cancellation_response(
    meta: ServiceMetaV2,
    *,
    reply: DomainCancelPlanReply,
) -> CoreCancellationResponse:
    """Map one durable cancellation outcome without exposing the raw bundle."""
    return CoreCancellationResponse(
        meta=meta,
        action="cancel_plan",
        transaction_id=reply.transaction_id,
        action_id=reply.action_id,
        status=reply.status,
        cancelled_count=reply.cancelled_count,
        idempotent=reply.idempotent,
    )


def _generic_record_bundle(
    command: CreateRecordCommand | UpdateRecordCommand | DeleteRecordCommand,
    *,
    command_name: Literal["core_record_create", "core_record_update", "core_record_delete"],
) -> RecordBundleCommand:
    """Wrap one ordinary core record command in a server-owned V3 action.

    The fixed command name and the inner command's concrete operation, type,
    ID, expected revision, and fields jointly form the durable bundle
    fingerprint.  No actor, raw mutation list, repository path, or YAML enters
    this local transport boundary.
    """
    return RecordBundleCommand(
        workspace_id=command.workspace_id,
        request_id=command.request_id,
        command_name=command_name,
        commands=(command,),
    )


def _domain_action_data(action: BaseModel, workspace_id: UUID) -> dict[str, object]:
    """Rebuild a domain command from a fresh plain action mapping.

    The local action model is frozen, but ``model_copy`` can still fabricate
    invalid nested values in Python callers.  Each branch therefore feeds a
    fresh mapping to its established domain command model rather than trusting
    the input model instance as a domain value.
    """
    data: dict[str, object] = {}
    for key, value in action.model_dump(mode="python", exclude_unset=True).items():
        if key != "action":
            data[key] = value
    data["workspace_id"] = workspace_id
    return data


def _invalid_core_action_workspace(
    *,
    expected_workspace_id: UUID,
    supplied_workspace_id: UUID,
) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_WORKSPACE,
        "Invalid ASGS workspace identity.",
        details={
            "operation": "core_actions",
            "expected_workspace_id": str(expected_workspace_id),
            "supplied_workspace_id": str(supplied_workspace_id),
        },
    )


def _core_action_context(
    catalog: WorkspaceCatalog,
    *,
    project_id: UUID,
    workspace_id: UUID,
    action_workspace_id: str,
) -> ProjectContext:
    """Resolve the route's exact catalog workspace without accepting a root from JSON."""
    supplied_workspace_id = UUID(action_workspace_id)
    if supplied_workspace_id != workspace_id:
        raise _invalid_core_action_workspace(
            expected_workspace_id=workspace_id,
            supplied_workspace_id=supplied_workspace_id,
        )
    workspace = catalog.get(project_id, workspace_id)
    context = load_project_context(workspace.root)
    if context.manifest.project_id != project_id:
        raise AsgsError(
            ErrorCode.INVALID_WORKSPACE,
            "Invalid ASGS workspace identity.",
            details={"operation": "core_actions_project_identity"},
        )
    return context


def _working_tree_core_records(
    catalog: WorkspaceCatalog,
    *,
    project_id: UUID,
    workspace_id: UUID,
    meta: ServiceMetaV2,
) -> CoreRecordsResponse:
    """Read current core cards only after the selected route identity is valid."""
    workspace = catalog.get(project_id, workspace_id)
    application = AsgsApplication.open(workspace.root)
    if application.context.manifest.project_id != project_id:
        raise AsgsError(
            ErrorCode.INVALID_WORKSPACE,
            "Invalid ASGS workspace identity.",
            details={"operation": "core_records_project_identity"},
        )
    reject_pruned_legacy_lowercase(application.records)

    definitions: list[CoreRecordDefinition] = []
    plans: list[WorkingTreeCorePlan] = []
    stages: list[WorkingTreePlanStage] = []
    for record in application.records.by_id.values():
        revision = effective_revision(record.data)
        if record.type == "Plan":
            plan_card = project_core_plan_card(record)
            plans.append(
                WorkingTreeCorePlan(
                    id=plan_card.id,
                    summary=plan_card.summary,
                    description=plan_card.description,
                    requirement_ids=plan_card.requirement_ids,
                    execution_status=plan_card.execution_status,
                    revision=revision,
                )
            )
            continue
        if record.type == "PlanStage":
            stage_card = project_plan_stage_card(record)
            stages.append(
                WorkingTreePlanStage(
                    id=stage_card.id,
                    plan_id=stage_card.plan_id,
                    ordinal=stage_card.ordinal,
                    summary=stage_card.summary,
                    description=stage_card.description,
                    status=stage_card.status,
                    depends_on_stage_ids=stage_card.depends_on_stage_ids,
                    speculative_start_forbidden=stage_card.speculative_start_forbidden,
                    revision=revision,
                )
            )
            continue
        if record.type not in CORE_STATIC_RECORD_TYPES:
            continue
        fields = thaw_json(record.data)
        if type(fields) is not dict:  # pragma: no cover - LoadedRecord data is a mapping.
            raise TypeError("loaded record data must thaw to a dictionary")
        fields.pop("id", None)
        fields.pop("type", None)
        fields.pop("_meta", None)
        definitions.append(
            CoreRecordDefinition.model_validate(
                {
                    "record_id": record.record_id,
                    "record_type": record.type,
                    "revision": revision,
                    "fields": fields,
                }
            )
        )
    return CoreRecordsResponse(
        meta=meta,
        workspace_id=workspace_id,
        definitions=tuple(
            sorted(
                definitions, key=lambda definition: (definition.record_type, definition.record_id)
            )
        ),
        plans=tuple(sorted(plans, key=lambda plan: plan.id)),
        stages=tuple(sorted(stages, key=lambda stage: (stage.plan_id, stage.ordinal, stage.id))),
    )


# One core action maps to the same resource plane the MCP write tools enforce
# (``branch_mode._PLANE_RULES``), so the visualization write surface and the
# MCP face reject the same actions under the same branch mode (write-addressing
# plan T1).  Generic record create/update/delete and the static-definition
# lifecycle dispatch by their payload exactly like the MCP record and lifecycle
# handlers; the remaining actions are closed single-plane actions.
_CORE_ACTION_PLANES: Mapping[str, WritePlane | Callable[[CoreMutationAction], WritePlane]] = {
    "create_record": record_plane,
    "update_record": record_plane,
    "delete_record": record_plane,
    "retire_requirement": lifecycle_plane,
    "retire_agent_profile": lifecycle_plane,
    "retire_test_case": lifecycle_plane,
    "activate_contract": lifecycle_plane,
    "retire_contract": lifecycle_plane,
    "create_plan_with_stages": "planning",
    "add_plan_stage": "planning",
    "update_plan_structure": "planning",
    "delete_plan_stage": "planning",
    "delete_plan_with_stages": "planning",
    "migrate_test_case": "planning",
    "set_approval_pending": "planning",
    "set_approval_state": "planning",
    "resubmit_stale_approval": "planning",
    "start_plan": "execution",
    "pause_plan": "execution",
    "resume_plan": "execution",
    "block_plan": "execution",
    "start_stage": "execution",
    "pause_stage": "execution",
    "resume_stage": "execution",
    "block_stage": "execution",
    "rework_stage": "execution",
    "cancel_stage": "execution",
    "cancel_plan": "execution",
    "start_task": "execution",
    "pause_task": "execution",
    "resume_task": "execution",
    "block_task": "execution",
    "rework_task": "execution",
    "cancel_task": "execution",
    "complete_task": "execution",
    "complete_stage": "execution",
    "complete_plan": "execution",
    "record_test_evidence": "execution",
    "execute_test_binding": "execution",
    "test_fix_apply": "execution",
    "steer_apply": "execution",
}


def plane_for_core_action(dto: CoreMutationAction) -> WritePlane:
    """Resolve one local core action to the branch-mode resource plane."""
    rule = _CORE_ACTION_PLANES[dto.action]
    if callable(rule):
        return rule(dto)
    return rule


def _dispatch_core_action(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    request: CoreMutationRequest,
    meta: ServiceMetaV2,
) -> CoreMutationResponse | CoreApprovalResponse | CoreCancellationResponse | CoreSteerResponse:
    """Drive only the established generic, Plan, lifecycle, and cancellation services."""
    dto = request.root
    enforce_plane(
        context,
        plane_for_core_action(dto),
        operation_name=dto.action,
        details={"surface": "visualization", "operation": "core_actions"},
    )
    workspace_id = UUID(dto.workspace_id)

    if type(dto) is CreateRecordAction:
        command_data = _domain_action_data(dto, workspace_id)
        command_data["operation"] = "create"
        create_command = CreateRecordCommand.model_validate(command_data)
        result = commit_mcp_record_bundle(
            context,
            catalog,
            _generic_record_bundle(create_command, command_name="core_record_create"),
        )
        return _bundle_mutation_response(meta, action=dto.action, result=result)
    if type(dto) is UpdateRecordAction:
        command_data = _domain_action_data(dto, workspace_id)
        command_data["operation"] = "update"
        update_command = UpdateRecordCommand.model_validate(command_data)
        result = commit_mcp_record_bundle(
            context,
            catalog,
            _generic_record_bundle(update_command, command_name="core_record_update"),
        )
        return _bundle_mutation_response(meta, action=dto.action, result=result)
    if type(dto) is DeleteRecordAction:
        command_data = _domain_action_data(dto, workspace_id)
        command_data["operation"] = "delete"
        delete_command = DeleteRecordCommand.model_validate(command_data)
        result = commit_mcp_record_bundle(
            context,
            catalog,
            _generic_record_bundle(delete_command, command_name="core_record_delete"),
        )
        return _bundle_mutation_response(meta, action=dto.action, result=result)

    if type(dto) is CreatePlanWithStagesRequestDto:
        create_plan_command = CreatePlanWithStagesCommand.model_validate(
            _domain_action_data(dto, workspace_id)
        )
        result = create_plan_with_stages(context, catalog, create_plan_command)
        return _bundle_mutation_response(meta, action=create_plan_command.action, result=result)
    if type(dto) is AddPlanStageRequestDto:
        add_stage_command = AddPlanStageCommand.model_validate(
            _domain_action_data(dto, workspace_id)
        )
        result = add_plan_stage(context, catalog, add_stage_command)
        return _bundle_mutation_response(meta, action=add_stage_command.action, result=result)
    if type(dto) is UpdatePlanStructureRequestDto:
        update_plan_command = UpdatePlanStructureCommand.model_validate(
            _domain_action_data(dto, workspace_id)
        )
        result = update_plan_structure(context, catalog, update_plan_command)
        return _bundle_mutation_response(meta, action=update_plan_command.action, result=result)
    if type(dto) is DeletePlanStageRequestDto:
        delete_stage_command = DeletePlanStageCommand.model_validate(
            _domain_action_data(dto, workspace_id)
        )
        result = delete_plan_stage(context, catalog, delete_stage_command)
        return _bundle_mutation_response(meta, action=delete_stage_command.action, result=result)
    if type(dto) is DeletePlanWithStagesRequestDto:
        delete_plan_command = DeletePlanWithStagesCommand.model_validate(
            _domain_action_data(dto, workspace_id)
        )
        result = delete_plan_with_stages(context, catalog, delete_plan_command)
        return _bundle_mutation_response(meta, action=delete_plan_command.action, result=result)

    if type(dto) is RetireRequirementRequestDto:
        result = retire_requirement(
            context,
            catalog,
            workspace_id,
            request_id=dto.request_id,
            requirement_id=dto.record_id,
            expected_revision=dto.expected_revision,
        )
        return _bundle_mutation_response(meta, action=dto.action, result=result)
    if type(dto) is RetireAgentProfileRequestDto:
        result = retire_agent_profile(
            context,
            catalog,
            workspace_id,
            request_id=dto.request_id,
            profile_id=dto.record_id,
            expected_revision=dto.expected_revision,
        )
        return _bundle_mutation_response(meta, action=dto.action, result=result)
    if type(dto) is RetireTestCaseRequestDto:
        result = retire_test_case(
            context,
            catalog,
            workspace_id,
            request_id=dto.request_id,
            test_case_id=dto.record_id,
            expected_revision=dto.expected_revision,
        )
        return _bundle_mutation_response(meta, action=dto.action, result=result)
    if type(dto) is ActivateContractRequestDto:
        result = activate_contract(
            context,
            catalog,
            workspace_id,
            request_id=dto.request_id,
            contract_id=dto.record_id,
            expected_revision=dto.expected_revision,
        )
        return _bundle_mutation_response(meta, action=dto.action, result=result)
    if type(dto) is RetireContractRequestDto:
        result = retire_contract(
            context,
            catalog,
            workspace_id,
            request_id=dto.request_id,
            contract_id=dto.record_id,
            expected_revision=dto.expected_revision,
        )
        return _bundle_mutation_response(meta, action=dto.action, result=result)

    if isinstance(dto, ExecutionStatusActionDto):
        result = execution_status_action(
            context,
            catalog,
            workspace_id,
            request_id=dto.request_id,
            action=dto.action,
            record_id=dto.record_id,
            expected_revision=dto.expected_revision,
            reason=execution_status_reason(dto),
        )
        return _bundle_mutation_response(meta, action=dto.action, result=result)

    # Cancellation is a two-phase CancellationAction: the same service that
    # the MCP endpoint uses, replying with the cancellation envelope (action
    # status and cancelled-member count) instead of a generic bundle reply.
    if type(dto) is CancelPlanRequestDto:
        reply = cancel_plan(
            context,
            catalog,
            LocalStore(context.state_root),
            workspace_id,
            request_id=dto.request_id,
            plan_id=dto.plan_id,
            expected_revision=dto.expected_revision,
            expected_head=dto.expected_head,
        )
        return _cancellation_response(meta, reply=reply)

    if isinstance(dto, CompleteTaskRequestDto):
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
        return _bundle_mutation_response(meta, action=dto.action, result=result)
    if isinstance(dto, CompleteStageRequestDto):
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
        return _bundle_mutation_response(meta, action=dto.action, result=result)
    if isinstance(dto, CompletePlanRequestDto):
        result = complete_plan(
            context,
            catalog,
            workspace_id,
            request_id=dto.request_id,
            plan_id=dto.plan_id,
            expected_revision=dto.expected_revision,
        )
        return _bundle_mutation_response(meta, action=dto.action, result=result)
    if isinstance(dto, RecordTestEvidenceRequestDto):
        result = record_test_evidence(
            context,
            catalog,
            workspace_id,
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
        return _bundle_mutation_response(meta, action=dto.action, result=result)
    if isinstance(dto, ExecuteTestBindingRequestDto):
        result = execute_test_binding(
            context,
            catalog,
            workspace_id,
            request_id=dto.request_id,
            binding_id=dto.binding_id,
            expected_revision=dto.expected_revision,
            evidence_id=dto.evidence_id,
            observed_at=dto.observed_at,
            timeout_s=dto.timeout_s,
        )
        return _bundle_mutation_response(meta, action=dto.action, result=result)
    if isinstance(dto, TestFixApplyRequestDto):
        # TestBinding repair is a closed action: the same service the MCP
        # endpoint uses, driven only by the recorded proposal digest and the
        # product checkpoint — never by raw path or field patches.
        result = test_fix_apply(
            context,
            catalog,
            workspace_id,
            request_id=dto.request_id,
            proposal_digest=dto.proposal_digest,
            expected_checkpoint=dto.expected_checkpoint,
        )
        return _bundle_mutation_response(meta, action=dto.action, result=result)
    if isinstance(dto, MigrateTestCaseRequestDto):
        conversion = migrate_test_case(
            context,
            catalog,
            workspace_id=workspace_id,
            request_id=dto.request_id,
            test_case_id=dto.test_case_id,
        )
        # The per-item conversion result carries the same durable identity and
        # changes without a separately reported recovery list (its replay and
        # recovery are handled inside the service), mirroring the MCP reply.
        return CoreMutationResponse(
            meta=meta,
            action=dto.action,
            transaction_id=conversion.transaction_id,
            transaction_hash=conversion.transaction_hash,
            recovered_transactions=(),
            idempotent=conversion.idempotent,
            committed_visible=False,
            changes=tuple(
                _core_mutation_change(
                    operation=change.operation,
                    record_id=change.record_id,
                    record_type=change.record_type,
                    revision=change.revision,
                    state=change.state,
                )
                for change in conversion.changes
            ),
        )

    # Approval is a local object: the three closed members dispatch to the
    # same Task 1 service and reply with the projected Approval state, never
    # a durable transaction identity (no journal write happens).
    if isinstance(dto, SetApprovalPendingDto):
        view = set_approval_pending(
            context,
            LocalStore(context.state_root),
            subject_type=dto.subject_type,
            subject_id=dto.subject_id,
            subject_commit=dto.subject_commit,
        )
        return _approval_response(meta, action=dto.action, view=view)
    if isinstance(dto, SetApprovalStateDto):
        view = set_approval_state(
            context,
            LocalStore(context.state_root),
            subject_type=dto.subject_type,
            subject_id=dto.subject_id,
            expected_revision=dto.expected_revision,
            state=dto.state,
            note=dto.note,
        )
        return _approval_response(meta, action=dto.action, view=view)
    if isinstance(dto, ResubmitStaleApprovalDto):
        view = resubmit_stale_approval(
            context,
            LocalStore(context.state_root),
            subject_type=dto.subject_type,
            subject_id=dto.subject_id,
            expected_revision=dto.expected_revision,
        )
        return _approval_response(meta, action=dto.action, view=view)

    # Steer decisions are local records; retry / skip additionally transfer
    # through the ordinary execution-status command.  The same shared
    # application the MCP tool uses keeps both transports identical.
    if type(dto) is SteerApplyRequestDto:
        outcome = steer_apply(
            context,
            catalog,
            LocalStore(context.state_root),
            subject_type=dto.subject_type,
            subject_id=dto.subject_id,
            decision=dto.decision,
            reason=dto.reason,
            request_id=dto.request_id,
            expected_revision=dto.expected_revision,
            workspace_id=workspace_id,
        )
        transfer: SteerTransferReply | None = None
        if outcome.transaction_id is not None:
            transfer = SteerTransferReply(
                transaction_id=outcome.transaction_id,
                after_status=cast(str, outcome.after_status),
                cleared_reason=outcome.cleared_reason,
                idempotent=outcome.idempotent,
            )
        return CoreSteerResponse(
            meta=meta,
            action="steer_apply",
            steer=SteerRecordReply.from_domain(outcome.steer),
            transfer=transfer,
        )
    raise TypeError("unsupported constrained local core action")  # pragma: no cover


def create_app(
    catalog: WorkspaceCatalog,
    *,
    service_v2: VisualizationServiceV2 | None = None,
    ui_origin: str = "http://127.0.0.1:8125",
) -> ASGIApp:
    """Build the local API backed by the supplied workspace catalog."""
    configured_ui_origin = _validate_ui_origin(ui_origin)
    write_token = secrets.token_urlsafe(32)
    write_token_bytes = write_token.encode("ascii")
    service = VisualizationService(catalog)
    v2 = service_v2 if service_v2 is not None else VisualizationServiceV2(catalog)

    def security_error(code: str, message: str, status_code: int) -> JSONResponse:
        return _error_response_v2(
            v2.meta,
            code=code,
            message=message,
            status_code=status_code,
        )

    def origin_is_allowed(request: Request) -> bool:
        try:
            origin = _single_raw_origin(request.scope)
        except ValueError:
            return False
        return origin is None or origin == configured_ui_origin.encode("ascii")

    def valid_write_token(request: Request) -> bool:
        supplied = _single_raw_header(request.scope, _WRITE_TOKEN_HEADER_BYTES)
        return supplied is not None and hmac.compare_digest(supplied, write_token_bytes)

    def has_json_content_type(request: Request) -> bool:
        content_type = request.headers.get("content-type")
        return (
            content_type is not None
            and content_type.split(";", 1)[0].strip().lower() == _JSON_CONTENT_TYPE
        )

    async def health(_request: Request) -> Response:
        return _model_response(Health())

    async def repositories(_request: Request) -> Response:
        try:
            return _model_response(RepositoriesResponse(repositories=service.repositories()))
        except AsgsError as error:
            return _asgs_error_response(error)

    async def overview(request: Request) -> Response:
        project_id = _path_uuid(request, "project_id")
        workspace_id = _path_uuid(request, "workspace_id")
        if project_id is None or workspace_id is None:
            return _error_response(
                code="invalid_uuid",
                message="project_id and workspace_id must be valid UUIDs.",
                details={
                    "project_id": request.path_params["project_id"],
                    "workspace_id": request.path_params["workspace_id"],
                },
                status_code=400,
            )
        try:
            return _model_response(service.overview(project_id, workspace_id))
        except AsgsError as error:
            return _asgs_error_response(error)

    async def health_v2(_request: Request) -> Response:
        return _model_response(v2.health())

    async def repositories_v2(_request: Request) -> Response:
        try:
            return _model_response(await run_in_threadpool(v2.repositories))
        except AsgsError as error:
            return _asgs_error_response_v2(error, v2.meta)
        except ValidationError:
            return _validation_error_response_v2(v2.meta)

    async def selected_v2(
        request: Request,
        project: Callable[[UUID, UUID], BaseModel],
    ) -> Response:
        project_id = _path_uuid(request, "project_id")
        workspace_id = _path_uuid(request, "workspace_id")
        if project_id is None or workspace_id is None:
            return _error_response_v2(
                v2.meta,
                code="invalid_uuid",
                message="project_id and workspace_id must be valid UUIDs.",
                details={
                    "project_id": request.path_params["project_id"],
                    "workspace_id": request.path_params["workspace_id"],
                },
                status_code=400,
            )
        try:
            return _model_response(await run_in_threadpool(project, project_id, workspace_id))
        except AsgsError as error:
            return _asgs_error_response_v2(error, v2.meta)
        except ValidationError:
            return _validation_error_response_v2(v2.meta)

    async def overview_v2(request: Request) -> Response:
        return await selected_v2(request, v2.overview)

    async def project_structure_v2(request: Request) -> Response:
        return await selected_v2(request, v2.project_structure)

    async def definitions_v2(request: Request) -> Response:
        return await selected_v2(request, v2.definitions)

    async def core_records_v2(request: Request) -> Response:
        """Return current working-tree static definitions for the constrained local editor."""
        project_id = _path_uuid(request, "project_id")
        workspace_id = _path_uuid(request, "workspace_id")
        if project_id is None or workspace_id is None:
            return _error_response_v2(
                v2.meta,
                code="invalid_uuid",
                message="project_id and workspace_id must be valid UUIDs.",
                details={
                    "project_id": request.path_params["project_id"],
                    "workspace_id": request.path_params["workspace_id"],
                },
                status_code=400,
            )
        try:
            result = await run_in_threadpool(
                _working_tree_core_records,
                catalog,
                project_id=project_id,
                workspace_id=workspace_id,
                meta=v2.meta,
            )
            return _model_response(result)
        except AsgsError as error:
            return _asgs_error_response_v2(error, v2.meta)
        except ValidationError:
            return _validation_error_response_v2(v2.meta)

    async def plans_v2(request: Request) -> Response:
        return await selected_v2(request, v2.plans)

    async def todos_v2(request: Request) -> Response:
        return await selected_v2(request, v2.todos)

    async def tasks_v2(request: Request) -> Response:
        return await selected_v2(request, v2.tasks)

    async def test_cases_v2(request: Request) -> Response:
        return await selected_v2(request, v2.test_cases)

    async def architecture_v2(request: Request) -> Response:
        return await selected_v2(request, v2.architecture)

    async def write_token_v2(request: Request) -> Response:
        if not origin_is_allowed(request):
            return security_error(
                "origin_forbidden",
                "Origin is not allowed for local core actions.",
                403,
            )
        response = _model_response(WriteTokenResponseV2(meta=v2.meta, write_token=write_token))
        response.headers["Cache-Control"] = "no-store"
        return response

    async def core_actions_v2(request: Request) -> Response:
        """Authenticate, close, and dispatch one constrained local editor action."""
        if not origin_is_allowed(request):
            return security_error(
                "origin_forbidden",
                "Origin is not allowed for local core actions.",
                403,
            )
        if not valid_write_token(request):
            return security_error(
                "write_token_invalid",
                "Local core-action write token is invalid.",
                403,
            )
        if not has_json_content_type(request):
            return security_error(
                "invalid_content_type",
                "Core actions require Content-Type application/json.",
                415,
            )
        try:
            payload = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return security_error(
                "invalid_core_action",
                "Invalid constrained core action request.",
                422,
            )
        try:
            action = CoreMutationRequest.model_validate(payload)
        except ValidationError:
            return security_error(
                "invalid_core_action",
                "Invalid constrained core action request.",
                422,
            )
        project_id = _path_uuid(request, "project_id")
        workspace_id = _path_uuid(request, "workspace_id")
        if project_id is None or workspace_id is None:
            return _error_response_v2(
                v2.meta,
                code="invalid_uuid",
                message="project_id and workspace_id must be valid UUIDs.",
                details={
                    "project_id": request.path_params["project_id"],
                    "workspace_id": request.path_params["workspace_id"],
                },
                status_code=400,
            )
        try:
            context = _core_action_context(
                catalog,
                project_id=project_id,
                workspace_id=workspace_id,
                action_workspace_id=action.root.workspace_id,
            )
            result = await run_in_threadpool(
                _dispatch_core_action, context, catalog, action, v2.meta
            )
            return _model_response(result)
        except AsgsError as error:
            return _asgs_error_response_v2(error, v2.meta)
        except ValidationError:
            return security_error(
                "invalid_core_action",
                "Invalid constrained core action request.",
                422,
            )

    async def stream_v2(request: Request) -> Response:
        project_id = _path_uuid(request, "project_id")
        workspace_id = _path_uuid(request, "workspace_id")
        resource = request.path_params.get("resource")
        if project_id is None or workspace_id is None:
            return _error_response_v2(
                v2.meta,
                code="invalid_uuid",
                message="project_id and workspace_id must be valid UUIDs.",
                details={
                    "project_id": request.path_params["project_id"],
                    "workspace_id": request.path_params["workspace_id"],
                },
                status_code=400,
            )
        if resource not in _STREAM_RESOURCES:
            return _error_response_v2(
                v2.meta,
                code="invalid_resource",
                message="Unknown streamed visualization resource.",
                details={"resource": resource},
                status_code=404,
            )

        def generate() -> Iterator[str]:
            try:
                for event in v2.stream_resource(project_id, workspace_id, resource):
                    yield f"data: {json.dumps(event, ensure_ascii=False, separators=(',', ':'))}\n\n"
            except AsgsError as error:
                payload = {
                    "type": "error",
                    "error": {
                        "code": error.code.value,
                        "message": str(error),
                        "details": error.details,
                    },
                }
                yield f"data: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"

        return StreamingResponse(generate(), media_type="text/event-stream")

    app = Starlette(
        routes=[
            Route("/api/v1/health", health, methods=["GET"]),
            Route("/api/v1/repositories", repositories, methods=["GET"]),
            Route(
                "/api/v1/repositories/{project_id}/worktrees/{workspace_id}/overview",
                overview,
                methods=["GET"],
            ),
            Route("/api/v2/health", health_v2, methods=["GET"]),
            Route("/api/v2/repositories", repositories_v2, methods=["GET"]),
            Route(_WRITE_TOKEN_PATH, write_token_v2, methods=["GET"]),
            Route(
                "/api/v2/repositories/{project_id}/worktrees/{workspace_id}/overview",
                overview_v2,
                methods=["GET"],
            ),
            Route(
                "/api/v2/repositories/{project_id}/worktrees/{workspace_id}/project-structure",
                project_structure_v2,
                methods=["GET"],
            ),
            Route(
                "/api/v2/repositories/{project_id}/worktrees/{workspace_id}/definitions",
                definitions_v2,
                methods=["GET"],
            ),
            Route(
                "/api/v2/repositories/{project_id}/worktrees/{workspace_id}/core-records",
                core_records_v2,
                methods=["GET"],
            ),
            Route(
                "/api/v2/repositories/{project_id}/worktrees/{workspace_id}/plans",
                plans_v2,
                methods=["GET"],
            ),
            Route(
                "/api/v2/repositories/{project_id}/worktrees/{workspace_id}/todos",
                todos_v2,
                methods=["GET"],
            ),
            Route(
                "/api/v2/repositories/{project_id}/worktrees/{workspace_id}/tasks",
                tasks_v2,
                methods=["GET"],
            ),
            Route(
                "/api/v2/repositories/{project_id}/worktrees/{workspace_id}/test-cases",
                test_cases_v2,
                methods=["GET"],
            ),
            Route(
                "/api/v2/repositories/{project_id}/worktrees/{workspace_id}/architecture",
                architecture_v2,
                methods=["GET"],
            ),
            Route(
                "/api/v2/repositories/{project_id}/worktrees/{workspace_id}/core-actions",
                core_actions_v2,
                methods=["POST"],
            ),
            Route(
                "/api/v2/repositories/{project_id}/worktrees/{workspace_id}/{resource}/stream",
                stream_v2,
                methods=["GET"],
            ),
        ]
    )
    return _ExactOriginCorsMiddleware(app, configured_ui_origin)


__all__ = ["create_app"]
