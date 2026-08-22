"""pytest / Playwright runner adapters with coverage.py collection (Task 2).

The runner executes a binding's test paths in a subprocess (``python -m
pytest`` from the project root with ``PYTHONPATH=src``), collects junitxml,
coverage.json and a stdout log under ``{state_root}/local/test_runs/{run_id}/``
and maps the observation through the fixed §2.3 classification.  It never
writes records itself — artifacts only, in the Git-ignored local area.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from subprocess import CompletedProcess
from uuid import uuid4

import pytest

from asgs.execution import runners
from asgs.project import ProjectContext, ProjectManifest
from asgs.transactions.hashing import blob_hash

# A real, already-green unit test file in this repository: the plan's red test
# runs an existing repo test through the runner end to end.
_REAL_GREEN_FILE = "tests/unit/test_evidence_digest.py"


def _run_id() -> str:
    return f"run-{uuid4().hex[:12]}"


def _context(root: Path) -> ProjectContext:
    manifest = ProjectManifest(
        schema="asgs-project/v1",
        project_id=uuid4(),
        project_name="runner-test-project",
        state_root=".agent-state",
        engine_version="1.0.0",
        registry_revision=1,
    )
    return ProjectContext(
        root=root,
        state_root=root / ".agent-state",
        manifest_path=root / ".asgs.yaml",
        manifest=manifest,
    )


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _mini_project_green(root: Path) -> None:
    _write(root, "src/mini/__init__.py", "")
    _write(root, "src/mini/impl.py", "def double(value: int) -> int:\n    return value * 2\n")
    _write(
        root,
        "tests/unit/test_pass.py",
        "from mini.impl import double\n\ndef test_pass() -> None:\n    assert double(21) == 42\n",
    )


def _mini_project_red(root: Path) -> None:
    _write(
        root,
        "tests/unit/test_fail.py",
        "def test_fail() -> None:\n    assert 1 == 2\n",
    )


def _mini_project_collection_error(root: Path) -> None:
    _write(
        root,
        "tests/unit/test_broken.py",
        "import nonexistent_asgs_module  # noqa: F401\n\ndef test_never() -> None:\n    pass\n",
    )


def _mini_project_playwright(root: Path) -> None:
    _write(
        root,
        "tests/ui/test_playwright_smoke.py",
        "from playwright.sync_api import sync_playwright\n\n"
        "def test_ui_smoke() -> None:\n"
        "    with sync_playwright() as p:\n"
        "        browser = p.chromium.launch(headless=True)\n"
        "        try:\n"
        "            page = browser.new_page()\n"
        "            page.set_content('<h1>asgs-runner</h1>')\n"
        "            assert page.locator('h1').text_content() == 'asgs-runner'\n"
        "        finally:\n"
        "            browser.close()\n",
    )


def _write_script(root: Path, rel: str, *, nt: str, sh: str) -> str:
    """Write an executable mini script; return its project-root-relative path.

    ``nt`` is the batch body (Windows, ``.cmd``), ``sh`` the shell body
    (POSIX, ``.sh`` with the executable bit set).
    """
    if os.name == "nt":
        ext, body = ".cmd", "@echo off\r\n" + nt
    else:
        ext, body = ".sh", "#!/bin/sh\n" + sh
    path = root / f"{rel}{ext}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o755)
    return f"{rel}{ext}"


def _shell_command(rel: str) -> str:
    """Make a repo-relative path usable as a shell command line.

    cmd.exe parses ``scripts/build.cmd`` as the command ``scripts`` with a
    ``/build.cmd`` flag; the backslash form executes the batch file.
    """
    return rel.replace("/", "\\") if os.name == "nt" else rel


@pytest.fixture(scope="module")
def chromium_launchable() -> bool:
    """Probe the real browser once; the playwright test skips honestly when absent."""
    from playwright.sync_api import sync_playwright

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            browser.close()
    except Exception:
        return False
    return True


class TestRealPytestRuns:
    def test_green_run_classifies_passed_and_writes_artifacts(self, tmp_path: Path) -> None:
        _mini_project_green(tmp_path)
        run_id = _run_id()
        result = runners.pytest_runner(
            _context(tmp_path), run_id=run_id, paths=("tests/unit/test_pass.py",)
        )
        assert result.run_id == run_id
        assert len(result.outcomes) == 1
        outcome = result.outcomes[0]
        assert outcome.outcome == "passed"
        assert outcome.failure_class is None
        assert outcome.evidence_kind == "assertion_report"
        assert outcome.detail == "all passed: tests=1"
        assert result.duration_s >= 0
        kinds = {artifact.kind for artifact in result.artifacts}
        assert {"junitxml", "coverage", "log"} <= kinds
        run_dir = tmp_path / ".agent-state" / "local" / "test_runs" / run_id
        assert (run_dir / "junit.xml").is_file()
        assert (run_dir / "out.log").is_file()
        assert (run_dir / "coverage.json").is_file()
        for artifact in result.artifacts:
            assert artifact.path.startswith(".agent-state/local/test_runs/")
            assert "\\" not in artifact.path
            assert artifact.digest == blob_hash((tmp_path / artifact.path).read_bytes())
        # The runner writes no records, only local artifacts.
        assert not (tmp_path / ".agent-state" / "records").exists()

    def test_failing_run_classifies_assertion_failed(self, tmp_path: Path) -> None:
        _mini_project_red(tmp_path)
        result = runners.pytest_runner(
            _context(tmp_path), run_id=_run_id(), paths=("tests/unit/test_fail.py",)
        )
        outcome = result.outcomes[0]
        assert outcome.outcome == "failed"
        assert outcome.failure_class == "assertion_failed"
        assert outcome.evidence_kind == "assertion_report"
        assert (
            tmp_path / ".agent-state" / "local" / "test_runs" / result.run_id / "junit.xml"
        ).is_file()

    def test_collection_error_classifies_driver_error(self, tmp_path: Path) -> None:
        _mini_project_collection_error(tmp_path)
        result = runners.pytest_runner(
            _context(tmp_path), run_id=_run_id(), paths=("tests/unit/test_broken.py",)
        )
        outcome = result.outcomes[0]
        assert outcome.outcome == "error"
        assert outcome.failure_class == "test_driver_error"
        assert outcome.evidence_kind == "assertion_report"

    def test_real_repo_test_file_runs_green(self) -> None:
        root = Path(__file__).resolve().parents[2]
        context = _context(root)
        result = runners.pytest_runner(
            context, run_id=f"real-{uuid4().hex[:12]}", paths=(_REAL_GREEN_FILE,)
        )
        outcome = result.outcomes[0]
        assert outcome.outcome == "passed"
        assert outcome.failure_class is None
        assert outcome.evidence_kind == "assertion_report"
        run_dir = context.state_root / "local" / "test_runs" / result.run_id
        assert (run_dir / "junit.xml").is_file()
        assert any(artifact.kind == "log" for artifact in result.artifacts)

    def test_timeout_classifies_driver_error(self, tmp_path: Path) -> None:
        _mini_project_green(tmp_path)
        result = runners.pytest_runner(
            _context(tmp_path),
            run_id=_run_id(),
            paths=("tests/unit/test_pass.py",),
            timeout_s=0.001,
        )
        outcome = result.outcomes[0]
        assert outcome.outcome == "error"
        assert outcome.failure_class == "test_driver_error"
        # Partial output is still logged, but never fed to the classifier
        # (a mid-run traceback must not turn a timeout into a crash verdict).
        log = (
            tmp_path / ".agent-state" / "local" / "test_runs" / result.run_id / "out.log"
        ).read_text(encoding="utf-8")
        assert "timed out after" in log

    def test_environment_unavailable_when_pytest_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _mini_project_green(tmp_path)
        monkeypatch.setattr(runners.sys, "executable", str(tmp_path / "no-such-python.exe"))
        run_id = _run_id()
        result = runners.pytest_runner(
            _context(tmp_path), run_id=run_id, paths=("tests/unit/test_pass.py",)
        )
        outcome = result.outcomes[0]
        assert outcome.outcome == "error"
        assert outcome.failure_class == "environment_unavailable"
        assert outcome.evidence_kind == "artifact"
        assert result.artifacts == ()
        # No junit, no run dir at all.
        assert not (tmp_path / ".agent-state" / "local" / "test_runs" / run_id).exists()


class TestCoverageCollection:
    def test_coverage_json_reports_the_measured_source(self, tmp_path: Path) -> None:
        _mini_project_green(tmp_path)
        result = runners.pytest_runner(
            _context(tmp_path), run_id=_run_id(), paths=("tests/unit/test_pass.py",)
        )
        coverage_artifact = next(a for a in result.artifacts if a.kind == "coverage")
        assert coverage_artifact.path.endswith("/coverage.json")
        run_dir = tmp_path / ".agent-state" / "local" / "test_runs" / result.run_id
        payload = json.loads((run_dir / "coverage.json").read_text(encoding="utf-8"))
        assert "files" in payload
        assert any("impl.py" in str(name) for name in payload["files"])
        assert coverage_artifact.digest == blob_hash((run_dir / "coverage.json").read_bytes())

    def test_collection_degrades_when_coverage_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _mini_project_green(tmp_path)
        monkeypatch.setattr(runners, "_coverage_available", lambda *args: False)
        result = runners.pytest_runner(
            _context(tmp_path), run_id=_run_id(), paths=("tests/unit/test_pass.py",)
        )
        assert result.outcomes[0].outcome == "passed"
        kinds = {artifact.kind for artifact in result.artifacts}
        assert kinds == {"junitxml", "log"}
        run_dir = tmp_path / ".agent-state" / "local" / "test_runs" / result.run_id
        assert not (run_dir / "coverage.json").exists()


class _FakeRun:
    """Records every subprocess invocation; probe calls answer --version."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str] | str, Path, dict[str, str], float, bool]] = []

    def __call__(
        self,
        argv: list[str] | str,
        *,
        cwd: Path,
        env: dict[str, str],
        capture_output: bool,
        timeout: float,
        shell: bool = False,
    ) -> CompletedProcess[bytes]:
        self.calls.append((argv, cwd, env, timeout, shell))
        if "--version" in argv:
            return CompletedProcess(argv, 0, b"pytest 8.4.2", b"")
        return CompletedProcess(argv, 0, b"", b"")

    def main_call(self) -> tuple[list[str], Path, dict[str, str], float]:
        for call in self.calls:
            if any(argument.startswith("--junitxml=") for argument in call[0]):
                return call[:4]
        raise AssertionError(f"no run call recorded; calls were: {self.calls}")


def _mocked_run(monkeypatch: pytest.MonkeyPatch) -> _FakeRun:
    fake = _FakeRun()
    # Patch only the function, not the module: the runner also reads
    # subprocess.TimeoutExpired, which must stay the real class.
    monkeypatch.setattr(runners.subprocess, "run", fake)
    return fake


class TestMockedSubprocess:
    def test_run_uses_project_root_cwd_and_pythonpath_src(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = _mocked_run(monkeypatch)
        root = tmp_path
        _mini_project_green(root)
        runners.pytest_runner(_context(root), run_id=_run_id(), paths=("tests/unit/test_pass.py",))
        argv, cwd, env, _timeout = fake.main_call()
        assert argv[0] == runners.sys.executable
        assert cwd == root
        assert env["PYTHONPATH"] == "src"
        assert "--junitxml=" in " ".join(argv)
        assert "-o" in argv and "junit_family=xunit2" in argv

    def test_selector_passes_pytest_kwarg(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = _mocked_run(monkeypatch)
        runners.pytest_runner(
            _context(tmp_path),
            run_id=_run_id(),
            paths=("tests/unit/test_pass.py",),
            selector="test_pass",
        )
        argv, _cwd, _env, _timeout = fake.main_call()
        assert "-k" in argv
        assert argv[argv.index("-k") + 1] == "test_pass"

    def test_coverage_wraps_child_in_coverage_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _mini_project_green(tmp_path)
        fake = _mocked_run(monkeypatch)
        runners.pytest_runner(
            _context(tmp_path), run_id=_run_id(), paths=("tests/unit/test_pass.py",)
        )
        argv, _cwd, _env, _timeout = fake.main_call()
        assert argv[0] == runners.sys.executable
        assert argv[1:3] == ["-m", "coverage"]
        assert argv[3] == "run"
        assert "--source" in argv
        assert argv[argv.index("--source") + 1] == "src"
        m_indices = [i for i, argument in enumerate(argv) if argument == "-m"]
        assert argv[m_indices[-1] + 1] == "pytest"  # the wrapped -m pytest

    def test_playwright_runner_maps_ui_observation_and_copies_screenshots(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write(tmp_path, "test-results/failure.png", "fake png bytes")
        fake = _mocked_run(monkeypatch)
        monkeypatch.setattr(runners, "_playwright_plugin_available", lambda: True)
        result = runners.pytest_runner(
            _context(tmp_path),
            run_id=_run_id(),
            paths=("tests/unit/test_pass.py",),
            runner_id="playwright",
        )
        assert result.outcomes[0].evidence_kind == "ui_observation"
        argv, _cwd, _env, _timeout = fake.main_call()
        assert "--screenshot=only-on-failure" in argv
        screenshot = next(a for a in result.artifacts if a.kind == "screenshot")
        assert screenshot.path.startswith(".agent-state/local/test_runs/")
        assert (tmp_path / screenshot.path).is_file()
        assert screenshot.digest == blob_hash((tmp_path / screenshot.path).read_bytes())

    def test_playwright_runner_without_plugin_omits_screenshot_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = _mocked_run(monkeypatch)
        monkeypatch.setattr(runners, "_playwright_plugin_available", lambda: False)
        runners.pytest_runner(
            _context(tmp_path),
            run_id=_run_id(),
            paths=("tests/unit/test_pass.py",),
            runner_id="playwright",
        )
        argv, _cwd, _env, _timeout = fake.main_call()
        assert "--screenshot=only-on-failure" not in argv

    def test_playwright_helper_runner_selects_ui_observation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _mocked_run(monkeypatch)
        monkeypatch.setattr(runners, "_playwright_plugin_available", lambda: False)
        result = runners.playwright_runner(
            _context(tmp_path), run_id=_run_id(), paths=("tests/unit/test_pass.py",)
        )
        assert result.outcomes[0].evidence_kind == "ui_observation"
        assert result.outcomes[0].outcome == "passed"

    def test_native_test_id_with_playwright_marker_selects_ui_observation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _mocked_run(monkeypatch)
        result = runners.pytest_runner(
            _context(tmp_path),
            run_id=_run_id(),
            paths=("tests/unit/test_pass.py",),
            runner_id="pytest",
            native_test_id="playwright::suite::flow",
        )
        assert result.outcomes[0].evidence_kind == "ui_observation"

    def test_native_test_id_without_marker_keeps_assertion_report(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _mocked_run(monkeypatch)
        result = runners.pytest_runner(
            _context(tmp_path),
            run_id=_run_id(),
            paths=("tests/unit/test_pass.py",),
            runner_id="pytest",
            native_test_id="unit::suite::flow",
        )
        assert result.outcomes[0].evidence_kind == "assertion_report"


class TestRealPlaywrightRun:
    def test_real_playwright_test_runs_green(
        self, tmp_path: Path, chromium_launchable: bool
    ) -> None:
        if not chromium_launchable:
            pytest.skip("Chromium browser unavailable; skipping the real playwright run")
        _mini_project_playwright(tmp_path)
        result = runners.playwright_runner(
            _context(tmp_path),
            run_id=_run_id(),
            paths=("tests/ui/test_playwright_smoke.py",),
        )
        outcome = result.outcomes[0]
        assert outcome.outcome == "passed"
        assert outcome.failure_class is None
        assert outcome.evidence_kind == "ui_observation"
        assert (
            tmp_path / ".agent-state" / "local" / "test_runs" / result.run_id / "junit.xml"
        ).is_file()


class TestRunIdAndArtifactLayout:
    @pytest.mark.parametrize(
        "run_id",
        ["../escape", "a/b", "a\\b", ".hidden", "..", ".", "", "with space", "run:id"],
    )
    def test_unsafe_run_ids_are_rejected(self, tmp_path: Path, run_id: str) -> None:
        with pytest.raises(ValueError):
            runners.run_dir_for(tmp_path / ".agent-state", run_id)

    def test_safe_run_id_resolves_under_test_runs(self, tmp_path: Path) -> None:
        run_dir = runners.run_dir_for(tmp_path / ".agent-state", "run-abc123")
        assert run_dir == tmp_path / ".agent-state" / "local" / "test_runs" / "run-abc123"

    def test_empty_paths_are_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            runners.pytest_runner(_context(tmp_path), run_id=_run_id(), paths=())

    def test_playwright_runs_do_not_collect_screenshots_from_foreign_dirs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Screenshots are copied only from the project's own test-results dir.
        _write(tmp_path, "other-dir/not-ours.png", "noise")
        fake = _mocked_run(monkeypatch)
        monkeypatch.setattr(runners, "_playwright_plugin_available", lambda: False)
        result = runners.pytest_runner(
            _context(tmp_path),
            run_id=_run_id(),
            paths=("tests/unit/test_pass.py",),
            runner_id="playwright",
        )
        assert fake.main_call()
        assert all(artifact.kind != "screenshot" for artifact in result.artifacts)


class TestScriptRunner:
    def test_exit_zero_classifies_passed_with_build_result_evidence(self, tmp_path: Path) -> None:
        root = tmp_path
        target = _write_script(
            root,
            "scripts/ok",
            nt="echo hello-from-script\nexit /b 0",
            sh="echo hello-from-script\nexit 0",
        )
        run_id = _run_id()
        result = runners.script_runner(_context(root), run_id=run_id, paths=(target,))
        assert result.run_id == run_id
        assert len(result.outcomes) == 1
        outcome = result.outcomes[0]
        assert outcome.outcome == "passed"
        assert outcome.failure_class is None
        assert outcome.evidence_kind == "build_result"
        assert outcome.detail == "exit_code=0"
        assert result.duration_s >= 0
        kinds = {artifact.kind for artifact in result.artifacts}
        assert {"log", "exit_code"} <= kinds
        run_dir = root / ".agent-state" / "local" / "test_runs" / run_id
        assert (run_dir / "out.log").is_file()
        assert (run_dir / "exit_code.txt").read_text(encoding="utf-8") == "0"
        assert "hello-from-script" in (run_dir / "out.log").read_text(encoding="utf-8")
        for artifact in result.artifacts:
            assert artifact.path.startswith(".agent-state/local/test_runs/")
            assert "\\" not in artifact.path
            assert artifact.digest == blob_hash((root / artifact.path).read_bytes())
        # The runner writes no records, only local artifacts.
        assert not (root / ".agent-state" / "records").exists()

    def test_nonzero_exit_classifies_driver_error(self, tmp_path: Path) -> None:
        root = tmp_path
        target = _write_script(
            root,
            "scripts/fail",
            nt="echo driver-ouch 1>&2\nexit /b 1",
            sh="echo driver-ouch >&2\nexit 1",
        )
        result = runners.script_runner(_context(root), run_id=_run_id(), paths=(target,))
        outcome = result.outcomes[0]
        assert outcome.outcome == "error"
        assert outcome.failure_class == "test_driver_error"
        assert outcome.evidence_kind == "build_result"
        run_dir = root / ".agent-state" / "local" / "test_runs" / result.run_id
        assert (run_dir / "exit_code.txt").read_text(encoding="utf-8") == "1"
        assert "driver-ouch" in (run_dir / "out.log").read_text(encoding="utf-8")

    def test_crash_signature_in_stderr_classifies_crashed(self, tmp_path: Path) -> None:
        root = tmp_path
        target = _write_script(
            root,
            "scripts/crash",
            nt="echo Traceback: boom 1>&2\nexit /b 1",
            sh="echo Traceback: boom >&2\nexit 1",
        )
        result = runners.script_runner(_context(root), run_id=_run_id(), paths=(target,))
        outcome = result.outcomes[0]
        assert outcome.outcome == "failed"
        assert outcome.failure_class == "system_under_test_crashed"
        assert outcome.evidence_kind == "build_result"
        run_dir = root / ".agent-state" / "local" / "test_runs" / result.run_id
        assert (run_dir / "exit_code.txt").read_text(encoding="utf-8") == "1"
        assert "Traceback" in (run_dir / "out.log").read_text(encoding="utf-8")

    def test_build_hook_runs_first_and_success_passes(self, tmp_path: Path) -> None:
        root = tmp_path
        build = _write_script(
            root,
            "scripts/build",
            nt="echo built > build-marker.txt\nexit /b 0",
            sh="echo built > build-marker.txt\nexit 0",
        )
        target = _write_script(
            root,
            "scripts/ok",
            nt="echo ran > script-marker.txt\nexit /b 0",
            sh="echo ran > script-marker.txt\nexit 0",
        )
        result = runners.script_runner(
            _context(root),
            run_id=_run_id(),
            paths=(target,),
            build_command_id=_shell_command(build),
        )
        assert result.outcomes[0].outcome == "passed"
        assert (root / "build-marker.txt").is_file()
        assert (root / "script-marker.txt").is_file()

    def test_build_hook_failure_classifies_error_and_skips_execution(self, tmp_path: Path) -> None:
        root = tmp_path
        build = _write_script(
            root,
            "scripts/build",
            nt="echo build-broken 1>&2\nexit /b 7",
            sh="echo build-broken >&2\nexit 7",
        )
        target = _write_script(
            root,
            "scripts/ok",
            nt="echo ran > script-marker.txt\nexit /b 0",
            sh="echo ran > script-marker.txt\nexit 0",
        )
        result = runners.script_runner(
            _context(root),
            run_id=_run_id(),
            paths=(target,),
            build_command_id=_shell_command(build),
        )
        outcome = result.outcomes[0]
        assert outcome.outcome == "error"
        assert outcome.failure_class == "test_driver_error"
        assert outcome.evidence_kind == "build_result"
        assert "build failed" in outcome.detail
        # The script itself never ran.
        assert not (root / "script-marker.txt").exists()
        run_dir = root / ".agent-state" / "local" / "test_runs" / result.run_id
        assert (run_dir / "exit_code.txt").read_text(encoding="utf-8") == "7"
        assert "build-broken" in (run_dir / "out.log").read_text(encoding="utf-8")

    def test_missing_executable_classifies_environment_unavailable(self, tmp_path: Path) -> None:
        root = tmp_path
        run_id = _run_id()
        result = runners.script_runner(
            _context(root), run_id=run_id, paths=("scripts/no-such.cmd",)
        )
        outcome = result.outcomes[0]
        assert outcome.outcome == "error"
        assert outcome.failure_class == "environment_unavailable"
        assert outcome.evidence_kind == "artifact"
        assert result.artifacts == ()
        # No run dir at all, mirroring the pytest environment-unavailable path.
        assert not (root / ".agent-state" / "local" / "test_runs" / run_id).exists()

    def test_timeout_classifies_driver_error(self, tmp_path: Path) -> None:
        root = tmp_path
        target = _write_script(
            root,
            "scripts/sleepy",
            nt="ping -n 5 127.0.0.1 >nul\nexit /b 0",
            sh="sleep 5\nexit 0",
        )
        result = runners.script_runner(
            _context(root), run_id=_run_id(), paths=(target,), timeout_s=0.001
        )
        outcome = result.outcomes[0]
        assert outcome.outcome == "error"
        assert outcome.failure_class == "test_driver_error"
        run_dir = root / ".agent-state" / "local" / "test_runs" / result.run_id
        log = (run_dir / "out.log").read_text(encoding="utf-8")
        assert "timed out after" in log
        assert (run_dir / "exit_code.txt").read_text(encoding="utf-8") == "timeout"

    def test_native_test_id_overrides_executable_target(self, tmp_path: Path) -> None:
        root = tmp_path
        target = _write_script(
            root,
            "scripts/other",
            nt="echo hello-native\nexit /b 0",
            sh="echo hello-native\nexit 0",
        )
        result = runners.script_runner(
            _context(root),
            run_id=_run_id(),
            paths=("scripts/not-this.cmd",),
            native_test_id=target,
        )
        assert result.outcomes[0].outcome == "passed"
        log = (root / ".agent-state" / "local" / "test_runs" / result.run_id / "out.log").read_text(
            encoding="utf-8"
        )
        assert "hello-native" in log

    def test_missing_native_test_id_classifies_environment_unavailable(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path
        target = _write_script(
            root,
            "scripts/ok",
            nt="echo hi\nexit /b 0",
            sh="echo hi\nexit 0",
        )
        result = runners.script_runner(
            _context(root),
            run_id=_run_id(),
            paths=(target,),
            native_test_id="scripts/does-not-exist.cmd",
        )
        assert result.outcomes[0].failure_class == "environment_unavailable"

    def test_empty_paths_are_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            runners.script_runner(_context(tmp_path), run_id=_run_id(), paths=())


class TestBinaryRunner:
    def test_binary_runner_shares_script_classification(self, tmp_path: Path) -> None:
        root = tmp_path
        target = _write_script(
            root,
            "bin/hello",
            nt="echo hello-from-binary\nexit /b 0",
            sh="echo hello-from-binary\nexit 0",
        )
        result = runners.binary_runner(_context(root), run_id=_run_id(), paths=(target,))
        outcome = result.outcomes[0]
        assert outcome.outcome == "passed"
        assert outcome.failure_class is None
        assert outcome.evidence_kind == "build_result"
        run_dir = root / ".agent-state" / "local" / "test_runs" / result.run_id
        assert "hello-from-binary" in (run_dir / "out.log").read_text(encoding="utf-8")

    def test_binary_runner_missing_binary_is_environment_unavailable(self, tmp_path: Path) -> None:
        result = runners.binary_runner(
            _context(tmp_path), run_id=_run_id(), paths=("bin/no-such.exe",)
        )
        assert result.outcomes[0].failure_class == "environment_unavailable"


class TestScriptRunnerMocked:
    def test_build_hook_runs_before_script_with_shell(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = _mocked_run(monkeypatch)
        target = _write_script(
            tmp_path,
            "scripts/ok",
            nt="echo hi\nexit /b 0",
            sh="echo hi\nexit 0",
        )
        runners.script_runner(
            _context(tmp_path),
            run_id=_run_id(),
            paths=(target,),
            build_command_id="scripts/build.cmd",
        )
        assert len(fake.calls) == 2
        build_call, script_call = fake.calls
        # Build hook first: the id is treated as a shell command line.
        assert build_call[0] == "scripts/build.cmd"
        assert build_call[4] is True
        # Then the script itself, shell=False: the executable is launched by
        # absolute path (relative batch paths do not resolve on Windows).
        assert script_call[0] == [str(tmp_path / target)]
        assert script_call[4] is False
        assert script_call[1] == tmp_path  # cwd stays the project root
