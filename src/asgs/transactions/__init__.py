"""Stable public transaction planning, commit, and recovery contracts."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

from asgs.transactions.models import FileMutation, TransactionContext, TransactionPlan
from asgs.transactions.mcp_models import (
    DurablePlan as DurablePlan,
    McpTransactionContextV2 as McpTransactionContextV2,
    McpTransactionContextV3 as McpTransactionContextV3,
    McpTransactionPlanV2 as McpTransactionPlanV2,
    McpTransactionPlanV3 as McpTransactionPlanV3,
    build_mcp_bundle_plan as build_mcp_bundle_plan,
    build_mcp_plan as build_mcp_plan,
    derive_mcp_transaction_id as derive_mcp_transaction_id,
    file_mutation_from_intent as file_mutation_from_intent,
)
from asgs.transactions.recovery import RecoveryResult, recover_transactions
from asgs.transactions.writer import TransactionResult, commit_transaction

if TYPE_CHECKING:
    from asgs.transactions.bundle_writer import (
        McpBundleCommitResult as McpBundleCommitResult,
        commit_mcp_record_bundle as commit_mcp_record_bundle,
    )
    from asgs.transactions.mcp_writer import (
        McpCommitResult as McpCommitResult,
        commit_mcp_record_command as commit_mcp_record_command,
        recover_mcp_transactions as recover_mcp_transactions,
        require_catalog_workspace as require_catalog_workspace,
    )


_MCP_WRITER_EXPORTS = frozenset(
    {
        "McpCommitResult",
        "commit_mcp_record_command",
        "recover_mcp_transactions",
        "require_catalog_workspace",
    }
)
_BUNDLE_WRITER_EXPORTS = frozenset({"McpBundleCommitResult", "commit_mcp_record_bundle"})


def __getattr__(name: str) -> Any:
    """Load MCP writer exports only when a caller explicitly requests one."""
    if name in _MCP_WRITER_EXPORTS:
        module_name = "asgs.transactions.mcp_writer"
    elif name in _BUNDLE_WRITER_EXPORTS:
        module_name = "asgs.transactions.bundle_writer"
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(module_name)
    value = getattr(module, name)
    globals()[name] = value
    return value


__all__ = [
    "FileMutation",
    "RecoveryResult",
    "TransactionContext",
    "TransactionPlan",
    "TransactionResult",
    "commit_transaction",
    "recover_transactions",
]
