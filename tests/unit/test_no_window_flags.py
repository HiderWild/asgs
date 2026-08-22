"""Git and service-manager subprocess calls must suppress console windows.

On Windows, ``git``/``schtasks`` are console-subsystem executables; without
``CREATE_NO_WINDOW`` every call made by the windowless API server would pop a
visible black console window (observed as a burst of flashes while the overview
reads its committed snapshot).
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest

import asgs.audit.inventory as inventory
import asgs.visualization.git_snapshot as git_snapshot
import asgs.visualization.service_install as service_install
import asgs.visualization.service_v2 as service_v2
import asgs.workspaces as workspaces


def _assert_no_window(kwargs: dict[str, object]) -> None:
    creationflags = int(kwargs.get("creationflags", 0))
    if os.name == "nt":
        assert creationflags & getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    else:
        assert creationflags == 0


class _FakeContext:
    root = Path(".")


def test_git_snapshot_run_git_passes_no_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        captured["kwargs"] = _kwargs
        return subprocess.CompletedProcess(args=[], returncode=0, stdout=b"ok")

    monkeypatch.setattr(git_snapshot.subprocess, "run", fake_run)

    assert git_snapshot._run_git(Path("."), "rev-parse", "HEAD") == b"ok"  # noqa: SLF001
    _assert_no_window(captured["kwargs"])


def test_service_v2_git_output_passes_no_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        captured["kwargs"] = _kwargs
        return subprocess.CompletedProcess(args=[], returncode=0, stdout=b"ok")

    monkeypatch.setattr(service_v2.subprocess, "run", fake_run)

    assert service_v2._git_output(Path("."), "rev-parse", "HEAD") == b"ok"  # noqa: SLF001
    _assert_no_window(captured["kwargs"])


def test_workspaces_git_stdout_passes_no_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["kwargs"] = _kwargs
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="main")

    catalog = workspaces.WorkspaceCatalog(Path("catalog.yaml"))
    monkeypatch.setattr(workspaces.subprocess, "run", fake_run)

    assert (
        catalog._git_stdout(Path("."), "read_branch", "branch", "--show-current")  # noqa: SLF001
        == "main"
    )
    _assert_no_window(captured["kwargs"])


def test_audit_inventory_run_git_passes_no_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        captured["kwargs"] = _kwargs
        return subprocess.CompletedProcess(args=[], returncode=0, stdout=b"ok")

    monkeypatch.setattr(inventory.subprocess, "run", fake_run)

    assert inventory._run_git(_FakeContext(), ("rev-parse", "HEAD"), "op") == b"ok"  # noqa: SLF001
    _assert_no_window(captured["kwargs"])


def test_service_install_default_run_passes_no_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["kwargs"] = _kwargs
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

    monkeypatch.setattr(service_install.subprocess, "run", fake_run)

    result = service_install._default_run(["schtasks", "/Query", "/TN", "x"])  # noqa: SLF001
    assert result.returncode == 0
    _assert_no_window(captured["kwargs"])
