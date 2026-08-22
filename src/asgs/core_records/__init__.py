"""Strict core-record domain rules separate from the generic Registry."""

from asgs.core_records.models import (
    CONTRACT_RECORD_TYPES,
    CORE_RECORD_TYPES,
    CoreMutationContext,
    TEST_CASE_RECORD_TYPES,
    is_core_record_type,
    is_core_registry,
)
from asgs.core_records.path_rules import (
    PathRule,
    normalize_path_rule,
    path_rule_contains,
    path_rules_intersect,
)

_SERVICE_EXPORTS = frozenset(
    {
        "DefinitionLifecycleAction",
        "activate_contract",
        "retire_agent_profile",
        "retire_contract",
        "retire_requirement",
        "retire_test_case",
    }
)
_EXECUTION_SERVICE_EXPORTS = frozenset(
    {
        "ExecutionStatusAction",
        "execution_status_action",
    }
)


def __getattr__(name: str) -> object:
    """Load lifecycle and execution writers lazily to keep record loading light."""
    if name in _SERVICE_EXPORTS:
        from asgs.core_records import service

        return getattr(service, name)
    if name in _EXECUTION_SERVICE_EXPORTS:
        from asgs.core_records import execution_service

        return getattr(execution_service, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "CONTRACT_RECORD_TYPES",
    "CORE_RECORD_TYPES",
    "CoreMutationContext",
    "DefinitionLifecycleAction",
    "ExecutionStatusAction",
    "PathRule",
    "TEST_CASE_RECORD_TYPES",
    "is_core_record_type",
    "is_core_registry",
    "normalize_path_rule",
    "path_rule_contains",
    "path_rules_intersect",
    "activate_contract",
    "execution_status_action",
    "retire_agent_profile",
    "retire_contract",
    "retire_requirement",
    "retire_test_case",
]
