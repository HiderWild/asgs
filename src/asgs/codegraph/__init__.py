"""CodeGraph diagnostic and qualification tiers.

This package implements only the L0 diagnostic and L1 advisory tiers described
in `docs/superpowers/specs/2026-08-10-asgs-codegraph-tiered-qualification-design.md`.
It contains no source parser, no index, no symbol resolver, no call graph, and
no impact engine, and it never produces durable ASGS evidence.
"""

from asgs.codegraph.invocation import EXECUTABLE, ProviderRunner, cli_runner
from asgs.codegraph.models import (
    IndexFreshness,
    IndexPendingChanges,
    ProviderIdentity,
    ProviderIndexState,
    ProviderStatusReport,
)
from asgs.codegraph.status import STATUS_ARGUMENTS, classify_freshness, read_provider_status
from asgs.codegraph.surface import (
    CODEGRAPH_1_4_1_SURFACE,
    IdentitySurface,
    OperationSurface,
    ProviderSurface,
)
from asgs.codegraph.tiers import (
    TierAssessment,
    TierName,
    TierResult,
    TierVerdict,
    evaluate_tiers,
)

__all__ = [
    "CODEGRAPH_1_4_1_SURFACE",
    "EXECUTABLE",
    "STATUS_ARGUMENTS",
    "IdentitySurface",
    "IndexFreshness",
    "IndexPendingChanges",
    "OperationSurface",
    "ProviderIdentity",
    "ProviderIndexState",
    "ProviderRunner",
    "ProviderStatusReport",
    "ProviderSurface",
    "TierAssessment",
    "TierName",
    "TierResult",
    "TierVerdict",
    "classify_freshness",
    "cli_runner",
    "evaluate_tiers",
    "read_provider_status",
]
