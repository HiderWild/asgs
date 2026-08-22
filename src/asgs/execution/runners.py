"""pytest / Playwright runner adapters with coverage.py collection.

Task 2 of the Phase 3A plan: a binding's test paths are executed in a
subprocess (``python -m pytest`` from the project root with
``PYTHONPATH=src``) with junitxml (xunit2) collection; when coverage
collection is enabled the child runs under ``python -m coverage run`` so the
measured process is the test process itself, and ``coverage.json`` is exported
into the run directory afterwards.  All artifacts land under
``{state_root}/local/test_runs/{run_id}/`` (the Git-ignored local area from
Phase 2) and the observation is mapped through the fixed §2.3 classification
(``classification.py``).  A runner never writes records — it only produces
artifacts plus the classification that the execute-evidence service consumes.

The playwright runner is the same pytest invocation with
``runner_id="playwright"`` (``evidence_kind="ui_observation"``) and
``--screenshot=only-on-failure`` when the pytest-playwright plugin is present;
any screenshots pytest-playwright leaves under ``test-results/`` are copied
into the run directory as ``screenshot`` artifacts.

Task 3 adds the script / binary runner: ``paths[0]`` (overridable by
``native_test_id``) is executed as a subprocess (``shell=False``, a direct
executable) with the same artifact layout.  An optional ``build_command_id``
runs first as a shell command line (this-iteration minimal semantics); a
failing build classifies ``error``/``test_driver_error`` with no execution.
Non-zero exits map through the fixed §2.3 classification, so a crash
signature in stderr (e.g. ``Traceback``) earns
``failed``/``system_under_test_crashed`` while any other non-zero exit is a
driver error.  A missing executable is ``error``/``environment_unavailable``.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
import xml.etree.ElementTree as ET

from asgs.execution.classification import RunClassification, RunnerObservation, classify_run
from asgs.project import ProjectContext
from asgs.transactions.hashing import blob_hash

_JUNIT_FILENAME = "junit.xml"
_COVERAGE_FILENAME = "coverage.json"
_LOG_FILENAME = "out.log"
_COVERAGE_DATA_FILENAME = ".coverage"
_EXIT_CODE_FILENAME = "exit_code.txt"

_RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


@dataclass(frozen=True)
class RunArtifact:
    """One artifact a run produced, identified for evidence attestation."""

    path: str  # project-root relative (e.g. .agent-state/local/test_runs/<run_id>/coverage.json)
    digest: str  # blob hash
    kind: str  # junitxml / coverage / log / screenshot


@dataclass(frozen=True)
class RunOutcome:
    """The classified observation of one run (single aggregated evidence)."""

    outcome: str  # passed / failed / error (not_run is intercepted before the runner)
    failure_class: str | None
    evidence_kind: str
    detail: str  # summary (exit code, failure counts, ...)


@dataclass(frozen=True)
class RunResult:
    """Everything a runner produced for one binding run."""

    run_id: str  # derived by the caller; names the run directory
    outcomes: tuple[RunOutcome, ...]  # always single-element in this slice
    artifacts: tuple[RunArtifact, ...]
    duration_s: float


def _validate_run_id(run_id: str) -> None:
    """Reject run ids that could escape the test_runs directory."""
    if type(run_id) is not str or not _RUN_ID_PATTERN.match(run_id):
        raise ValueError(f"invalid run id {run_id!r}: must match {_RUN_ID_PATTERN.pattern}")


def run_dir_for(state_root: Path, run_id: str) -> Path:
    """Return ``{state_root}/local/test_runs/{run_id}/``, validating ``run_id``."""
    _validate_run_id(run_id)
    return state_root / "local" / "test_runs" / run_id


def _outcome(classified: RunClassification) -> RunOutcome:
    return RunOutcome(
        outcome=classified.outcome,
        failure_class=classified.failure_class,
        evidence_kind=classified.evidence_kind,
        detail=classified.detail,
    )


def _module_available(context: ProjectContext, env: dict[str, str], module: str) -> bool:
    """True when ``python -m <module> --version`` launches in the project env."""
    try:
        probe = subprocess.run(
            [sys.executable, "-m", module, "--version"],
            cwd=context.root,
            env=env,
            capture_output=True,
            timeout=10.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


def _pytest_available(context: ProjectContext, env: dict[str, str]) -> bool:
    return _module_available(context, env, "pytest")


def _coverage_available(context: ProjectContext, env: dict[str, str]) -> bool:
    return _module_available(context, env, "coverage")


def _playwright_plugin_available() -> bool:
    import importlib.util

    return importlib.util.find_spec("pytest_playwright") is not None


def _artifact(context: ProjectContext, path: Path, kind: str) -> RunArtifact:
    return RunArtifact(
        path=path.relative_to(context.root).as_posix(),
        digest=blob_hash(path.read_bytes()),
        kind=kind,
    )


def _append_log(log_path: Path, line: str) -> None:
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write("\n" + line)


def _int_attr(element: ET.Element, name: str) -> int:
    raw = element.attrib.get(name)
    if raw is None:
        return 0
    try:
        return int(raw)
    except ValueError:
        return 0


def _junit_counts(junit_path: Path) -> tuple[int, int, int]:
    """Return (tests, errors, failures) from the xunit2 report; zero when absent."""
    if not junit_path.is_file():
        return (0, 0, 0)
    try:
        root = ET.parse(junit_path).getroot()
    except (OSError, ET.ParseError):
        return (0, 0, 0)
    suites = [root] if root.tag == "testsuite" else root.findall(".//testsuite")
    return (
        sum(_int_attr(suite, "tests") for suite in suites),
        sum(_int_attr(suite, "errors") for suite in suites),
        sum(_int_attr(suite, "failures") for suite in suites),
    )


def _export_coverage(data_file: Path, outfile: Path) -> bool:
    """Export the child's coverage data file to JSON; False degrades the run."""
    try:
        from coverage import Coverage

        coverage = Coverage(data_file=str(data_file))
        coverage.load()
        coverage.json_report(outfile=str(outfile))
    except Exception:
        return False
    return outfile.is_file()


def _collect_screenshots(context: ProjectContext, run_dir: Path) -> tuple[Path, ...]:
    """Copy pytest-playwright screenshots into the run directory."""
    results = context.root / "test-results"
    if not results.is_dir():
        return ()
    collected: list[Path] = []
    for index, source in enumerate(sorted(results.rglob("*.png"))):
        target = run_dir / f"screenshot-{index}-{source.name}"
        target.write_bytes(source.read_bytes())
        collected.append(target)
    return tuple(collected)


def pytest_runner(
    context: ProjectContext,
    *,
    run_id: str,
    paths: Sequence[str],
    selector: str | None = None,
    native_test_id: str | None = None,
    runner_id: str = "pytest",
    collect_coverage: bool = True,
    coverage_source: Sequence[str] | None = None,
    timeout_s: float = 120.0,
) -> RunResult:
    """Run pytest over ``paths`` in a subprocess and classify the run.

    ``python -m pytest`` runs from the project root with ``PYTHONPATH=src``
    and junitxml (xunit2) collection.  A ``runner_id`` of ``"playwright"`` (or
    a ``native_test_id`` carrying a playwright marker) maps the observation to
    ``evidence_kind="ui_observation"`` and collects failure screenshots.
    Coverage collection measures the resolved source paths via
    ``python -m coverage run`` and exports ``coverage.json`` afterwards;
    collection failure degrades to no coverage artifact without failing the
    run.  Timeout and an unavailable ``python -m pytest`` map through the
    fixed classification (``error``/``test_driver_error`` and
    ``error``/``environment_unavailable`` respectively).
    """
    _validate_run_id(run_id)
    if not paths:
        raise ValueError("pytest runner requires at least one test path")
    started = time.monotonic()
    if runner_id == "playwright" or "playwright" in (native_test_id or ""):
        runner_id = "playwright"
    env = dict(os.environ)
    env["PYTHONPATH"] = "src"
    if not _pytest_available(context, env):
        classified = classify_run(
            RunnerObservation(runner_id=runner_id, exit_code=None, runner_available=False)
        )
        return RunResult(run_id, (_outcome(classified),), (), time.monotonic() - started)

    run_dir = run_dir_for(context.state_root, run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    pytest_args: list[str] = [
        *paths,
        "-q",
        f"--junitxml={run_dir / _JUNIT_FILENAME}",
        "-o",
        "junit_family=xunit2",
    ]
    if selector is not None:
        pytest_args += ["-k", selector]
    if runner_id == "playwright" and _playwright_plugin_available():
        pytest_args += ["--screenshot=only-on-failure"]

    source = (
        list(coverage_source)
        if coverage_source is not None
        else (["src"] if (context.root / "src").is_dir() else [])
    )
    data_file = run_dir / _COVERAGE_DATA_FILENAME
    coverage_enabled = bool(collect_coverage and source and _coverage_available(context, env))
    if coverage_enabled:
        argv = [
            sys.executable,
            "-m",
            "coverage",
            "run",
            "--data-file",
            str(data_file),
            "--source",
            ",".join(source),
            "-m",
            "pytest",
            *pytest_args,
        ]
    else:
        argv = [sys.executable, "-m", "pytest", *pytest_args]

    exit_code: int | None
    stderr_text: str
    log_lines: list[str]
    try:
        completed = subprocess.run(
            argv, cwd=context.root, env=env, capture_output=True, timeout=timeout_s
        )
    except subprocess.TimeoutExpired as error:
        # Partial output is logged but never classified: a mid-run traceback
        # must not turn a timeout into a system-under-test crash verdict.
        exit_code = None
        stderr_text = ""
        log_lines = [
            (error.stdout or b"").decode("utf-8", errors="replace"),
            (error.stderr or b"").decode("utf-8", errors="replace"),
            f"[asgs] runner timed out after {timeout_s:.3f}s",
        ]
    else:
        exit_code = completed.returncode
        stderr_text = completed.stderr.decode("utf-8", errors="replace")
        log_lines = [
            completed.stdout.decode("utf-8", errors="replace"),
            stderr_text,
        ]
    log_path = run_dir / _LOG_FILENAME
    log_path.write_text("\n".join(log_lines), encoding="utf-8")

    artifacts: list[RunArtifact] = []
    junit_path = run_dir / _JUNIT_FILENAME
    if junit_path.is_file():
        artifacts.append(_artifact(context, junit_path, "junitxml"))
    if coverage_enabled and data_file.is_file():
        json_path = run_dir / _COVERAGE_FILENAME
        if _export_coverage(data_file, json_path):
            artifacts.append(_artifact(context, json_path, "coverage"))
        else:
            _append_log(log_path, "[asgs] coverage export failed; no coverage artifact")
    artifacts.append(_artifact(context, log_path, "log"))
    if runner_id == "playwright":
        for screenshot in _collect_screenshots(context, run_dir):
            artifacts.append(_artifact(context, screenshot, "screenshot"))

    tests, errors, failures = _junit_counts(junit_path)
    classified = classify_run(
        RunnerObservation(
            runner_id=runner_id,
            exit_code=exit_code,
            stderr=stderr_text,
            tests=tests,
            errors=errors,
            failures=failures,
        )
    )
    return RunResult(run_id, (_outcome(classified),), tuple(artifacts), time.monotonic() - started)


def playwright_runner(
    context: ProjectContext,
    *,
    run_id: str,
    paths: Sequence[str],
    selector: str | None = None,
    native_test_id: str | None = None,
    collect_coverage: bool = True,
    coverage_source: Sequence[str] | None = None,
    timeout_s: float = 120.0,
) -> RunResult:
    """Run a playwright binding via pytest's playwright plugin.

    The same subprocess pytest invocation as :func:`pytest_runner` with
    ``runner_id="playwright"``: the observation maps to
    ``evidence_kind="ui_observation"`` and any ``--screenshot=only-on-failure``
    outputs under ``test-results/`` are copied into the run directory as
    ``screenshot`` artifacts.
    """
    return pytest_runner(
        context,
        run_id=run_id,
        paths=paths,
        selector=selector,
        native_test_id=native_test_id,
        runner_id="playwright",
        collect_coverage=collect_coverage,
        coverage_source=coverage_source,
        timeout_s=timeout_s,
    )


def _run_executable(
    context: ProjectContext,
    *,
    run_id: str,
    paths: Sequence[str],
    runner_id: str,
    build_command_id: str | None = None,
    native_test_id: str | None = None,
    timeout_s: float = 120.0,
) -> RunResult:
    """Execute ``paths[0]`` (or ``native_test_id``) and classify the run.

    Shared by the script and binary runners.  ``build_command_id`` is the
    plan's this-iteration build hook: when present, the value is executed as
    a shell command line from the project root first, and a failing build
    classifies ``error``/``test_driver_error`` (``build_result`` evidence)
    without executing the target.  stdout/stderr land in
    ``run_dir/out.log`` and the exit code in ``run_dir/exit_code.txt``; a
    missing executable is ``error``/``environment_unavailable`` with no run
    directory at all.
    """
    _validate_run_id(run_id)
    if not paths:
        raise ValueError(f"{runner_id} runner requires at least one path")
    target = native_test_id if native_test_id else paths[0]
    env = dict(os.environ)
    started = time.monotonic()
    if not (context.root / target).is_file():
        classified = classify_run(
            RunnerObservation(runner_id=runner_id, exit_code=None, runner_available=False)
        )
        return RunResult(run_id, (_outcome(classified),), (), time.monotonic() - started)

    run_dir = run_dir_for(context.state_root, run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / _LOG_FILENAME
    exit_code_path = run_dir / _EXIT_CODE_FILENAME

    def _record(exit_code: int | None, lines: list[str]) -> tuple[RunArtifact, ...]:
        log_path.write_text("\n".join(lines), encoding="utf-8")
        exit_code_path.write_text(
            "timeout" if exit_code is None else str(exit_code), encoding="utf-8"
        )
        return (
            _artifact(context, log_path, "log"),
            _artifact(context, exit_code_path, "exit_code"),
        )

    build_output: list[str] = []
    if build_command_id:
        try:
            build = subprocess.run(
                build_command_id,
                shell=True,
                cwd=context.root,
                env=env,
                capture_output=True,
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired as error:
            build_rc: int | None = None
            build_output = [
                (error.stdout or b"").decode("utf-8", errors="replace"),
                (error.stderr or b"").decode("utf-8", errors="replace"),
                f"[asgs] build command timed out after {timeout_s:.3f}s",
            ]
        else:
            build_rc = build.returncode
            build_output = [
                "[asgs] build output:",
                build.stdout.decode("utf-8", errors="replace"),
                build.stderr.decode("utf-8", errors="replace"),
            ]
        if build_rc != 0:
            # A failing build is a driver error with build_result evidence;
            # the target is never executed.
            build_output.append("[asgs] build failed; target not executed")
            detail = (
                "build failed: timed out"
                if build_rc is None
                else f"build failed: exit_code={build_rc}"
            )
            outcome = RunOutcome("error", "test_driver_error", "build_result", detail)
            return RunResult(
                run_id, (outcome,), _record(build_rc, build_output), time.monotonic() - started
            )

    exit_code: int | None
    stderr_text: str
    log_lines: list[str] = list(build_output)
    try:
        # The absolute executable path is passed explicitly: on Windows a
        # relative batch path is not resolvable by the child process even
        # with ``cwd`` set (the resolution happens in the parent).
        completed = subprocess.run(
            [str(context.root / target)],
            cwd=context.root,
            env=env,
            capture_output=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as error:
        # Partial output is logged but never classified: a mid-run traceback
        # must not turn a timeout into a system-under-test crash verdict.
        exit_code = None
        stderr_text = ""
        log_lines += [
            (error.stdout or b"").decode("utf-8", errors="replace"),
            (error.stderr or b"").decode("utf-8", errors="replace"),
            f"[asgs] runner timed out after {timeout_s:.3f}s",
        ]
    except OSError:
        # The pre-check above catches a missing file; anything that still
        # fails to launch is an environment problem, not a product failure.
        classified = classify_run(
            RunnerObservation(runner_id=runner_id, exit_code=None, runner_available=False)
        )
        return RunResult(run_id, (_outcome(classified),), (), time.monotonic() - started)
    else:
        exit_code = completed.returncode
        stderr_text = completed.stderr.decode("utf-8", errors="replace")
        log_lines += [
            completed.stdout.decode("utf-8", errors="replace"),
            stderr_text,
        ]
    classified = classify_run(
        RunnerObservation(runner_id=runner_id, exit_code=exit_code, stderr=stderr_text)
    )
    return RunResult(
        run_id, (_outcome(classified),), _record(exit_code, log_lines), time.monotonic() - started
    )


def script_runner(
    context: ProjectContext,
    *,
    run_id: str,
    paths: Sequence[str],
    build_command_id: str | None = None,
    native_test_id: str | None = None,
    timeout_s: float = 120.0,
) -> RunResult:
    """Run ``paths[0]`` as a script subprocess and classify the run.

    ``paths[0]`` (overridable by ``native_test_id``) is executed directly
    from the project root.  An optional ``build_command_id`` runs first as a
    shell command line (this-iteration minimal semantics); a failing build
    classifies ``error``/``test_driver_error`` with no execution.  Exit 0
    classifies ``passed``/``build_result``; a non-zero exit maps through the
    fixed §2.3 classification — ``failed``/``system_under_test_crashed`` when
    stderr carries a crash signature, ``error``/``test_driver_error``
    otherwise.  Artifacts (the ``out.log`` stdout/stderr log and the
    ``exit_code.txt`` record) land under
    ``{state_root}/local/test_runs/{run_id}/``.
    """
    return _run_executable(
        context,
        run_id=run_id,
        paths=paths,
        runner_id="script",
        build_command_id=build_command_id,
        native_test_id=native_test_id,
        timeout_s=timeout_s,
    )


def binary_runner(
    context: ProjectContext,
    *,
    run_id: str,
    paths: Sequence[str],
    native_test_id: str | None = None,
    timeout_s: float = 120.0,
) -> RunResult:
    """Run ``paths[0]`` as a pre-built binary; shares the script runner.

    Same implementation as :func:`script_runner` with no build hook (a
    binary is assumed pre-built).
    """
    return _run_executable(
        context,
        run_id=run_id,
        paths=paths,
        runner_id="binary",
        native_test_id=native_test_id,
        timeout_s=timeout_s,
    )


__all__ = [
    "RunArtifact",
    "RunOutcome",
    "RunResult",
    "binary_runner",
    "playwright_runner",
    "pytest_runner",
    "run_dir_for",
    "script_runner",
]
