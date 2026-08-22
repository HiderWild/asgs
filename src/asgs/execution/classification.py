"""Deterministic failure-classification mapping for runner observations.

This is the fixed §2.3 mapping table of the Phase 3A plan (a deterministic
translation of spec §10.6): one structured runner observation maps to exactly
one outcome / failure_class / evidence_kind triple.  The last two table rows
(binding missing, binding changed) never produce usable evidence — the
executor intercepts them at preflight/commit and emits a diagnostic instead —
so this module pins them as stable constants rather than classifying them.
"""

from __future__ import annotations

from dataclasses import dataclass

_KNOWN_RUNNERS = frozenset({"pytest", "playwright", "script", "binary"})

# Crash signatures looked up case-insensitively in captured stderr.  A
# "来源不明的非零退出码不能直接证明产品失败" (spec §10.6): only a recognizable
# crash feature earns failed/system_under_test_crashed, everything else that
# is not a passing run is a driver error.
_CRASH_SIGNATURES = (
    "traceback",
    "segmentation fault",
    "core dumped",
    "fatal python error",
)


@dataclass(frozen=True)
class RunnerObservation:
    """One structured runner observation consumed by the classifier."""

    runner_id: str
    exit_code: int | None
    stderr: str = ""
    tests: int = 0
    errors: int = 0
    failures: int = 0
    runner_available: bool = True

    def __post_init__(self) -> None:
        if self.runner_id not in _KNOWN_RUNNERS:
            raise ValueError(f"unknown runner: {self.runner_id!r}")
        if self.exit_code is not None and type(self.exit_code) is not int:
            raise TypeError("exit code must be an integer or None")
        if type(self.stderr) is not str:
            raise TypeError("stderr must be text")
        if type(self.runner_available) is not bool:
            raise TypeError("runner_available must be a boolean")
        for name in ("tests", "errors", "failures"):
            count = getattr(self, name)
            if type(count) is not int or count < 0:
                raise ValueError(f"{name} must be a non-negative integer")


@dataclass(frozen=True)
class RunClassification:
    """The fixed outcome / failure_class / evidence_kind mapping result."""

    outcome: str
    failure_class: str | None
    evidence_kind: str
    detail: str


# §2.3 rows 9-10: these never produce usable evidence; the executor
# intercepts them at preflight/commit and reports a diagnostic instead.
NOT_RUN_OUTCOME = "not_run"
BINDING_MISSING_FAILURE_CLASS = "binding_missing"
BINDING_CHANGED_FAILURE_CLASS = "binding_changed"


def _signal_death(exit_code: int | None) -> bool:
    """True for signal deaths: negative statuses or 128+N exit codes."""
    return exit_code is not None and (exit_code < 0 or exit_code >= 128)


def _has_crash_signature(stderr: str) -> bool:
    folded = stderr.casefold()
    return any(signature in folded for signature in _CRASH_SIGNATURES)


def _is_crash(exit_code: int | None, stderr: str) -> bool:
    return _has_crash_signature(stderr) or _signal_death(exit_code)


def _environment_unavailable(runner_id: str) -> RunClassification:
    return RunClassification(
        "error",
        "environment_unavailable",
        "artifact",
        f"runner unavailable: {runner_id}",
    )


def _classify_framework(observation: RunnerObservation) -> RunClassification:
    kind = "ui_observation" if observation.runner_id == "playwright" else "assertion_report"
    if observation.errors > 0:
        return RunClassification(
            "error",
            "test_driver_error",
            kind,
            f"collection error: errors={observation.errors}",
        )
    if observation.failures > 0:
        return RunClassification(
            "failed",
            "assertion_failed",
            kind,
            f"assertion failure: failures={observation.failures}",
        )
    if observation.exit_code == 0:
        return RunClassification(
            "passed",
            None,
            kind,
            f"all passed: tests={observation.tests}",
        )
    if _is_crash(observation.exit_code, observation.stderr):
        return RunClassification(
            "failed",
            "system_under_test_crashed",
            kind,
            f"crash: exit_code={observation.exit_code}",
        )
    return RunClassification(
        "error",
        "test_driver_error",
        kind,
        f"unclassified nonzero exit: exit_code={observation.exit_code}",
    )


def _classify_script(observation: RunnerObservation) -> RunClassification:
    if observation.exit_code == 0:
        return RunClassification("passed", None, "build_result", "exit_code=0")
    if _is_crash(observation.exit_code, observation.stderr):
        return RunClassification(
            "failed",
            "system_under_test_crashed",
            "build_result",
            f"crash: exit_code={observation.exit_code}",
        )
    return RunClassification(
        "error",
        "test_driver_error",
        "build_result",
        f"unclassified nonzero exit: exit_code={observation.exit_code}",
    )


def classify_run(observation: RunnerObservation) -> RunClassification:
    """Map one runner observation to the fixed outcome triple (§2.3)."""
    if not observation.runner_available:
        return _environment_unavailable(observation.runner_id)
    if observation.runner_id in ("pytest", "playwright"):
        return _classify_framework(observation)
    return _classify_script(observation)


__all__ = [
    "BINDING_CHANGED_FAILURE_CLASS",
    "BINDING_MISSING_FAILURE_CLASS",
    "NOT_RUN_OUTCOME",
    "RunClassification",
    "RunnerObservation",
    "classify_run",
]
