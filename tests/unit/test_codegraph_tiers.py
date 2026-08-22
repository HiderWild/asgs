"""Deterministic capability tiers replacing the single qualification verdict."""

from __future__ import annotations

import pytest

from asgs.codegraph import (
    CODEGRAPH_1_4_1_SURFACE,
    IdentitySurface,
    OperationSurface,
    ProviderSurface,
    TierAssessment,
    evaluate_tiers,
)

L2_BLOCKED_REASONS = (
    "missing_build_identity",
    "missing_configuration_digest",
    "missing_exact_selector",
    "missing_ignore_digest",
    "missing_input_scope_declaration",
    "missing_total",
    "missing_truncation_signal",
    "unstructured_not_found",
)

L3_BLOCKED_REASONS = (
    "missing_completeness_signal",
    "missing_edge_provenance",
    "missing_exact_binding",
    "undeclared_depth_semantics",
    "undeclared_test_selection_contract",
)


def _complete_identity() -> IdentitySurface:
    return IdentitySurface(
        version=True,
        extraction_version=True,
        build_identity=True,
        configuration_digest=True,
        ignore_digest=True,
        input_scope=True,
        freshness=True,
    )


def _exact_query() -> OperationSurface:
    return OperationSurface(
        name="query",
        structured_output=True,
        exact_selector=True,
        total_signal=True,
        truncation_signal=True,
        structured_not_found=True,
    )


def _surface_with_exact_resolution() -> ProviderSurface:
    operations = tuple(
        _exact_query() if operation.name == "query" else operation
        for operation in CODEGRAPH_1_4_1_SURFACE.operations
    )
    return ProviderSurface(
        provider_name=CODEGRAPH_1_4_1_SURFACE.provider_name,
        provider_version="hypothetical",
        identity=_complete_identity(),
        operations=operations,
    )


def test_assessment_reports_the_pinned_provider() -> None:
    assessment = evaluate_tiers()

    assert isinstance(assessment, TierAssessment)
    assert assessment.provider_name == "codegraph"
    assert assessment.provider_version == "1.4.1"
    assert tuple(tier.tier for tier in assessment.tiers) == ("L0", "L1", "L2", "L3")


def test_l0_diagnostics_are_qualified() -> None:
    tier = evaluate_tiers().tier("L0")

    assert tier.verdict == "qualified"
    assert tier.reasons == ()
    assert tier.operations == ("status",)


def test_l1_retrieval_is_advisory() -> None:
    tier = evaluate_tiers().tier("L1")

    assert tier.verdict == "advisory"
    assert tier.reasons == ()
    assert tier.operations == ("explore", "node", "query")


def test_l2_exact_resolution_is_blocked_with_closed_reasons() -> None:
    tier = evaluate_tiers().tier("L2")

    assert tier.verdict == "blocked"
    assert tier.reasons == L2_BLOCKED_REASONS
    assert tier.operations == ("query",)


def test_l3_edges_and_impact_are_blocked_with_closed_reasons() -> None:
    tier = evaluate_tiers().tier("L3")

    assert tier.verdict == "blocked"
    assert tier.reasons == L3_BLOCKED_REASONS
    assert tier.operations == ("affected", "callees", "callers", "impact")


def test_reasons_are_sorted_and_deduplicated() -> None:
    for tier in evaluate_tiers().tiers:
        assert tier.reasons == tuple(sorted(set(tier.reasons)))


def test_durable_tier_is_unavailable_for_the_pinned_provider() -> None:
    assert evaluate_tiers().durable_tier_available is False


def test_exact_resolution_surface_flips_l2_without_unlocking_l3() -> None:
    assessment = evaluate_tiers(_surface_with_exact_resolution())

    assert assessment.tier("L2").verdict == "qualified"
    assert assessment.tier("L2").reasons == ()
    assert assessment.tier("L3").verdict == "blocked"
    assert assessment.tier("L3").reasons == L3_BLOCKED_REASONS
    assert assessment.durable_tier_available is True


def test_incomplete_identity_alone_blocks_l2() -> None:
    complete = _surface_with_exact_resolution()
    identity = IdentitySurface(
        version=True,
        extraction_version=True,
        build_identity=False,
        configuration_digest=True,
        ignore_digest=True,
        input_scope=True,
        freshness=True,
    )
    surface = ProviderSurface(
        provider_name=complete.provider_name,
        provider_version=complete.provider_version,
        identity=identity,
        operations=complete.operations,
    )

    tier = evaluate_tiers(surface).tier("L2")

    assert tier.verdict == "blocked"
    assert tier.reasons == ("missing_build_identity",)


def test_missing_freshness_blocks_l0() -> None:
    identity = IdentitySurface(
        version=True,
        extraction_version=True,
        build_identity=False,
        configuration_digest=False,
        ignore_digest=False,
        input_scope=False,
        freshness=False,
    )
    surface = ProviderSurface(
        provider_name=CODEGRAPH_1_4_1_SURFACE.provider_name,
        provider_version=CODEGRAPH_1_4_1_SURFACE.provider_version,
        identity=identity,
        operations=CODEGRAPH_1_4_1_SURFACE.operations,
    )

    tier = evaluate_tiers(surface).tier("L0")

    assert tier.verdict == "blocked"
    assert tier.reasons == ("missing_freshness",)


def test_unknown_tier_name_is_rejected() -> None:
    with pytest.raises(KeyError):
        evaluate_tiers().tier("L4")


def test_assessment_is_frozen() -> None:
    assessment = evaluate_tiers()

    with pytest.raises(Exception):
        assessment.durable_tier_available = True  # type: ignore[misc]

    with pytest.raises(Exception):
        assessment.tiers[0].verdict = "blocked"  # type: ignore[misc]


def test_pinned_surface_records_text_only_exploration() -> None:
    explore = CODEGRAPH_1_4_1_SURFACE.operation("explore")
    node = CODEGRAPH_1_4_1_SURFACE.operation("node")

    assert explore.structured_output is False
    assert node.structured_output is False


def test_pinned_surface_records_the_ranked_capped_query() -> None:
    query = CODEGRAPH_1_4_1_SURFACE.operation("query")

    assert query.structured_output is True
    assert query.exact_selector is False
    assert query.total_signal is False
    assert query.truncation_signal is False
