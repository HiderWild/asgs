"""Deterministic failure-classification mapping (§2.3 of the Phase 3A plan).

Every row of the fixed mapping table (runner observation -> outcome /
failure_class / evidence_kind) must map exactly as written.  The last two
rows (binding_missing / binding_changed) never produce usable evidence; the
executor intercepts them at preflight/commit, so they are pinned as stable
constants rather than emitted as classifications.
"""

from __future__ import annotations

import pytest

from asgs.execution.classification import (
    BINDING_CHANGED_FAILURE_CLASS,
    BINDING_MISSING_FAILURE_CLASS,
    NOT_RUN_OUTCOME,
    RunClassification,
    RunnerObservation,
    classify_run,
)


def _pytest(**overrides: object) -> RunnerObservation:
    fields = dict(runner_id="pytest", exit_code=0, tests=3, errors=0, failures=0)
    fields.update(overrides)
    return RunnerObservation(**fields)


def _script(**overrides: object) -> RunnerObservation:
    fields = dict(runner_id="script", exit_code=0, stderr="")
    fields.update(overrides)
    return RunnerObservation(**fields)


class TestPytestRows:
    def test_all_pass(self) -> None:
        classified = classify_run(_pytest())
        assert classified == RunClassification(
            outcome="passed",
            failure_class=None,
            evidence_kind="assertion_report",
            detail="all passed: tests=3",
        )

    def test_assertion_failure(self) -> None:
        classified = classify_run(_pytest(exit_code=1, failures=2, tests=5))
        assert classified.outcome == "failed"
        assert classified.failure_class == "assertion_failed"
        assert classified.evidence_kind == "assertion_report"

    def test_runtime_crash_by_signal(self) -> None:
        # 128+N exit codes are signal deaths (139 == SIGSEGV).
        classified = classify_run(_pytest(exit_code=139, tests=1))
        assert classified.outcome == "failed"
        assert classified.failure_class == "system_under_test_crashed"
        assert classified.evidence_kind == "assertion_report"

    def test_runtime_crash_by_crash_log(self) -> None:
        classified = classify_run(
            _pytest(exit_code=1, stderr="Fatal Python error: Segmentation fault")
        )
        assert classified.outcome == "failed"
        assert classified.failure_class == "system_under_test_crashed"

    def test_collection_error(self) -> None:
        classified = classify_run(_pytest(exit_code=2, errors=1, stderr="Traceback"))
        # A collection/import error prints a Traceback; structure wins so it
        # is a driver error, not a system-under-test crash.
        assert classified.outcome == "error"
        assert classified.failure_class == "test_driver_error"
        assert classified.evidence_kind == "assertion_report"

    def test_nonzero_without_structure_or_signature(self) -> None:
        # Unknown nonzero exits cannot prove product failure: default error.
        classified = classify_run(_pytest(exit_code=3))
        assert classified.outcome == "error"
        assert classified.failure_class == "test_driver_error"
        assert classified.evidence_kind == "assertion_report"

    def test_runner_unavailable(self) -> None:
        classified = classify_run(_pytest(runner_available=False))
        assert classified == RunClassification(
            outcome="error",
            failure_class="environment_unavailable",
            evidence_kind="artifact",
            detail="runner unavailable: pytest",
        )


class TestPlaywrightRows:
    def test_all_pass_uses_ui_observation(self) -> None:
        classified = classify_run(RunnerObservation(runner_id="playwright", exit_code=0, tests=2))
        assert classified.outcome == "passed"
        assert classified.failure_class is None
        assert classified.evidence_kind == "ui_observation"

    def test_assertion_failure_uses_ui_observation(self) -> None:
        classified = classify_run(
            RunnerObservation(runner_id="playwright", exit_code=1, failures=1)
        )
        assert classified.outcome == "failed"
        assert classified.failure_class == "assertion_failed"
        assert classified.evidence_kind == "ui_observation"


class TestScriptBinaryRows:
    def test_exit_zero(self) -> None:
        classified = classify_run(_script())
        assert classified == RunClassification(
            outcome="passed",
            failure_class=None,
            evidence_kind="build_result",
            detail="exit_code=0",
        )

    def test_nonzero_without_signature_is_driver_error(self) -> None:
        classified = classify_run(_script(exit_code=1, stderr="done"))
        assert classified.outcome == "error"
        assert classified.failure_class == "test_driver_error"
        assert classified.evidence_kind == "build_result"

    def test_nonzero_with_traceback_is_crash(self) -> None:
        classified = classify_run(_script(exit_code=1, stderr="Traceback (most recent call last):"))
        assert classified.outcome == "failed"
        assert classified.failure_class == "system_under_test_crashed"
        assert classified.evidence_kind == "build_result"

    @pytest.mark.parametrize(
        "signature",
        ["Segmentation fault", "core dumped", "Fatal Python error"],
    )
    def test_nonzero_with_crash_signature(self, signature: str) -> None:
        classified = classify_run(_script(exit_code=1, stderr=signature))
        assert classified.outcome == "failed"
        assert classified.failure_class == "system_under_test_crashed"

    def test_signal_exit_is_crash_even_without_stderr(self) -> None:
        classified = classify_run(_script(exit_code=137, stderr=""))
        assert classified.failure_class == "system_under_test_crashed"

    def test_binary_uses_same_mapping(self) -> None:
        classified = classify_run(
            RunnerObservation(runner_id="binary", exit_code=2, stderr="no signature")
        )
        assert classified.outcome == "error"
        assert classified.failure_class == "test_driver_error"
        assert classified.evidence_kind == "build_result"


class TestNoEvidenceRows:
    """§2.3 rows 9-10: pinned constants, no usable evidence is produced."""

    def test_binding_missing_constants(self) -> None:
        assert NOT_RUN_OUTCOME == "not_run"
        assert BINDING_MISSING_FAILURE_CLASS == "binding_missing"

    def test_binding_changed_constant(self) -> None:
        assert BINDING_CHANGED_FAILURE_CLASS == "binding_changed"


class TestObservationValidation:
    def test_unknown_runner_id_rejected(self) -> None:
        with pytest.raises(ValueError):
            RunnerObservation(runner_id="mystery", exit_code=0)

    def test_negative_counts_rejected(self) -> None:
        with pytest.raises(ValueError):
            _pytest(tests=-1)
        with pytest.raises(ValueError):
            _pytest(failures=-1)
        with pytest.raises(ValueError):
            _pytest(errors=-1)

    def test_crash_signature_matching_is_case_insensitive(self) -> None:
        classified = classify_run(_script(exit_code=1, stderr="segmentation fault (core dumped)"))
        assert classified.failure_class == "system_under_test_crashed"
