"""The explicit ASGS MCP stdio server registration boundary."""

from __future__ import annotations

import functools
import importlib.util
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.prompts import Prompt
from mcp.server.fastmcp.tools.base import Tool
from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase, FuncMetadata
from mcp.types import CallToolResult

from asgs.errors import AsgsError
from asgs.instructions import (
    EntitySemantics,
    asgs_code_retrieval_prompt,
    asgs_entity_guide_prompt,
    asgs_instructions_prompt,
    asgs_workflow_prompt,
)
from asgs.mcp.config import McpConfig, StartupConfigError, parse_config, validate_transport
from asgs.mcp.models import (
    AgentDeclareRequest,
    ApprovalPendingListRequestDto,
    ApprovalRequest,
    ArchitectureMutateRequest,
    ArchitectureQueryRequest,
    AttachRequest,
    AuditRequest,
    CancelPlanRequest,
    CompletionRequest,
    CreateRequest,
    CreateRequirementRequest,
    DeleteRequest,
    DefinitionLifecycleRequest,
    ExecuteTestBindingRequest,
    ExecutionStatusRequest,
    ExploreRequest,
    ExtremeInspectRequest,
    ExtremeRequest,
    FileCloseRequestDto,
    FileOpenRequestDto,
    FileReadRequestDto,
    FileWriteRequestDto,
    MigratePlanRequest,
    MigrateTestCaseRequest,
    NodeRequest,
    PlanBundleRequest,
    PlanReadyFrontierRequest,
    QueryRequestDto,
    RecoverRequest,
    StartFrontierRequest,
    RecordTestEvidenceRequest,
    StatusRequest,
    SteerApplyRequest,
    SteerClassifyRequestDto,
    SteerListRequestDto,
    TOOL_ANNOTATIONS,
    TestCatalogRequestDto,
    TestFixAnalyzeRequest,
    TestFixApplyRequest,
    TestCaseMigrationPreviewRequestDto,
    TodoImportRequestDto,
    TodoListRequestDto,
    TodoPreviewRequestDto,
    TodoRequest,
    UpdateRequest,
    WorktreeListRequest,
    WorktreeQueryRequestDto,
)
from asgs.mcp.tools import (
    ToolDependencies,
    asgs_agent_declare,
    asgs_approval,
    asgs_approval_pending_list,
    asgs_architecture_mutate,
    asgs_architecture_query,
    asgs_audit_adoption,
    asgs_cancel_plan,
    asgs_completion,
    asgs_create_requirement,
    asgs_definition_lifecycle,
    asgs_execute_test_binding,
    asgs_execution_status,
    asgs_explore,
    asgs_extreme,
    asgs_extreme_inspect,
    asgs_file_close,
    asgs_file_open,
    asgs_file_read,
    asgs_file_write,
    asgs_node,
    asgs_migrate_plan,
    asgs_migrate_test_case,
    asgs_plan_bundle,
    asgs_plan_ready_frontier,
    asgs_query,
    asgs_start_frontier,
    asgs_record_create,
    asgs_record_delete,
    asgs_record_test_evidence,
    asgs_record_update,
    asgs_recover_transactions,
    asgs_status,
    asgs_steer,
    asgs_steer_classify,
    asgs_steer_list,
    asgs_test_catalog,
    asgs_test_fix_analyze,
    asgs_test_fix_apply,
    asgs_test_case_migration_preview,
    asgs_todo,
    asgs_todo_import,
    asgs_todo_list,
    asgs_todo_preview,
    asgs_workspace_attach,
    asgs_worktree_list,
    asgs_worktree_query,
)
from asgs.project import ProjectContext, ProjectManifest, load_project_context
from asgs.schema.registry import load_registry
from asgs.worktree.agent_identity import record_declaration
from asgs.worktree.branch_mode import (
    render_branch_mode,
    render_exempt_branch_mode,
    render_lifecycle_branch_mode,
    render_record_branch_mode,
    render_ungated_branch_mode,
)
from asgs.worktree.write_target import FEEDBACK_TOOL_NAMES

if TYPE_CHECKING:
    from asgs_feedback.composition.runtime import FeedbackRuntime
    from asgs_feedback.domain.commands import (
        CreateFeedbackCommand,
        GetFeedbackQuery,
        ImportMarkdownCommand,
        ListFeedbackQuery,
        RejectFeedbackCommand,
        ResolveFeedbackCommand,
        TriageFeedbackCommand,
    )
    from asgs_feedback.domain.models import FeedbackHealth, FeedbackItem
    from asgs_feedback.service.ports import FeedbackOperations


_Handler = Callable[..., CallToolResult]


class IdentityFuncMetadata(FuncMetadata):
    """Keep MCP wire values intact until the strict ASGS request model validates them."""

    def pre_parse_json(self, data: dict[str, Any]) -> dict[str, Any]:
        return dict(data)


@dataclass(frozen=True)
class ToolSpec:
    """The complete manual definition of one advertised ASGS MCP tool."""

    name: str
    description: str
    input_model: type[ArgModelBase]
    handler: _Handler


def _describe(
    purpose: str,
    *,
    use_when: str,
    do_not: str,
    errors: str,
    branch_mode: str,
) -> str:
    """Assemble one L1 tool description in the PRD §4.3 four-section template.

    Every ``asgs_*`` tool carries the same skeleton so the agent's first
    ``tools/list`` contact is uniformly self-describing: a one-line purpose,
    then Use when / Do not / Errors / Branch mode sections.  The Branch mode
    section is rendered by the ``branch_mode`` module from ``_MODE_ALLOWS``
    so it can never drift from the enforced matrix.
    """
    return "\n".join(
        (
            purpose,
            f"Use when: {use_when}",
            f"Do not: {do_not}",
            f"Errors: {errors}",
            f"Branch mode: {branch_mode}",
        )
    )


# Common read-only branch sentence (admitted in every branch mode).
_READ_BRANCH = render_branch_mode(None)

# Common durable-write error phrase: the ``write_forbidden`` envelope carries
# the refused tool, branch mode, resource plane, and target ``path_abs`` (a
# future ``hint_prompt`` field points at the write-matrix prompt); the
# transaction/journal failures name the state to recover from.
_TXN_ERROR = (
    "`write_forbidden` details name the refused tool, branch mode, resource "
    "plane, and `path_abs` (a future `hint_prompt` field points at the "
    "write-matrix prompt) - switch worktree or branch mode, do not retry "
    "unchanged; transaction-state failures surface `revision_conflict`, "
    "`request_id_reused`, or `recovery_required` - run "
    "`asgs_recover_transactions` when recovery is required."
)


def _feedback_capability_available() -> bool:
    """Probe the optional feedback extra without importing it at module scope.

    ``asgs_feedback`` imports ``asgs`` at its top level, so a real import here
    would deadlock during ``asgs.mcp.server``'s own import; ``find_spec`` only
    asks the finder and never executes the module.
    """
    return importlib.util.find_spec("asgs_feedback") is not None


_BASE_APPROVED_TOOL_NAMES = (
    "asgs_status",
    "asgs_query",
    "asgs_node",
    "asgs_explore",
    "asgs_audit_adoption",
    "asgs_workspace_attach",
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
    "asgs_test_catalog",
    "asgs_execute_test_binding",
    "asgs_test_fix_analyze",
    "asgs_test_fix_apply",
    "asgs_test_case_migration_preview",
    "asgs_migrate_test_case",
    "asgs_recover_transactions",
    "asgs_architecture_query",
    "asgs_architecture_mutate",
    "asgs_approval",
    "asgs_approval_pending_list",
    "asgs_cancel_plan",
    "asgs_todo",
    "asgs_todo_list",
    "asgs_todo_preview",
    "asgs_todo_import",
    "asgs_steer",
    "asgs_steer_classify",
    "asgs_steer_list",
    "asgs_plan_ready_frontier",
    "asgs_start_frontier",
    "asgs_extreme",
    "asgs_extreme_inspect",
    "asgs_worktree_list",
    "asgs_worktree_query",
    "asgs_file_open",
    "asgs_file_read",
    "asgs_file_write",
    "asgs_file_close",
)

# The full main face: the base approved tools plus the feedback family when
# the optional feedback extra is installed (PRD D7).  The feedback tools are
# built in ``build_server`` because they need a project root; they never
# appear in ``TOOL_SPECS``.
APPROVED_TOOL_NAMES = _BASE_APPROVED_TOOL_NAMES + (
    FEEDBACK_TOOL_NAMES if _feedback_capability_available() else ()
)


ASGS_PROMPT_NAMES = (
    "asgs_instructions",
    "asgs_entity_guide",
    "asgs_workflow",
    "asgs_code_retrieval",
)
"""The four L3 onboarding prompts registered by ``build_server`` (PRD 4.4)."""


TOOL_SPECS = (
    ToolSpec(
        "asgs_status",
        _describe(
            "Read the status of the configured ASGS project.",
            use_when=(
                "checking which project and workspaces you are connected to "
                "and their overall state before acting."
            ),
            do_not=("use it to edit or write records; status is read-only."),
            errors=(
                "`invalid_project`/`project_not_found` when the configured "
                "root is not an ASGS project; `internal_error` with "
                "`correlation_id` for unexpected failures."
            ),
            branch_mode=_READ_BRANCH,
        ),
        StatusRequest,
        asgs_status,
    ),
    ToolSpec(
        "asgs_query",
        _describe(
            "Query records in the configured ASGS project.",
            use_when=(
                "finding records by type, field predicates, or projected "
                "fields for read-only reference."
            ),
            do_not=(
                "use for free-text search (`asgs_explore`) or to read one "
                "record with its edges (`asgs_node`); never use it to mutate."
            ),
            errors=(
                "`invalid_query` for malformed predicates or select fields; "
                "`internal_error` with `correlation_id` for unexpected "
                "failures."
            ),
            branch_mode=_READ_BRANCH,
        ),
        QueryRequestDto,
        asgs_query,
    ),
    ToolSpec(
        "asgs_node",
        _describe(
            "Read one ASGS record node and its reference edges.",
            use_when=("inspecting one record together with the references it links to and from."),
            do_not=(
                "use for bulk or filtered listing (`asgs_query`); do not use it to mutate records."
            ),
            errors=(
                "`record_not_found` when the record id is absent; "
                "`invalid_reference`/`reference_anchor_missing` when edges "
                "point at missing anchors."
            ),
            branch_mode=_READ_BRANCH,
        ),
        NodeRequest,
        asgs_node,
    ),
    ToolSpec(
        "asgs_explore",
        _describe(
            "Search records in the configured ASGS project.",
            use_when=(
                "free-text searching across records when you do not know exact ids or fields."
            ),
            do_not=("use for exact filtered queries (`asgs_query`); never for writes."),
            errors=(
                "`invalid_query` for malformed search input; `internal_error` "
                "with `correlation_id` for unexpected failures."
            ),
            branch_mode=_READ_BRANCH,
        ),
        ExploreRequest,
        asgs_explore,
    ),
    ToolSpec(
        "asgs_audit_adoption",
        _describe(
            "Report ASGS adoption and registry conformance.",
            use_when=(
                "checking how fully a repository has adopted ASGS and what "
                "conformance issues remain."
            ),
            do_not=("use it to fix the reported issues; it only reports."),
            errors=(
                "`invalid_project` when the root is not an ASGS project; "
                "`internal_error` with `correlation_id` for unexpected "
                "failures."
            ),
            branch_mode=_READ_BRANCH,
        ),
        AuditRequest,
        asgs_audit_adoption,
    ),
    ToolSpec(
        "asgs_workspace_attach",
        _describe(
            "Attach the configured ASGS project to its workspace catalog.",
            use_when=(
                "registering the fixed root in the workspace catalog so write "
                "tools can resolve workspace ids."
            ),
            do_not=("use it as a record write; it only updates catalog metadata."),
            errors=(
                "`invalid_workspace` when the catalog identity diverges from "
                "the project manifest; `workspace_ambiguous`/"
                "`workspace_not_found` for catalog resolution failures."
            ),
            branch_mode=render_exempt_branch_mode("fixed-root infrastructure operation"),
        ),
        AttachRequest,
        asgs_workspace_attach,
    ),
    ToolSpec(
        "asgs_agent_declare",
        _describe(
            "Declare the current agent type (explorer, planner, or executor) "
            "and append one local audit entry; the declaration is connection "
            "metadata and never gates permissions.",
            use_when=("at the start of a session to state your role."),
            do_not=(
                "re-declare for every tool call (each call appends a new "
                "audit entry); do not expect it to change branch-mode "
                "enforcement."
            ),
            errors=(
                "`invalid_record`/registry errors when the local audit entry "
                "cannot be written; `internal_error` with `correlation_id` "
                "for unexpected failures."
            ),
            branch_mode=render_exempt_branch_mode("audit metadata only, never gates permissions"),
        ),
        AgentDeclareRequest,
        asgs_agent_declare,
    ),
    ToolSpec(
        "asgs_record_create",
        _describe(
            "Create one governed record through a durable transaction.",
            use_when=(
                "registering a requirement, plan, task, test case, or other "
                "governed record as durable state."
            ),
            do_not=(
                "use for exploration notes or throwaway content; do not "
                "hand-edit `.asgs/records/` instead of this tool; prefer "
                "`asgs_create_requirement` for requirements."
            ),
            errors=_TXN_ERROR,
            branch_mode=render_record_branch_mode(),
        ),
        CreateRequest,
        asgs_record_create,
    ),
    ToolSpec(
        "asgs_create_requirement",
        _describe(
            "Create one Requirement durably with lifecycle_status forced to active.",
            use_when=(
                "creating a governed requirement that must start in the active lifecycle state."
            ),
            do_not=(
                "use for non-requirement records (`asgs_record_create`); the "
                "`lifecycle_status` cannot be overridden."
            ),
            errors=_TXN_ERROR,
            branch_mode=render_branch_mode("planning"),
        ),
        CreateRequirementRequest,
        asgs_create_requirement,
    ),
    ToolSpec(
        "asgs_record_update",
        _describe(
            "Update one ASGS record through a durable transaction.",
            use_when=(
                "applying set, replace, unset, append, or remove operations to an existing record."
            ),
            do_not=(
                "patch records via raw file edits; always route through the "
                "transaction so audit and branch-mode guards hold."
            ),
            errors=(
                f"{_TXN_ERROR} `record_not_found` when the record id is "
                "absent; invalid operations surface `invalid_record`."
            ),
            branch_mode=render_record_branch_mode(),
        ),
        UpdateRequest,
        asgs_record_update,
    ),
    ToolSpec(
        "asgs_record_delete",
        _describe(
            "Delete one ASGS record through a durable transaction.",
            use_when=(
                "removing a governed record; the delete is destructive but replays idempotently."
            ),
            do_not=(
                "delete records by editing files or removing directories "
                "directly; prefer lifecycle transitions when available."
            ),
            errors=(f"{_TXN_ERROR} `record_not_found` when the record id is absent."),
            branch_mode=render_record_branch_mode(),
        ),
        DeleteRequest,
        asgs_record_delete,
    ),
    ToolSpec(
        "asgs_plan_bundle",
        _describe(
            "Apply one typed Plan and PlanStage structure action through a durable bundle.",
            use_when=(
                "creating a plan with stages, adding or removing a stage, or "
                "deleting a plan as one atomic, DAG-validated unit."
            ),
            do_not=(
                "assemble plans via generic record create/update calls; the "
                "bundle keeps the plan DAG validated."
            ),
            errors=(
                f"{_TXN_ERROR} `dependency_cycle`/`dependency_cross_plan` "
                "when the structure is invalid; `record_not_found` for "
                "missing plans or stages."
            ),
            branch_mode=render_branch_mode("planning"),
        ),
        PlanBundleRequest,
        asgs_plan_bundle,
    ),
    ToolSpec(
        "asgs_definition_lifecycle",
        _describe(
            "Apply one typed static-definition lifecycle transition durably.",
            use_when=(
                "retiring a requirement or test case, or activating/retiring "
                "an agent profile or contract through its defined lifecycle."
            ),
            do_not=(
                "hand-set `lifecycle_status` via `asgs_record_update`; the "
                "lifecycle actions are the governed transitions."
            ),
            errors=(
                f"{_TXN_ERROR} `invalid_state_transition` for an illegal "
                "lifecycle move; `record_not_found` for a missing subject."
            ),
            branch_mode=render_lifecycle_branch_mode(),
        ),
        DefinitionLifecycleRequest,
        asgs_definition_lifecycle,
    ),
    ToolSpec(
        "asgs_execution_status",
        _describe(
            "Apply one typed Plan/Stage/Task execution-status transition durably.",
            use_when=(
                "starting, cancelling, or otherwise transitioning the "
                "execution state of a plan, stage, or task."
            ),
            do_not=(
                "use for definition lifecycle (`asgs_definition_lifecycle`) "
                "or steer decisions (`asgs_steer`)."
            ),
            errors=(
                f"{_TXN_ERROR} `invalid_state_transition`/"
                "`speculative_start_forbidden` for illegal execution moves; "
                "`record_not_found` for a missing subject."
            ),
            branch_mode=render_branch_mode("execution"),
        ),
        ExecutionStatusRequest,
        asgs_execution_status,
    ),
    ToolSpec(
        "asgs_completion",
        _describe(
            "Complete one active Task or Stage with committed evidence and "
            "durably record its result.",
            use_when=(
                "closing out a task, stage, or plan with an outcome and the committed evidence ids."
            ),
            do_not=("complete without committed evidence; completion is evidence-gated."),
            errors=(
                f"{_TXN_ERROR} `record_not_found`/`invalid_state_transition` "
                "when the subject is not completable."
            ),
            branch_mode=render_branch_mode("execution"),
        ),
        CompletionRequest,
        asgs_completion,
    ),
    ToolSpec(
        "asgs_record_test_evidence",
        _describe(
            "Record one minimal TestEvidence observation with service-computed definition digests.",
            use_when=("attaching a test-evidence observation to a test case or binding."),
            do_not=(
                "create TestEvidence records through `asgs_record_create`; "
                "this is the system-only evidence channel."
            ),
            errors=(
                f"{_TXN_ERROR} `record_not_found`/`invalid_record` when the "
                "evidence cannot be attached."
            ),
            branch_mode=render_branch_mode("execution"),
        ),
        RecordTestEvidenceRequest,
        asgs_record_test_evidence,
    ),
    ToolSpec(
        "asgs_migrate_plan",
        _describe(
            "Migrate one entire legacy Plan into core records atomically and durably.",
            use_when=("converting a legacy plan structure into core Plan records."),
            do_not=("mix legacy and core writes manually; run the migration end to end."),
            errors=(
                f"{_TXN_ERROR} `record_not_found` when the legacy plan is "
                "missing; migration validation surfaces `invalid_record`."
            ),
            branch_mode=render_branch_mode("planning"),
        ),
        MigratePlanRequest,
        asgs_migrate_plan,
    ),
    ToolSpec(
        "asgs_test_catalog",
        _describe(
            "List every committed TestBinding resolved against the project "
            "tree with its catalog digest.",
            use_when=(
                "surveying available test bindings, their paths, "
                "executability, and digests before running or fixing them."
            ),
            do_not=(
                "use it to run bindings (`asgs_execute_test_binding`) or to "
                "fix them (`asgs_test_fix_analyze`)."
            ),
            errors=(
                "committed-snapshot read errors when the ASGS state is "
                "missing from HEAD; `internal_error` with `correlation_id` "
                "for unexpected failures."
            ),
            branch_mode=_READ_BRANCH,
        ),
        TestCatalogRequestDto,
        asgs_test_catalog,
    ),
    ToolSpec(
        "asgs_execute_test_binding",
        _describe(
            "Run one committed TestBinding and commit its TestEvidence durably.",
            use_when=(
                "executing a known binding and recording the run outcome as durable evidence."
            ),
            do_not=(
                "fake evidence or skip the run; the outcome is attested from "
                "the committed after record."
            ),
            errors=(f"{_TXN_ERROR} binding resolution failures surface `record_not_found`."),
            branch_mode=render_branch_mode("execution"),
        ),
        ExecuteTestBindingRequest,
        asgs_execute_test_binding,
    ),
    ToolSpec(
        "asgs_test_fix_analyze",
        _describe(
            "Analyze one non-executable TestBinding with the eight fixed "
            "checks and record one local test-fix proposal.",
            use_when=(
                "diagnosing why a binding is not executable and producing a proposal to repair it."
            ),
            do_not=("apply changes directly; review the proposal before `asgs_test_fix_apply`."),
            errors=(
                "`test_fix_ambiguous`/`test_fix_stale` when the analysis "
                "cannot be pinned; `record_not_found` for a missing binding."
            ),
            branch_mode=render_ungated_branch_mode(),
        ),
        TestFixAnalyzeRequest,
        asgs_test_fix_analyze,
    ),
    ToolSpec(
        "asgs_test_fix_apply",
        _describe(
            "Apply one recorded mechanical test-fix proposal to its "
            "TestBinding with stale and head-changed rechecks.",
            use_when=(
                "after reviewing an `asgs_test_fix_analyze` proposal, "
                "applying it to repair the binding."
            ),
            do_not=(
                "apply without the proposal digest and current checkpoint; "
                "forged or stale proposals refuse with zero writes."
            ),
            errors=(
                f"{_TXN_ERROR} `test_fix_stale`/`test_fix_ambiguous`/"
                "`git_head_changed` when the rechecks fail."
            ),
            branch_mode=render_branch_mode("execution"),
        ),
        TestFixApplyRequest,
        asgs_test_fix_apply,
    ),
    ToolSpec(
        "asgs_test_case_migration_preview",
        _describe(
            "Preview every legacy test_case with its module/journey/ambiguous verdict.",
            use_when=("surveying the legacy test_case migration before running it."),
            do_not=("use it to migrate (`asgs_migrate_test_case`); the preview writes nothing."),
            errors=(
                "committed-snapshot read errors when the legacy state is "
                "missing from HEAD; `internal_error` with `correlation_id` "
                "for unexpected failures."
            ),
            branch_mode=_READ_BRANCH,
        ),
        TestCaseMigrationPreviewRequestDto,
        asgs_test_case_migration_preview,
    ),
    ToolSpec(
        "asgs_migrate_test_case",
        _describe(
            "Migrate one legacy test_case into its core record atomically and durably.",
            use_when=("converting one legacy test_case into its core record."),
            do_not=("hand-write the core test case records; run the migration."),
            errors=(
                f"{_TXN_ERROR} migration validation surfaces `invalid_record`/`record_not_found`."
            ),
            branch_mode=render_branch_mode("planning"),
        ),
        MigrateTestCaseRequest,
        asgs_migrate_test_case,
    ),
    ToolSpec(
        "asgs_recover_transactions",
        _describe(
            "Recover durable ASGS transactions for one attached workspace.",
            use_when=(
                "a prior write reported `recovery_required` or was interrupted mid-transaction."
            ),
            do_not=(
                "run speculatively; it is the recovery path after the journal reports pending work."
            ),
            errors=(
                f"{_TXN_ERROR} `workspace_not_found` for an unknown "
                "workspace; the reply lists committed, cleaned, and "
                "quarantined transactions."
            ),
            branch_mode=render_branch_mode("general"),
        ),
        RecoverRequest,
        asgs_recover_transactions,
    ),
    ToolSpec(
        "asgs_architecture_query",
        _describe(
            "Read optional architecture guides and soft attachments in the selected workspace.",
            use_when=(
                "reading architecture guides and links before planning changes that touch them."
            ),
            do_not=("use it to modify assets (`asgs_architecture_mutate`)."),
            errors=(
                "`record_not_found` when a guide or link set is absent; "
                "read-only, so no transaction identity."
            ),
            branch_mode=_READ_BRANCH,
        ),
        ArchitectureQueryRequest,
        asgs_architecture_query,
    ),
    ToolSpec(
        "asgs_architecture_mutate",
        _describe(
            "Create, replace, update, archive, link, or unlink optional "
            "architecture assets in the selected workspace.",
            use_when=(
                "maintaining architecture guides and their material links; "
                "assets are regenerable data outside the durable journal."
            ),
            do_not=(
                "expect a transaction identity in the reply; on an uncertain "
                "response re-query and retry from the current asset revision."
            ),
            errors=(
                "`write_forbidden` details name the refused tool, branch "
                "mode, plane, and `path_abs` - switch worktree or branch "
                "mode, do not retry unchanged; `revision_conflict` on a stale "
                "expected revision; `record_not_found`/"
                "`invalid_state_transition` for missing or duplicate "
                "materials."
            ),
            branch_mode=render_branch_mode("architecture"),
        ),
        ArchitectureMutateRequest,
        asgs_architecture_mutate,
    ),
    ToolSpec(
        "asgs_approval",
        _describe(
            "Apply one closed local Approval action (set_approval_pending, "
            "set_approval_state, resubmit_stale_approval) for a requirement "
            "or plan subject.",
            use_when=(
                "marking a subject as approval-pending, setting its approval "
                "state, or resubmitting a stale approval."
            ),
            do_not=(
                "expect a transaction identity in the reply (approvals land "
                "in local state); re-query `asgs_approval_pending_list` to "
                "observe."
            ),
            errors=(
                "`write_forbidden` details name the refused tool, branch "
                "mode, plane, and `path_abs` - switch worktree or branch "
                "mode, do not retry unchanged; `revision_conflict`/"
                "`invalid_state_transition`/`record_not_found` for subject "
                "and revision issues."
            ),
            branch_mode=render_branch_mode("planning"),
        ),
        ApprovalRequest,
        asgs_approval,
    ),
    ToolSpec(
        "asgs_approval_pending_list",
        _describe(
            "List every current local Approval with its computed stale flag.",
            use_when=("reviewing the approval backlog and which entries are stale."),
            do_not=("use it to mutate approvals (`asgs_approval`)."),
            errors=("read-only; `internal_error` with `correlation_id` for unexpected failures."),
            branch_mode=_READ_BRANCH,
        ),
        ApprovalPendingListRequestDto,
        asgs_approval_pending_list,
    ),
    ToolSpec(
        "asgs_cancel_plan",
        _describe(
            "Cancel one Plan: cascade every incomplete Stage and Task to "
            "cancelled atomically through a prepared CancellationAction.",
            use_when=(
                "abandoning an entire plan and all its incomplete work in one "
                "atomic, durable operation."
            ),
            do_not=(
                "cancel stages or tasks individually via "
                "`asgs_execution_status` when the whole plan should die; "
                "prefer the cascade."
            ),
            errors=(
                f"{_TXN_ERROR} `record_not_found` for a missing plan; "
                "`revision_conflict`/`git_head_changed` on stale "
                "expectations."
            ),
            branch_mode=render_branch_mode("execution"),
        ),
        CancelPlanRequest,
        asgs_cancel_plan,
    ),
    ToolSpec(
        "asgs_todo",
        _describe(
            "Apply one closed branch todo lifecycle action "
            "(todo_dump_finished, todo_undo_finished) for the selected "
            "branch.",
            use_when=(
                "dumping a finished branch deque into the task's execution "
                "trajectory, or undoing that dump."
            ),
            do_not=(
                "manually edit `task.exec_traj` or the deque; the lifecycle "
                "actions keep the gate flags consistent."
            ),
            errors=(
                f"{_TXN_ERROR} `record_not_found`/`invalid_state_transition` "
                "when the deque cannot be dumped or undone."
            ),
            branch_mode=render_branch_mode("planning"),
        ),
        TodoRequest,
        asgs_todo,
    ),
    ToolSpec(
        "asgs_todo_list",
        _describe(
            "List one branch deque view: active todos, the finished "
            "trajectory, the gate flags, and the dump mark.",
            use_when=("recovering the todo state of a branch before continuing work."),
            do_not=("use it to mutate (`asgs_todo`)."),
            errors=("read-only; `internal_error` with `correlation_id` for unexpected failures."),
            branch_mode=_READ_BRANCH,
        ),
        TodoListRequestDto,
        asgs_todo_list,
    ),
    ToolSpec(
        "asgs_todo_preview",
        _describe(
            "Preview the legacy Git Todo migration: validate the committed "
            "v1 todo records without writing anything.",
            use_when=(
                "before importing, checking how many legacy todos are importable vs rejected."
            ),
            do_not=("use it to import (`asgs_todo_import`); the preview writes nothing."),
            errors=(
                "committed-snapshot read errors when the v1 todo state is "
                "missing; `internal_error` with `correlation_id` for "
                "unexpected failures."
            ),
            branch_mode=_READ_BRANCH,
        ),
        TodoPreviewRequestDto,
        asgs_todo_preview,
    ),
    ToolSpec(
        "asgs_todo_import",
        _describe(
            "Import the legacy Git todos into the local branch deque "
            "idempotently and return the persisted receipt.",
            use_when=(
                "performing the one-time self-hosted migration of legacy todos into the deque."
            ),
            do_not=(
                "run it repeatedly expecting new work; a repeated call "
                "replays the original receipt."
            ),
            errors=(
                f"{_TXN_ERROR} migration validation surfaces "
                "`invalid_record`/`workspace_not_found`."
            ),
            branch_mode=render_branch_mode("planning"),
        ),
        TodoImportRequestDto,
        asgs_todo_import,
    ),
    ToolSpec(
        "asgs_steer",
        _describe(
            "Record one steer decision (retry, skip, replan, escalate) for a "
            "blocked or rework-required subject and execute its transfer "
            "durably.",
            use_when=(
                "a stage, task, or plan is blocked or rework-required and you "
                "have decided how to proceed."
            ),
            do_not=(
                "steer a subject that is not stuck; decisions that carry a "
                "transfer (retry/skip) only apply to stuck subjects."
            ),
            errors=(
                f"{_TXN_ERROR} `invalid_state_transition` for a not-stuck "
                "subject or an inapplicable decision; "
                "`record_not_found`/`invalid_record` for a missing subject."
            ),
            branch_mode=render_branch_mode("execution"),
        ),
        SteerApplyRequest,
        asgs_steer,
    ),
    ToolSpec(
        "asgs_steer_classify",
        _describe(
            "Suggest the deterministic steer decision for one blocked or "
            "rework-required subject without writing anything.",
            use_when=("deciding which steer decision to apply; the suggestion is read-only."),
            do_not=("use it as authorization to write; apply via `asgs_steer` after deciding."),
            errors=(
                "`invalid_state_transition` when the subject is not stuck; "
                "`record_not_found`/`invalid_record` for a missing or "
                "wrong-typed subject."
            ),
            branch_mode=_READ_BRANCH,
        ),
        SteerClassifyRequestDto,
        asgs_steer_classify,
    ),
    ToolSpec(
        "asgs_steer_list",
        _describe(
            "List recorded steer decisions, optionally filtered by subject.",
            use_when=("reviewing the steer history of a subject or the whole workspace."),
            do_not=("use it to mutate steer records."),
            errors=("read-only; `internal_error` with `correlation_id` for unexpected failures."),
            branch_mode=_READ_BRANCH,
        ),
        SteerListRequestDto,
        asgs_steer_list,
    ),
    ToolSpec(
        "asgs_plan_ready_frontier",
        _describe(
            "Compute the dependency-ready and entry-ready frontier of one "
            "Plan from the committed snapshot without writing anything.",
            use_when=("determining which stages can start next in a plan before starting them."),
            do_not=(
                "use it to start stages (`asgs_start_frontier`); this is the read-only projection."
            ),
            errors=(
                "`record_not_found` when the plan is absent from the "
                "committed snapshot; `workspace_not_found` when the project "
                "has no catalog workspace."
            ),
            branch_mode=_READ_BRANCH,
        ),
        PlanReadyFrontierRequest,
        asgs_plan_ready_frontier,
    ),
    ToolSpec(
        "asgs_start_frontier",
        _describe(
            "Activate the whole ready frontier of an active Plan in one "
            "atomic bundle and run its executable test bindings in parallel.",
            use_when=(
                "starting all currently-ready stages of a plan at once with parallel test bindings."
            ),
            do_not=(
                "start individual stages via `asgs_execution_status` when you "
                "want the whole frontier; the bundle keeps it atomic."
            ),
            errors=(
                f"{_TXN_ERROR} `dependency_result_unavailable`/"
                "`speculative_start_forbidden` when frontier constraints "
                "refuse the start."
            ),
            branch_mode=render_branch_mode("execution"),
        ),
        StartFrontierRequest,
        asgs_start_frontier,
    ),
    ToolSpec(
        "asgs_extreme",
        _describe(
            "Apply one closed extreme scheduling action (extreme_prepare, "
            "extreme_add_mock, extreme_start) for one Plan; extreme_start "
            "activates the claimed stages planned-to-active with dependency "
            "inputs frozen at activation.",
            use_when=(
                "running the extreme parallel scheduling workflow: prepare, add mocks, then start."
            ),
            do_not=(
                "use it outside the extreme capability; without "
                "`extreme_parallel` in the manifest the command surface "
                "degrades or refuses."
            ),
            errors=(
                f"{_TXN_ERROR} `mock_unavailable`/"
                "`dependency_result_unavailable`/"
                "`speculative_start_forbidden` for extreme constraints; "
                "preparation errors surface `invalid_record`."
            ),
            branch_mode=render_branch_mode("execution"),
        ),
        ExtremeRequest,
        asgs_extreme,
    ),
    ToolSpec(
        "asgs_extreme_inspect",
        _describe(
            "Inspect the per-stage extreme gap classification and mock "
            "binding summary of one Plan's preparation without writing "
            "anything.",
            use_when=(
                "checking why stages are blocked in extreme preparation and what mocks are bound."
            ),
            do_not=("use it to prepare or start (`asgs_extreme`)."),
            errors=("read-only; `internal_error` with `correlation_id` for unexpected failures."),
            branch_mode=_READ_BRANCH,
        ),
        ExtremeInspectRequest,
        asgs_extreme_inspect,
    ),
    ToolSpec(
        "asgs_worktree_list",
        _describe(
            "List every worktree of the configured repository with its "
            "porcelain status flags and catalog enrichment (read-only; "
            "enumerated worktree ids are the only addressing keys, never "
            "client paths).",
            use_when=("discovering worktree ids and their state before addressing a worktree."),
            do_not=(
                "pass client paths as addressing keys; only enumerated worktree ids are valid."
            ),
            errors=(
                "per-entry `error` fields isolate enumeration failures; "
                "`worktree_not_found` when the main worktree cannot be "
                "parsed."
            ),
            branch_mode=_READ_BRANCH,
        ),
        WorktreeListRequest,
        asgs_worktree_list,
    ),
    ToolSpec(
        "asgs_worktree_query",
        _describe(
            "Read one whitelisted resource of one worktree's committed "
            "snapshot by its enumerated worktree id (read-only; ids come "
            "from asgs_worktree_list or the process pwd binding, never "
            "client paths).",
            use_when=(
                "reading a committed snapshot resource (plans, architecture, "
                "todo, and more) of a specific worktree."
            ),
            do_not=(
                "address filesystem paths; only the enumerated id plus the "
                "resource whitelist are admitted."
            ),
            errors=(
                "`worktree_not_found` for an unknown worktree id; per-block "
                "read errors are isolated in the reply's `errors` list."
            ),
            branch_mode=_READ_BRANCH,
        ),
        WorktreeQueryRequestDto,
        asgs_worktree_query,
    ),
    ToolSpec(
        "asgs_file_open",
        _describe(
            "Open one repository-relative file of the selected workspace "
            "through the file gateway and return an opaque handle token; "
            "write mode creates the file (O_CREAT, parent directories are "
            "never created) and truncates it immediately at open, so "
            "open(write) is destructive and not idempotent; v1 content is "
            "strict UTF-8 text.",
            use_when=(
                "opening a file for staged reads (read mode) or for a write session (write mode)."
            ),
            do_not=(
                "open(write) casually: it truncates the file immediately and "
                "is not idempotent; never pass client-absolute paths."
            ),
            errors=(
                "`invalid_repo_path` for non-relative or escaping paths; "
                "`file_not_found`/`file_io_error`/`file_decode_error` for "
                "gateway failures; a refused write open surfaces "
                "`write_forbidden` (general plane) naming the tool, branch "
                "mode, plane, and `path_abs` - switch worktree or branch "
                "mode, do not retry unchanged."
            ),
            branch_mode=(
                "read handles are admitted in every branch mode; a write "
                "open is a general-plane write - `explore` refuses it, "
                "`plan` and `execute` admit it."
            ),
        ),
        FileOpenRequestDto,
        asgs_file_open,
    ),
    ToolSpec(
        "asgs_file_read",
        _describe(
            "Read up to limit bytes (1..8388608) of one open read handle as "
            "strict UTF-8 text; the handle comes from asgs_file_open "
            "(read-only and idempotent).",
            use_when=("reading a file that was opened with asgs_file_open mode=read."),
            do_not=(
                "read unopened handles or handles opened for write; the read "
                "limit is bounded to 8 MiB."
            ),
            errors=(
                "`file_handle_invalid` for an unknown or closed handle; "
                "`file_decode_error` for non-UTF-8 content."
            ),
            branch_mode=_READ_BRANCH,
        ),
        FileReadRequestDto,
        asgs_file_read,
    ),
    ToolSpec(
        "asgs_file_write",
        _describe(
            "Write one text payload to an open write handle (opened with "
            "asgs_file_open mode=write, which truncated the file at open); "
            "writes are not idempotent - last write wins, no workspace write "
            "lock is held, and binary content awaits the v1.1 base64 channel.",
            use_when=("writing staged text content through the file gateway."),
            do_not=(
                "assume idempotency or a workspace write lock; binary content "
                "awaits the v1.1 base64 channel."
            ),
            errors=(
                "`file_handle_invalid` for an unknown or closed handle; "
                "`file_io_error` for gateway write failures; the "
                "general-plane write judgment happened at the write open, so "
                "no new `write_forbidden`."
            ),
            branch_mode=(
                "governed by the general-plane write judgment at the write "
                "open - `explore` refuses the write open, `plan` and "
                "`execute` admit it."
            ),
        ),
        FileWriteRequestDto,
        asgs_file_write,
    ),
    ToolSpec(
        "asgs_file_close",
        _describe(
            "Release one open file handle explicitly; a repeated close "
            "reports `file_handle_invalid`.",
            use_when=("closing a handle when done to free gateway resources."),
            do_not=(
                "keep handles open across sessions; a repeated close reports `file_handle_invalid`."
            ),
            errors=("`file_handle_invalid` for a repeated or unknown close."),
            branch_mode=render_ungated_branch_mode(),
        ),
        FileCloseRequestDto,
        asgs_file_close,
    ),
)


def bound_handler(
    spec: ToolSpec, dependencies: ToolDependencies, **arguments: object
) -> CallToolResult:
    """Strictly validate the raw MCP mapping before entering the business handler."""
    request = spec.input_model.model_validate(arguments)
    return spec.handler(request, dependencies)


def construct_tool(spec: ToolSpec, dependencies: ToolDependencies) -> Tool:
    """Construct one MCP SDK ``Tool`` without FastMCP's metadata generator."""
    metadata = IdentityFuncMetadata(
        arg_model=spec.input_model,
        output_schema=None,
        output_model=None,
        wrap_output=False,
    )
    return Tool(
        fn=functools.partial(bound_handler, spec, dependencies),
        name=spec.name,
        title=None,
        description=spec.description,
        parameters=spec.input_model.model_json_schema(),
        fn_metadata=metadata,
        is_async=False,
        context_kwarg=None,
        annotations=TOOL_ANNOTATIONS[spec.name],
    )


def _record_startup_declaration(config: McpConfig, dependencies: ToolDependencies) -> None:
    """Record one ``source="startup"`` declaration when the type was explicit.

    The default (undeclared) agent type is never recorded: ``build_server``
    keeps its zero-side-effect contract unless ``--agent-type`` /
    ``ASGS_AGENT_TYPE`` was explicitly provided.  The target is the bound
    worktree context when the process is bound, else the fixed root.
    """
    if not config.agent_type_declared:
        return
    if config.bound_workdir is not None:
        context = load_project_context(config.bound_workdir)
    else:
        context = dependencies.exact_root.open()
    record_declaration(
        context,
        actor=config.actor,
        agent_type=config.agent_type,
        worktree_id=config.bound_worktree_id,
        source="startup",
    )


def _load_entity_semantics(context: ProjectContext) -> tuple[EntitySemantics, ...]:
    """Load the record-type semantic metadata fed to the entity guide (PRD 5.1).

    Graceful degradation: a missing or unreadable registry yields an empty
    tuple; types without any semantic field are skipped (PRD 5.1), so the
    generator renders the "no entity semantics declared" fallback.
    """
    try:
        registry = load_registry(context)
    except AsgsError:
        return ()
    entities: list[EntitySemantics] = []
    for record_type in registry.record_types.values():
        if (
            record_type.purpose is None
            and record_type.when_to_create is None
            and record_type.lifecycle is None
        ):
            continue  # no semantics declared -> skip the type (PRD 5.1)
        entities.append(
            EntitySemantics(
                name=record_type.name,
                purpose=record_type.purpose,
                when_to_create=record_type.when_to_create,
                lifecycle=record_type.lifecycle,
            )
        )
    return tuple(entities)


def _read_retrieval_declaration(manifest: ProjectManifest) -> Mapping[str, object] | None:
    """Read the optional retrieval baseline declaration (PRD 6, D4).

    ``None`` means undeclared and renders the plain ``rg`` protocol. A
    malformed declaration degrades to ``{}`` so the generator still renders
    the declared-but-unavailable protocol instead of failing.
    """
    declaration = manifest.retrieval_baseline
    if declaration is None:
        return None
    if not isinstance(declaration, Mapping):
        return {}
    return declaration


def _register_prompts(server: FastMCP, dependencies: ToolDependencies) -> None:
    """Register the four L3 onboarding prompts (PRD 4.4).

    The constant prompts render without project state. The two
    project-dependent prompts open the fixed root lazily at render time and
    degrade gracefully when the registry has no semantic fields or the
    retrieval baseline is undeclared.
    """

    def entity_guide() -> str:
        context = dependencies.exact_root.open()
        return asgs_entity_guide_prompt(_load_entity_semantics(context))

    def code_retrieval() -> str:
        context = dependencies.exact_root.open()
        return asgs_code_retrieval_prompt(_read_retrieval_declaration(context.manifest))

    server.add_prompt(
        Prompt.from_function(
            asgs_instructions_prompt,
            name="asgs_instructions",
            description="ASGS onboarding overview: controlled declaration, channel map, startup sequence.",
        )
    )
    server.add_prompt(
        Prompt.from_function(
            entity_guide,
            name="asgs_entity_guide",
            description="Entity guide: per-type purpose, when to create, and lifecycle from the project registry.",
        )
    )
    server.add_prompt(
        Prompt.from_function(
            asgs_workflow_prompt,
            name="asgs_workflow",
            description="Business workflow: explore/plan/execute modes, read and write timing, transactions and recovery.",
        )
    )
    server.add_prompt(
        Prompt.from_function(
            code_retrieval,
            name="asgs_code_retrieval",
            description="Code retrieval protocol: the repository's declared retrieval baseline or the plain rg fallback.",
        )
    )


class _LazyFeedbackGate:
    """Lazy ``FeedbackOperations`` bound to one configured project root.

    Registration happens before the root is necessarily a loadable ASGS
    project (a fresh checkout), so the runtime is built on first use.  Build
    failures surface as ``FeedbackError`` (``project_unavailable``) which the
    adapter maps to the stable error envelope instead of ``storage_error``.
    """

    def __init__(self, project_root: Path, factory: Callable[[Path], FeedbackRuntime]) -> None:
        self._project_root = project_root
        self._factory = factory
        self._gate: FeedbackOperations | None = None

    def _operations(self) -> FeedbackOperations:
        if self._gate is None:
            runtime = self._factory(self._project_root)
            self._gate = runtime.gate
        return self._gate

    def health(self) -> FeedbackHealth:
        return self._operations().health()

    def create(self, command: CreateFeedbackCommand) -> FeedbackItem:
        return self._operations().create(command)

    def list(self, query: ListFeedbackQuery) -> tuple[FeedbackItem, ...]:
        # The feedback package is untyped (mypy ``ignore_missing_imports``),
        # so the operations call returns Any; keep the protocol's tuple shape.
        return cast(tuple[FeedbackItem, ...], self._operations().list(query))

    def get(self, query: GetFeedbackQuery) -> FeedbackItem:
        return self._operations().get(query)

    def triage(self, command: TriageFeedbackCommand) -> FeedbackItem:
        return self._operations().triage(command)

    def resolve(self, command: ResolveFeedbackCommand) -> FeedbackItem:
        return self._operations().resolve(command)

    def reject(self, command: RejectFeedbackCommand) -> FeedbackItem:
        return self._operations().reject(command)

    def import_markdown(self, command: ImportMarkdownCommand) -> FeedbackItem:
        return self._operations().import_markdown(command)


def _build_feedback_tools(project_root: Path) -> list[Tool]:
    """Build the eight feedback tools on the main face (PRD D7).

    The feedback extra is optional and consumed lazily (dependency direction
    asgs_feedback -> asgs); when it is not installed the family degrades to no
    tools.  The operations gate is built lazily too, so registration never
    fails on a transiently invalid project root; each call reloads the
    committed project and reports ``project_unavailable`` when the root cannot
    be loaded.
    """
    if not _feedback_capability_available():
        return []
    from asgs_feedback.composition.runtime import build_feedback_runtime
    from asgs_feedback.mcp.tools import feedback_tools

    tools = feedback_tools(_LazyFeedbackGate(project_root, build_feedback_runtime))
    return [
        tool.model_copy(update={"annotations": TOOL_ANNOTATIONS[tool.name]}) for tool in tools
    ]


def build_server(config: McpConfig) -> FastMCP:
    """Build the fixed approved-tool ASGS server using constructor-supplied SDK tools."""
    host, port = validate_transport(config.transport, config.host, config.port)
    dependencies = ToolDependencies.from_config(config)
    _record_startup_declaration(config, dependencies)
    tools = [construct_tool(spec, dependencies) for spec in TOOL_SPECS]
    tools += _build_feedback_tools(config.project_root)
    server = FastMCP(
        name="asgs",
        tools=tools,
        host=host or "127.0.0.1",
        port=port or 8000,
    )
    _register_prompts(server, dependencies)
    return server


def run_configured_server(config: McpConfig) -> None:
    """Run the already validated process configuration over its selected transport."""
    server = build_server(config)
    if config.transport == "stdio":
        server.run("stdio")
    else:
        server.run("streamable-http")


def main(argv: Sequence[str] | None = None) -> None:
    """Parse startup authority and serve ASGS over its configured local transport."""
    try:
        config = parse_config(list(argv) if argv is not None else sys.argv[1:], os.environ)
        run_configured_server(config)
    except StartupConfigError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(2) from error


if __name__ == "__main__":
    main()


__all__ = [
    "APPROVED_TOOL_NAMES",
    "ASGS_PROMPT_NAMES",
    "FEEDBACK_TOOL_NAMES",
    "IdentityFuncMetadata",
    "TOOL_SPECS",
    "ToolSpec",
    "bound_handler",
    "build_server",
    "construct_tool",
    "main",
    "run_configured_server",
]
