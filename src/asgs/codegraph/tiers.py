"""Evaluate CodeGraph capability tiers from declared surface facts.

This replaces the single pass/block qualification verdict. Each tier is judged
independently so that a blocked durable tier cannot also block the diagnostic
and advisory tiers that the foundation design already permits.

The assessment is an operational qualification record. It is never semantic
evidence about a symbol and never participates in a digest domain.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from asgs.codegraph.surface import (
    CODEGRAPH_1_4_1_SURFACE,
    IdentitySurface,
    OperationSurface,
    ProviderSurface,
)

__all__ = ["TierAssessment", "TierName", "TierResult", "TierVerdict", "evaluate_tiers"]

TierName = Literal["L0", "L1", "L2", "L3"]
TierVerdict = Literal["qualified", "advisory", "blocked"]

_L0_OPERATIONS = ("status",)
_L1_OPERATIONS = ("explore", "node", "query")
_L2_OPERATIONS = ("query",)
_L3_OPERATIONS = ("affected", "callees", "callers", "impact")

_L0_IDENTITY_REASONS = (
    ("version", "missing_version"),
    ("extraction_version", "missing_extraction_version"),
    ("freshness", "missing_freshness"),
)

_L2_IDENTITY_REASONS = _L0_IDENTITY_REASONS + (
    ("build_identity", "missing_build_identity"),
    ("configuration_digest", "missing_configuration_digest"),
    ("ignore_digest", "missing_ignore_digest"),
    ("input_scope", "missing_input_scope_declaration"),
)


class _TierModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class TierResult(_TierModel):
    """One tier's verdict over the operations it governs."""

    tier: TierName
    title: StrictStr = Field(min_length=1)
    verdict: TierVerdict
    operations: tuple[StrictStr, ...]
    reasons: tuple[StrictStr, ...]


class TierAssessment(_TierModel):
    """The complete per-tier assessment of one pinned provider version."""

    provider_name: StrictStr = Field(min_length=1)
    provider_version: StrictStr = Field(min_length=1)
    tiers: tuple[TierResult, ...]
    durable_tier_available: StrictBool

    def tier(self, name: str) -> TierResult:
        """Return one tier result, or raise ``KeyError`` for an unknown tier."""
        for result in self.tiers:
            if result.tier == name:
                return result
        raise KeyError(name)


def _closed(reasons: Iterable[str]) -> tuple[str, ...]:
    """Return reasons as a sorted, deduplicated closed set."""
    return tuple(sorted(set(reasons)))


def _identity_reasons(
    identity: IdentitySurface, declared: tuple[tuple[str, str], ...]
) -> list[str]:
    return [reason for attribute, reason in declared if not getattr(identity, attribute)]


def _operations(surface: ProviderSurface, names: tuple[str, ...]) -> list[OperationSurface | None]:
    resolved: list[OperationSurface | None] = []
    for name in names:
        try:
            resolved.append(surface.operation(name))
        except KeyError:
            resolved.append(None)
    return resolved


def _structured_reasons(operations: Iterable[OperationSurface | None]) -> list[str]:
    reasons: list[str] = []
    for operation in operations:
        if operation is None:
            reasons.append("missing_operation")
        elif not operation.structured_output:
            reasons.append("missing_structured_output")
    return reasons


def _resolution_reasons(operation: OperationSurface | None) -> list[str]:
    if operation is None:
        return ["missing_operation"]
    reasons: list[str] = []
    if not operation.structured_output:
        reasons.append("missing_structured_output")
    if operation.exact_selector is False:
        reasons.append("missing_exact_selector")
    if operation.total_signal is False:
        reasons.append("missing_total")
    if operation.truncation_signal is False:
        reasons.append("missing_truncation_signal")
    if operation.structured_not_found is False:
        reasons.append("unstructured_not_found")
    return reasons


def _edge_reasons(operation: OperationSurface | None) -> list[str]:
    if operation is None:
        return ["missing_operation"]
    reasons: list[str] = []
    if not operation.structured_output:
        reasons.append("missing_structured_output")
    if operation.edge_provenance is False:
        reasons.append("missing_edge_provenance")
    if operation.total_signal is False or operation.truncation_signal is False:
        reasons.append("missing_completeness_signal")
    if operation.exact_selector is False:
        reasons.append("missing_exact_binding")
    if operation.declared_traversal is False:
        reasons.append("undeclared_depth_semantics")
    if operation.declared_selection is False:
        reasons.append("undeclared_test_selection_contract")
    return reasons


def _l0(surface: ProviderSurface) -> TierResult:
    reasons = _identity_reasons(surface.identity, _L0_IDENTITY_REASONS)
    reasons.extend(_structured_reasons(_operations(surface, _L0_OPERATIONS)))
    closed = _closed(reasons)
    return TierResult(
        tier="L0",
        title="Index diagnostics",
        verdict="blocked" if closed else "qualified",
        operations=_L0_OPERATIONS,
        reasons=closed,
    )


def _l1(surface: ProviderSurface) -> TierResult:
    missing = _closed(
        "missing_operation"
        for operation in _operations(surface, _L1_OPERATIONS)
        if operation is None
    )
    return TierResult(
        tier="L1",
        title="Advisory retrieval",
        verdict="blocked" if missing else "advisory",
        operations=_L1_OPERATIONS,
        reasons=missing,
    )


def _l2(surface: ProviderSurface) -> TierResult:
    reasons = _identity_reasons(surface.identity, _L2_IDENTITY_REASONS)
    for operation in _operations(surface, _L2_OPERATIONS):
        reasons.extend(_resolution_reasons(operation))
    closed = _closed(reasons)
    return TierResult(
        tier="L2",
        title="Exact resolution",
        verdict="blocked" if closed else "qualified",
        operations=_L2_OPERATIONS,
        reasons=closed,
    )


def _l3(surface: ProviderSurface, exact_resolution_qualified: bool) -> TierResult:
    reasons: list[str] = []
    for operation in _operations(surface, _L3_OPERATIONS):
        reasons.extend(_edge_reasons(operation))
    if not reasons and not exact_resolution_qualified:
        reasons.append("l2_not_qualified")
    closed = _closed(reasons)
    return TierResult(
        tier="L3",
        title="Edges, impact, and test impact",
        verdict="blocked" if closed else "qualified",
        operations=_L3_OPERATIONS,
        reasons=closed,
    )


def evaluate_tiers(surface: ProviderSurface = CODEGRAPH_1_4_1_SURFACE) -> TierAssessment:
    """Return the per-tier verdict for one declared provider surface."""
    exact_resolution = _l2(surface)
    return TierAssessment(
        provider_name=surface.provider_name,
        provider_version=surface.provider_version,
        tiers=(
            _l0(surface),
            _l1(surface),
            exact_resolution,
            _l3(surface, exact_resolution.verdict == "qualified"),
        ),
        durable_tier_available=exact_resolution.verdict == "qualified",
    )
