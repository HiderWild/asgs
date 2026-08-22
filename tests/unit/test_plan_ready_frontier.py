"""Pure ready-frontier computation contracts (Phase 6A Task A1 / 6B Task B1).

``compute_ready_frontier`` is the ordinary-mode frontier (§2.3 ①): the Plan
must be active, the Stage planned, and every direct dependency must have a
current-valid StageResult — the same function the ``complete_plan`` preflight
uses.  ``dependency_ready_stage_ids`` and ``ready_stage_ids`` are two separate
sets: a Stage with non-empty ``entry_conditions`` cannot be machine-evaluated,
so it stays dependency-ready only.  An invalid graph (cycle / self reference /
cross-Plan / duplicate dependency) is diagnosable but not executable: both
lists are empty and the diagnostics pass through.

The extreme view (Task B1, §2.3 ④) adds ``extreme_dependency_ready_stage_ids``
and ``extreme_ready_stage_ids`` under the per-node speculative-start rules: a
Stage may start on a preparation mock for a direct dependency unless it
declares ``speculative_start_forbidden=true`` itself.  The flag never
propagates; ordinary mode ignores it, and the ordinary lists are identical
whether or not the extreme capability is enabled.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import FrozenInstanceError, dataclass

import pytest

from asgs.core_records.completion_service import _stage_current_valid_result
from asgs.errors import ErrorCode
from asgs.plans.frontier import ReadyFrontierStage, ReadyFrontierView, compute_ready_frontier
from asgs.plans.models import PlanStageGraphDiagnostic
from asgs.records import LoadedRecord, RecordSet, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.path_policy import canonical_record_repo_path
from tests.unit.test_execution_transitions import _registry

_TXN = "mcp-" + "a" * 64


@dataclass(frozen=True)
class _MockBinding:
    """A stand-in for the extreme package's MockBindingInfo (B2)."""

    mock_digest: str
    contract_digest: str | None = None


@dataclass(frozen=True)
class _PreparationView:
    """A read-only preparation view keyed by (consumer, dependency)."""

    mock_bindings: Mapping[tuple[str, str], _MockBinding]


def _mb(mock_digest: str, contract_digest: str | None = None) -> _MockBinding:
    return _MockBinding(mock_digest, contract_digest)


def _preparation(
    bindings: Mapping[tuple[str, str], _MockBinding],
) -> _PreparationView:
    return _PreparationView(bindings)


def _extreme(
    records: RecordSet,
    plan_id: str = "plan.one",
    *,
    enabled: bool = True,
    preparation: _PreparationView | None = None,
) -> ReadyFrontierView:
    return compute_ready_frontier(
        records,
        plan_id,
        mode="extreme",
        preparation=preparation,
        extreme_parallel_enabled=enabled,
    )


def _loaded(record_type: str, record_id: str, fields: dict[str, object]) -> LoadedRecord:
    registry = _registry()
    data = with_record_meta(
        {"id": record_id, "type": record_type, **fields},
        1,
        _TXN,
        operation="create",
        new_schema_version=f"asgs-record/{record_type}/v1",
    )
    path = canonical_record_repo_path(".agent-state", record_type, record_id, data)
    return LoadedRecord(
        record_id,
        record_type,
        path,
        data,
        canonical_record_bytes(record_type, data, registry),
    )


def _plan(plan_id: str = "plan.one", execution_status: str = "active") -> LoadedRecord:
    return _loaded(
        "Plan",
        plan_id,
        {
            "summary": "Frontier plan",
            "description": "The plan whose ready frontier is computed.",
            "requirement_ids": ["requirement.one"],
            "included_components": [],
            "included_paths": ["src/**"],
            "included_behaviors": [],
            "excluded_components": [],
            "excluded_paths": [],
            "excluded_behaviors": [],
            "execution_status": execution_status,
        },
    )


def _stage(
    stage_id: str,
    plan_id: str = "plan.one",
    status: str = "planned",
    depends_on: tuple[str, ...] = (),
    entry_conditions: tuple[str, ...] = (),
    speculative: bool | None = None,
) -> LoadedRecord:
    fields: dict[str, object] = {
        "plan_id": plan_id,
        "ordinal": 1,
        "summary": "Frontier stage",
        "description": "One stage of the frontier plan.",
        "status": status,
        "depends_on_stage_ids": list(depends_on),
        "entry_conditions": list(entry_conditions),
        "expected_results": [],
        "completion_conditions": ["The stage completes."],
    }
    if speculative is not None:
        fields["speculative_start_forbidden"] = speculative
    return _loaded("PlanStage", stage_id, fields)


def _stage_result(
    result_id: str,
    stage_id: str,
    plan_id: str = "plan.one",
    observed_at: str = "2026-08-12T00:00:00Z",
) -> LoadedRecord:
    return _loaded(
        "StageResult",
        result_id,
        {
            "stage_id": stage_id,
            "plan_id": plan_id,
            "subject_type": "stage",
            "subject_id": stage_id,
            "outcome": "passed",
            "test_evidence_ids": ["evidence.one"],
            "observed_at": observed_at,
        },
    )


def _records(*records: LoadedRecord) -> RecordSet:
    return RecordSet({record.record_id: record for record in records})


def test_single_node_plan_frontier() -> None:
    view = compute_ready_frontier(_records(_plan(), _stage("stage.a")), "plan.one")

    assert view.plan_execution_status == "active"
    assert view.dependency_ready_stage_ids == ("stage.a",)
    assert view.ready_stage_ids == ("stage.a",)
    assert view.stages == (ReadyFrontierStage("stage.a", True, True, (), "ready"),)
    assert view.graph_valid is True
    assert view.diagnostics == ()


def test_isolated_stage_and_multiple_components_all_advance() -> None:
    records = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.b", depends_on=("stage.a",)),
        _stage("stage.c"),
        _stage("stage.d"),
        _stage("stage.e", depends_on=("stage.d",)),
    )

    view = compute_ready_frontier(records, "plan.one")

    assert view.dependency_ready_stage_ids == ("stage.a", "stage.c", "stage.d")
    assert view.ready_stage_ids == ("stage.a", "stage.c", "stage.d")
    assert tuple(stage.reason for stage in view.stages) == (
        "ready",
        "blocked_by_results",
        "ready",
        "ready",
        "blocked_by_results",
    )


def test_fork_both_dependents_become_ready_once_the_root_has_a_result() -> None:
    records = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.b", depends_on=("stage.a",)),
        _stage("stage.c", depends_on=("stage.a",)),
    )

    blocked = compute_ready_frontier(records, "plan.one")

    assert blocked.dependency_ready_stage_ids == ("stage.a",)
    b_stage, c_stage = blocked.stages[1], blocked.stages[2]
    assert (b_stage.dependency_ready, b_stage.reason, b_stage.blocked_dependency_ids) == (
        False,
        "blocked_by_results",
        ("stage.a",),
    )
    assert (c_stage.dependency_ready, c_stage.reason, c_stage.blocked_dependency_ids) == (
        False,
        "blocked_by_results",
        ("stage.a",),
    )

    with_result = compute_ready_frontier(
        _records(*records.by_id.values(), _stage_result("result.a", "stage.a")),
        "plan.one",
    )

    assert with_result.dependency_ready_stage_ids == ("stage.a", "stage.b", "stage.c")
    assert with_result.ready_stage_ids == ("stage.a", "stage.b", "stage.c")


def test_join_waits_for_every_dependency_result() -> None:
    base = (
        _plan(),
        _stage("stage.a"),
        _stage("stage.b", depends_on=("stage.a",)),
        _stage("stage.c", depends_on=("stage.a",)),
        _stage("stage.d", depends_on=("stage.b", "stage.c")),
    )
    partial = _records(
        *base,
        _stage_result("result.a", "stage.a"),
        _stage_result("result.b", "stage.b"),
    )

    view = compute_ready_frontier(partial, "plan.one")

    d_stage = next(stage for stage in view.stages if stage.stage_id == "stage.d")
    assert (d_stage.dependency_ready, d_stage.reason, d_stage.blocked_dependency_ids) == (
        False,
        "blocked_by_results",
        ("stage.c",),
    )
    assert "stage.d" not in view.dependency_ready_stage_ids

    full = _records(
        *base,
        _stage_result("result.a", "stage.a"),
        _stage_result("result.b", "stage.b"),
        _stage_result("result.c", "stage.c"),
    )

    joined = compute_ready_frontier(full, "plan.one")

    assert joined.dependency_ready_stage_ids == ("stage.a", "stage.b", "stage.c", "stage.d")
    assert joined.ready_stage_ids == ("stage.a", "stage.b", "stage.c", "stage.d")


def test_linear_chain_frontier_advances_step_by_step() -> None:
    records = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.b", depends_on=("stage.a",)),
        _stage("stage.c", depends_on=("stage.b",)),
    )

    assert compute_ready_frontier(records, "plan.one").ready_stage_ids == ("stage.a",)

    after_a = _records(*records.by_id.values(), _stage_result("result.a", "stage.a"))
    assert compute_ready_frontier(after_a, "plan.one").ready_stage_ids == (
        "stage.a",
        "stage.b",
    )

    after_b = _records(*after_a.by_id.values(), _stage_result("result.b", "stage.b"))
    assert compute_ready_frontier(after_b, "plan.one").ready_stage_ids == (
        "stage.a",
        "stage.b",
        "stage.c",
    )


def test_entry_conditions_keep_a_stage_out_of_the_ready_list_only() -> None:
    records = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.gated", depends_on=("stage.a",), entry_conditions=("gate open",)),
    )

    view = compute_ready_frontier(
        _records(*records.by_id.values(), _stage_result("result.a", "stage.a")),
        "plan.one",
    )

    assert view.dependency_ready_stage_ids == ("stage.a", "stage.gated")
    assert view.ready_stage_ids == ("stage.a",)
    gated = view.stages[1]
    assert (gated.dependency_ready, gated.entry_ready, gated.reason) == (
        True,
        False,
        "entry_conditions_pending",
    )


@pytest.mark.parametrize("status", ["cancelled", "active", "completed"])
def test_non_planned_stages_appear_in_neither_list(status: str) -> None:
    view = compute_ready_frontier(
        _records(_plan(), _stage("stage.a", status=status)),
        "plan.one",
    )

    assert view.dependency_ready_stage_ids == ()
    assert view.ready_stage_ids == ()
    assert view.stages[0].reason == "status_not_activatable"
    assert view.stages[0].dependency_ready is False


@pytest.mark.parametrize("execution_status", ["not_started", "completed", "cancelled"])
def test_inactive_plan_blocks_every_stage(execution_status: str) -> None:
    view = compute_ready_frontier(
        _records(_plan(execution_status=execution_status), _stage("stage.a")),
        "plan.one",
    )

    assert view.plan_execution_status == execution_status
    assert view.dependency_ready_stage_ids == ()
    assert view.ready_stage_ids == ()
    assert view.stages[0].reason == "plan_not_active"


def test_missing_plan_yields_a_none_status_view() -> None:
    view = compute_ready_frontier(_records(_stage("stage.a")), "plan.one")

    assert view.plan_execution_status is None
    assert view.dependency_ready_stage_ids == ()
    assert view.ready_stage_ids == ()
    assert view.stages[0].reason == "plan_not_active"


def test_cycle_graph_is_diagnosable_but_not_executable() -> None:
    records = _records(
        _plan(),
        _stage("stage.a", depends_on=("stage.b",)),
        _stage("stage.b", depends_on=("stage.a",)),
        _stage("stage.c"),
    )

    view = compute_ready_frontier(records, "plan.one")

    assert view.graph_valid is False
    assert view.dependency_ready_stage_ids == ()
    assert view.ready_stage_ids == ()
    assert all(stage.reason == "invalid_graph" for stage in view.stages)
    assert view.diagnostics == (
        PlanStageGraphDiagnostic(
            code=ErrorCode.DEPENDENCY_CYCLE,
            reason="cycle",
            plan_id="plan.one",
            stage_ids=("stage.a", "stage.b"),
        ),
    )


def test_self_reference_graph_is_diagnosable_but_not_executable() -> None:
    view = compute_ready_frontier(
        _records(_plan(), _stage("stage.a", depends_on=("stage.a",))),
        "plan.one",
    )

    assert view.graph_valid is False
    assert view.dependency_ready_stage_ids == ()
    assert view.ready_stage_ids == ()
    diagnostic = view.diagnostics[0]
    assert diagnostic.code is ErrorCode.DEPENDENCY_CYCLE
    assert diagnostic.reason == "self_reference"


def test_cross_plan_dependency_invalidates_only_the_consuming_plan() -> None:
    records = _records(
        _plan(),
        _stage("stage.consumer", depends_on=("stage.foreign",)),
        _plan("plan.two"),
        _stage("stage.foreign", plan_id="plan.two"),
    )

    consumer = compute_ready_frontier(records, "plan.one")

    assert consumer.graph_valid is False
    assert consumer.dependency_ready_stage_ids == ()
    assert consumer.ready_stage_ids == ()
    assert consumer.diagnostics[0].code is ErrorCode.DEPENDENCY_CROSS_PLAN

    dependency_plan = compute_ready_frontier(records, "plan.two")
    assert dependency_plan.graph_valid is True
    assert dependency_plan.ready_stage_ids == ("stage.foreign",)


def test_another_plans_cycle_does_not_block_this_plan() -> None:
    records = _records(
        _plan(),
        _stage("stage.a"),
        _plan("plan.two"),
        _stage("stage.x", plan_id="plan.two", depends_on=("stage.y",)),
        _stage("stage.y", plan_id="plan.two", depends_on=("stage.x",)),
    )

    view = compute_ready_frontier(records, "plan.one")

    assert view.graph_valid is True
    assert view.ready_stage_ids == ("stage.a",)
    assert view.diagnostics == ()


@pytest.mark.parametrize(
    "results, ready_ids",
    [
        ((), ("stage.a",)),
        ((("result.one", "2026-08-12T00:00:00Z"),), ("stage.a", "stage.b")),
    ],
)
def test_dependency_ready_follows_stage_result_existence(
    results: tuple[tuple[str, str], ...], ready_ids: tuple[str, ...]
) -> None:
    records = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.b", depends_on=("stage.a",)),
        *(
            _stage_result(result_id, "stage.a", observed_at=observed_at)
            for result_id, observed_at in results
        ),
    )

    view = compute_ready_frontier(records, "plan.one")

    assert view.ready_stage_ids == ready_ids


def test_multiple_results_pick_the_latest_observed_at() -> None:
    records = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.b", depends_on=("stage.a",)),
        _stage_result("result.old", "stage.a", observed_at="2026-08-11T00:00:00Z"),
        _stage_result("result.mid", "stage.a", observed_at="2026-08-12T00:00:00Z"),
        _stage_result("result.new", "stage.a", observed_at="2026-08-13T00:00:00Z"),
    )

    current = _stage_current_valid_result(records, "stage.a")
    assert current is not None and current.record_id == "result.new"
    assert compute_ready_frontier(records, "plan.one").ready_stage_ids == (
        "stage.a",
        "stage.b",
    )


def test_observed_at_tie_breaks_on_record_id_like_the_completion_preflight() -> None:
    records = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.b", depends_on=("stage.a",)),
        _stage_result("result.aaa", "stage.a"),
        _stage_result("result.zzz", "stage.a"),
    )

    current = _stage_current_valid_result(records, "stage.a")
    assert current is not None and current.record_id == "result.zzz"
    assert compute_ready_frontier(records, "plan.one").ready_stage_ids == (
        "stage.a",
        "stage.b",
    )


def test_stage_ordinal_and_insertion_order_do_not_change_the_frontier() -> None:
    first = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.b", depends_on=("stage.a",)),
    )
    reordered = _records(
        _plan(),
        _stage("stage.b", depends_on=("stage.a",)),
        _stage("stage.a"),
    )

    assert compute_ready_frontier(first, "plan.one") == compute_ready_frontier(
        reordered, "plan.one"
    )


def test_same_records_twice_yield_identical_views() -> None:
    records = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.b", depends_on=("stage.a",)),
    )

    assert compute_ready_frontier(records, "plan.one") == compute_ready_frontier(
        records, "plan.one"
    )


@pytest.mark.parametrize("declaration", [None, False, True])
def test_speculative_start_forbidden_is_ignored_in_normal_mode(
    declaration: bool | None,
) -> None:
    records = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.b", depends_on=("stage.a",), speculative=declaration),
    )

    view = compute_ready_frontier(
        _records(*records.by_id.values(), _stage_result("result.a", "stage.a")),
        "plan.one",
    )

    assert view.ready_stage_ids == ("stage.a", "stage.b")
    assert view.stages[1].reason == "ready"


def test_extreme_mode_without_enabled_capability_returns_empty_extreme_lists() -> None:
    records = _records(_plan(), _stage("stage.a"))

    normal = compute_ready_frontier(records, "plan.one")
    extreme = compute_ready_frontier(records, "plan.one", mode="extreme")

    assert extreme.mode == "extreme"
    assert extreme.extreme_parallel_enabled is False
    assert extreme.extreme_dependency_ready_stage_ids == ()
    assert extreme.extreme_ready_stage_ids == ()
    # The ordinary frontier is untouched by the extreme capability.
    assert extreme.dependency_ready_stage_ids == normal.dependency_ready_stage_ids
    assert extreme.ready_stage_ids == normal.ready_stage_ids
    assert extreme.stages == normal.stages
    assert extreme.graph_valid is normal.graph_valid


def test_extreme_disabled_yields_empty_extreme_lists_even_with_mock_bindings() -> None:
    records = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.b", depends_on=("stage.a",)),
    )
    preparation = _preparation({("stage.b", "stage.a"): _mb("digest.ab")})

    normal = compute_ready_frontier(records, "plan.one")
    extreme = _extreme(records, enabled=False, preparation=preparation)

    assert extreme.extreme_parallel_enabled is False
    assert extreme.extreme_dependency_ready_stage_ids == ()
    assert extreme.extreme_ready_stage_ids == ()
    assert all(stage.mock_bindings == () for stage in extreme.stages)
    assert extreme.dependency_ready_stage_ids == normal.dependency_ready_stage_ids
    assert extreme.ready_stage_ids == normal.ready_stage_ids
    assert extreme.stages == normal.stages
    assert extreme.graph_valid is normal.graph_valid


def test_extreme_enabled_without_preparation_matches_normal_lists() -> None:
    """No preparation means no mock is available: extreme == ordinary lists."""
    records = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.b", depends_on=("stage.a",)),
    )

    normal = compute_ready_frontier(records, "plan.one")
    extreme = _extreme(records, enabled=True, preparation=None)

    assert extreme.extreme_parallel_enabled is True
    assert extreme.extreme_dependency_ready_stage_ids == normal.dependency_ready_stage_ids
    assert extreme.extreme_ready_stage_ids == normal.ready_stage_ids
    assert extreme.stages == normal.stages
    assert all(stage.mock_bindings == () for stage in extreme.stages)


@pytest.mark.parametrize(
    ("flagged", "expected"),
    [
        # design §7 linear example A→B→C→D→E: the flag on one node restricts
        # only that node.  A flagged Stage with a missing direct result is
        # excluded; every other consumer still starts on its mock.
        ("stage.a", ("stage.a", "stage.b", "stage.d", "stage.e")),
        ("stage.b", ("stage.a", "stage.d", "stage.e")),
        ("stage.c", ("stage.a", "stage.b", "stage.d", "stage.e")),
        # design §6: an unflagged successor may still mock a flagged Stage
        # (E's Mock(D→E) edge is the consumer's local input, not D's flag).
        ("stage.d", ("stage.a", "stage.b", "stage.e")),
        ("stage.e", ("stage.a", "stage.b", "stage.d")),
    ],
)
def test_extreme_linear_example_flag_restricts_only_the_flagged_stage(
    flagged: str, expected: tuple[str, ...]
) -> None:
    records = _records(
        _plan(),
        _stage("stage.a", speculative=flagged == "stage.a" or None),
        _stage("stage.b", depends_on=("stage.a",), speculative=flagged == "stage.b" or None),
        _stage("stage.c", depends_on=("stage.b",), speculative=flagged == "stage.c" or None),
        _stage("stage.d", depends_on=("stage.c",), speculative=flagged == "stage.d" or None),
        _stage("stage.e", depends_on=("stage.d",), speculative=flagged == "stage.e" or None),
    )
    preparation = _preparation(
        {
            ("stage.b", "stage.a"): _mb("digest.ab"),
            ("stage.d", "stage.c"): _mb("digest.cd"),
            ("stage.e", "stage.d"): _mb("digest.de"),
        }
    )

    view = _extreme(records, preparation=preparation)

    assert view.extreme_dependency_ready_stage_ids == expected
    assert view.extreme_ready_stage_ids == expected


def test_extreme_linear_example_mock_bindings_and_ordinary_lists_stay_intact() -> None:
    records = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.b", depends_on=("stage.a",)),
        _stage("stage.c", depends_on=("stage.b",), speculative=True),
        _stage("stage.d", depends_on=("stage.c",)),
        _stage("stage.e", depends_on=("stage.d",)),
    )
    preparation = _preparation(
        {
            ("stage.b", "stage.a"): _mb("digest.ab"),
            ("stage.d", "stage.c"): _mb("digest.cd", "contract.c"),
            ("stage.e", "stage.d"): _mb("digest.de"),
        }
    )

    view = _extreme(records, preparation=preparation)

    # Ordinary frontier advances only one step; stage rows are untouched.
    assert view.dependency_ready_stage_ids == ("stage.a",)
    assert view.ready_stage_ids == ("stage.a",)
    b_stage = next(stage for stage in view.stages if stage.stage_id == "stage.b")
    assert (b_stage.dependency_ready, b_stage.reason) == (False, "blocked_by_results")
    # Per-stage mock bindings name the mocked dependency edges.
    assert b_stage.mock_bindings == (("stage.a", "digest.ab", None),)
    d_stage = next(stage for stage in view.stages if stage.stage_id == "stage.d")
    assert d_stage.mock_bindings == (("stage.c", "digest.cd", "contract.c"),)
    e_stage = next(stage for stage in view.stages if stage.stage_id == "stage.e")
    assert e_stage.mock_bindings == (("stage.d", "digest.de", None),)
    # The forbidden Stage never consumes a mock of its own.
    c_stage = next(stage for stage in view.stages if stage.stage_id == "stage.c")
    assert c_stage.mock_bindings == ()
    # A flag on C does not tighten B: B's eligibility comes from Mock(A→B).
    assert "stage.b" in view.extreme_dependency_ready_stage_ids
    assert "stage.c" not in view.extreme_dependency_ready_stage_ids


def test_extreme_forbidden_stage_accepts_its_direct_ordinary_result() -> None:
    """A true Stage starts on its predecessor's normal result without tracing
    whether that result was produced from mock inputs (design §6/§7)."""
    records = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.b", depends_on=("stage.a",)),
        _stage("stage.c", depends_on=("stage.b",), speculative=True),
        _stage_result("result.a", "stage.a"),
        _stage_result("result.b", "stage.b"),
    )

    view = _extreme(records)

    assert view.extreme_dependency_ready_stage_ids == ("stage.a", "stage.b", "stage.c")
    assert view.extreme_ready_stage_ids == ("stage.a", "stage.b", "stage.c")


def test_extreme_join_forbidden_stage_needs_every_direct_result() -> None:
    # design §8: A→C(禁止), B→C, C→D, C→E.
    records = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.b"),
        _stage("stage.c", depends_on=("stage.a", "stage.b"), speculative=True),
        _stage("stage.d", depends_on=("stage.c",)),
        _stage("stage.e", depends_on=("stage.c",)),
    )
    # D and E share the same underlying mock of C as two consumer-local inputs.
    preparation = _preparation(
        {
            ("stage.d", "stage.c"): _mb("digest.c"),
            ("stage.e", "stage.c"): _mb("digest.c"),
        }
    )

    partial = _extreme(
        _records(*records.by_id.values(), _stage_result("result.a", "stage.a")),
        preparation=preparation,
    )
    assert partial.extreme_dependency_ready_stage_ids == (
        "stage.a",
        "stage.b",
        "stage.d",
        "stage.e",
    )
    assert "stage.c" not in partial.extreme_dependency_ready_stage_ids

    full = _extreme(
        _records(
            *records.by_id.values(),
            _stage_result("result.a", "stage.a"),
            _stage_result("result.b", "stage.b"),
        ),
        preparation=preparation,
    )
    assert full.extreme_dependency_ready_stage_ids == (
        "stage.a",
        "stage.b",
        "stage.c",
        "stage.d",
        "stage.e",
    )
    d_stage = next(stage for stage in full.stages if stage.stage_id == "stage.d")
    e_stage = next(stage for stage in full.stages if stage.stage_id == "stage.e")
    assert d_stage.mock_bindings == (("stage.c", "digest.c", None),)
    assert e_stage.mock_bindings == (("stage.c", "digest.c", None),)


@pytest.mark.parametrize("declaration", [None, False, True])
def test_extreme_flag_three_states_omitted_false_true(declaration: bool | None) -> None:
    records = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.b", depends_on=("stage.a",), speculative=declaration),
    )
    preparation = _preparation({("stage.b", "stage.a"): _mb("digest.ab")})

    view = _extreme(records, preparation=preparation)

    if declaration is True:
        assert view.extreme_dependency_ready_stage_ids == ("stage.a",)
    else:
        assert view.extreme_dependency_ready_stage_ids == ("stage.a", "stage.b")


def test_extreme_lists_exclude_non_planned_and_non_active_stages() -> None:
    records = _records(
        _plan(),
        _stage("stage.done", status="completed"),
        _stage("stage.pending"),
    )
    view = _extreme(records)
    assert view.extreme_dependency_ready_stage_ids == ("stage.pending",)
    assert view.extreme_ready_stage_ids == ("stage.pending",)

    inactive = _records(_plan(execution_status="not_started"), _stage("stage.a"))
    stalled = _extreme(inactive)
    assert stalled.extreme_dependency_ready_stage_ids == ()
    assert stalled.extreme_ready_stage_ids == ()


def test_extreme_lists_stay_empty_for_invalid_graphs() -> None:
    records = _records(
        _plan(),
        _stage("stage.a", depends_on=("stage.b",)),
        _stage("stage.b", depends_on=("stage.a",)),
    )

    view = _extreme(records)

    assert view.graph_valid is False
    assert view.extreme_dependency_ready_stage_ids == ()
    assert view.extreme_ready_stage_ids == ()


def test_extreme_entry_conditions_keep_a_stage_dependency_ready_only() -> None:
    records = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.gated", depends_on=("stage.a",), entry_conditions=("gate open",)),
    )
    preparation = _preparation({("stage.gated", "stage.a"): _mb("digest.ga")})

    view = _extreme(records, preparation=preparation)

    assert view.extreme_dependency_ready_stage_ids == ("stage.a", "stage.gated")
    assert view.extreme_ready_stage_ids == ("stage.a",)


def test_same_records_and_preparation_twice_yield_identical_extreme_views() -> None:
    records = _records(
        _plan(),
        _stage("stage.a"),
        _stage("stage.b", depends_on=("stage.a",)),
        _stage("stage.c", depends_on=("stage.b",), speculative=True),
    )
    preparation = _preparation({("stage.b", "stage.a"): _mb("digest.ab")})

    assert _extreme(records, preparation=preparation) == _extreme(records, preparation=preparation)


def test_frontier_dtos_are_frozen() -> None:
    stage = ReadyFrontierStage("stage.a", True, True, (), "ready")
    view = ReadyFrontierView(
        plan_id="plan.one",
        mode="normal",
        extreme_parallel_enabled=False,
        extreme_dependency_ready_stage_ids=(),
        extreme_ready_stage_ids=(),
        plan_execution_status="active",
        dependency_ready_stage_ids=("stage.a",),
        ready_stage_ids=("stage.a",),
        stages=(stage,),
        graph_valid=True,
        diagnostics=(),
    )

    with pytest.raises(FrozenInstanceError):
        stage.reason = "blocked_by_results"
    with pytest.raises(FrozenInstanceError):
        view.ready_stage_ids = ()
    with pytest.raises(FrozenInstanceError):
        view.extreme_ready_stage_ids = ()
