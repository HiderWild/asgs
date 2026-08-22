"""Execution foundation: project test catalog resolution and classification.

Phase 3A first slice: ``catalog`` resolves TestBindings against the real
repository tree and produces the stable execution-path digest; ``classification``
implements the fixed runner-observation -> outcome/failure_class/evidence_kind
mapping.  Runners and the execute-evidence service are added in later tasks.
"""

from asgs.execution.catalog import ResolvedBinding, catalog_digest, resolve_binding
from asgs.execution.classification import (
    BINDING_CHANGED_FAILURE_CLASS,
    BINDING_MISSING_FAILURE_CLASS,
    NOT_RUN_OUTCOME,
    RunClassification,
    RunnerObservation,
    classify_run,
)

__all__ = [
    "BINDING_CHANGED_FAILURE_CLASS",
    "BINDING_MISSING_FAILURE_CLASS",
    "NOT_RUN_OUTCOME",
    "ResolvedBinding",
    "RunClassification",
    "RunnerObservation",
    "catalog_digest",
    "classify_run",
    "resolve_binding",
]
