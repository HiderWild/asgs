"""Tests for the visualization instance lifecycle core."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from uuid import UUID

import pytest
from pydantic import ValidationError

import asgs.visualization.instance as instance
from asgs.workspaces import Workspace


_PROJECT_ID = UUID("8ae63f7e-3d0f-4b12-9e7f-4c6cbab077fa")
_WORKSPACE_ID = UUID("2f15e12e-6bf1-41cc-a253-474af4f93e79")


def _state(*, phase: str = "ready", ui_pid: int | None = 202) -> instance.InstanceState:
    return instance.InstanceState(
        phase=phase,
        api_pid=101,
        ui_pid=ui_pid,
        project_root="D:/repo",
        catalog_path="D:/state/workspaces.yaml",
        api_host="127.0.0.1",
        api_port=8765,
        ui_host="127.0.0.1",
        ui_port=4173,
        api_url="http://127.0.0.1:8765",
        ui_url=(
            "http://127.0.0.1:4173/"
            "?api=http%3A%2F%2F127.0.0.1%3A8765"
            "&project=8ae63f7e-3d0f-4b12-9e7f-4c6cbab077fa"
            "&workspace=2f15e12e-6bf1-41cc-a253-474af4f93e79"
        ),
        api_log="D:/state/logs/api.log",
        ui_log="D:/state/logs/ui.log",
        project_id=_PROJECT_ID,
        workspace_id=_WORKSPACE_ID,
    )


def test_instance_state_round_trips_strict_json() -> None:
    state = _state()

    assert instance.InstanceState.model_validate_json(state.model_dump_json(by_alias=True)) == state

    payload = state.model_dump(mode="json")
    payload["unexpected"] = True
    with pytest.raises(ValidationError):
        instance.InstanceState.model_validate(payload)


def test_starting_state_allows_only_the_api_child_to_be_recorded() -> None:
    state = _state(phase="starting", ui_pid=None)

    assert state.phase == "starting"
    assert state.api_pid == 101
    assert state.ui_pid is None


def test_ready_state_requires_both_child_pids() -> None:
    with pytest.raises(ValidationError):
        _state(phase="ready", ui_pid=None)


def test_state_file_is_atomically_round_tripped(tmp_path: Path) -> None:
    state_path = tmp_path / "instance.json"
    state = _state()

    instance._write_state(state_path, state)  # noqa: SLF001

    assert instance._read_state(state_path) == state  # noqa: SLF001
    document = json.loads(state_path.read_text(encoding="utf-8"))
    assert document["schema"] == "asgs-visualization-instance/v1"
    assert "state_schema" not in document
    assert not tuple(tmp_path.glob(".instance.json.*"))


def test_state_write_failure_cleans_the_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "instance.json"

    def fail_replace(_source: object, _target: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(instance.os, "replace", fail_replace)

    with pytest.raises(instance.InstanceRuntimeError) as raised:
        instance._write_state(state_path, _state())  # noqa: SLF001

    assert raised.value.code == "INSTANCE_STATE_WRITE_FAILED"
    assert not state_path.exists()
    assert not tuple(tmp_path.glob(".instance.json.*"))


def test_invalid_state_file_has_a_stable_error(tmp_path: Path) -> None:
    state_path = tmp_path / "instance.json"
    state_path.write_text('{"phase":"unknown"}', encoding="utf-8")

    with pytest.raises(instance.InstanceRuntimeError) as raised:
        instance._read_state(state_path)  # noqa: SLF001

    assert raised.value.code == "INSTANCE_STATE_INVALID"
    assert raised.value.details == {"path": str(state_path)}


@pytest.mark.parametrize(
    ("api_alive", "ui_alive", "expected"),
    [
        (True, True, (101, 202)),
        (True, False, (101,)),
        (False, True, (202,)),
        (False, False, ()),
    ],
)
def test_cleanup_stops_each_live_recorded_pid(
    api_alive: bool, ui_alive: bool, expected: tuple[int, ...]
) -> None:
    alive = {101: api_alive, 202: ui_alive}
    terminated: list[int] = []
    waited: list[tuple[int, float]] = []

    stopped = instance._stop_recorded_processes(  # noqa: SLF001
        _state(),
        is_alive=lambda pid: alive[pid],
        terminate=terminated.append,
        wait=lambda pid, timeout: waited.append((pid, timeout)),
    )

    assert stopped == expected
    assert terminated == list(expected)
    assert waited == [(pid, 5.0) for pid in expected]


def test_cleanup_accepts_a_starting_state_without_a_ui_pid() -> None:
    terminated: list[int] = []

    stopped = instance._stop_recorded_processes(  # noqa: SLF001
        _state(phase="starting", ui_pid=None),
        is_alive=lambda _pid: True,
        terminate=terminated.append,
        wait=lambda _pid, _timeout: None,
    )

    assert stopped == (101,)
    assert terminated == [101]


def test_unknown_port_conflict_reports_the_endpoint_without_process_actions() -> None:
    checked: list[tuple[str, int]] = []

    def is_available(host: str, port: int) -> bool:
        checked.append((host, port))
        return port != 4173

    with pytest.raises(instance.InstanceRuntimeError) as raised:
        instance._ensure_ports_available(  # noqa: SLF001
            (("127.0.0.1", 8765), ("127.0.0.1", 4173)),
            is_available=is_available,
        )

    assert raised.value.code == "PORT_IN_USE"
    assert raised.value.details == {"host": "127.0.0.1", "port": 4173}
    assert checked == [("127.0.0.1", 8765), ("127.0.0.1", 4173)]


def test_windows_background_spawn_flags_are_non_blocking_and_windowless() -> None:
    options = instance._background_spawn_options("win32")  # noqa: SLF001
    creationflags = options["creationflags"]

    assert isinstance(creationflags, int)
    assert creationflags & getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    assert creationflags & getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
    assert creationflags & getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    assert "start_new_session" not in options


def test_posix_background_spawn_uses_a_new_session() -> None:
    options = instance._background_spawn_options("linux")  # noqa: SLF001

    assert options == {"start_new_session": True}


def test_runtime_paths_share_one_platform_state_directory(tmp_path: Path) -> None:
    paths = instance.InstancePaths.under(tmp_path)

    assert paths.root == tmp_path
    assert paths.state == tmp_path / "instance.json"
    assert paths.lock == tmp_path / "instance.lock"
    assert paths.logs == tmp_path / "logs"
    assert os.path.commonpath((paths.state, paths.lock, paths.logs)) == str(tmp_path)


def test_child_interpreter_prefers_base_pythonw_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(instance.sys, "platform", "win32")
    monkeypatch.setattr(instance.sys, "base_prefix", str(Path("D:/base")))
    monkeypatch.setattr(instance.sys, "executable", str(Path("D:/venv/Scripts/python.exe")))
    monkeypatch.setattr(instance.Path, "is_file", lambda self: self.name == "pythonw.exe")

    assert instance._child_interpreter() == str(Path("D:/base/pythonw.exe"))  # noqa: SLF001


def test_child_interpreter_uses_executable_on_posix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(instance.sys, "platform", "linux")
    monkeypatch.setattr(instance.sys, "executable", "/usr/bin/python3")

    assert instance._child_interpreter() == str(Path("/usr/bin/python3"))  # noqa: SLF001


def test_public_arguments_have_no_catalog_override(tmp_path: Path) -> None:
    arguments = instance._arguments(  # noqa: SLF001
        ["start", "--project-root", str(tmp_path), "--api-port", "9001", "--ui-port", "9002"]
    )

    assert arguments.command == "start"
    assert arguments.project_root == tmp_path
    assert arguments.api_port == 9001
    assert arguments.ui_port == 9002
    assert not hasattr(arguments, "catalog")

    with pytest.raises(SystemExit) as raised:
        instance._arguments(  # noqa: SLF001
            ["start", "--project-root", str(tmp_path), "--catalog", str(tmp_path / "x")]
        )
    assert raised.value.code == 2


def test_lifecycle_lock_rejects_a_concurrent_owner(tmp_path: Path) -> None:
    lock_path = tmp_path / "instance.lock"

    with instance._lifecycle_lock(lock_path, timeout=0.1):  # noqa: SLF001
        with pytest.raises(instance.InstanceRuntimeError) as raised:
            with instance._lifecycle_lock(lock_path, timeout=0.1):  # noqa: SLF001
                pytest.fail("concurrent lock unexpectedly acquired")

    assert raised.value.code == "INSTANCE_LOCKED"


def test_readiness_failure_stops_both_started_children_and_removes_starting_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = instance.InstancePaths.under(tmp_path / "runtime")
    workspace = Workspace(
        project_id=_PROJECT_ID,
        workspace_id=_WORKSPACE_ID,
        project_name="fixture",
        branch="main",
        root=tmp_path / "project",
    )

    class Catalog:
        def attach(self, _root: Path) -> Workspace:
            return workspace

    class Process:
        def __init__(self, pid: int) -> None:
            self.pid = pid

    processes = iter((Process(301), Process(302)))
    written: list[tuple[str, int | None]] = []
    terminated: list[int] = []
    waited: list[int] = []
    original_write = instance._write_state  # noqa: SLF001

    def write_state(path: Path, state: instance.InstanceState) -> None:
        written.append((state.phase, state.ui_pid))
        original_write(path, state)

    def fail_readiness(_url: str, _pid: int, _timeout: float) -> None:
        raise instance.InstanceRuntimeError("INSTANCE_READINESS_TIMEOUT", "not ready")

    monkeypatch.setattr(instance, "runtime_paths", lambda: paths)
    monkeypatch.setattr(instance, "workspace_catalog_path", lambda: tmp_path / "catalog.yaml")
    monkeypatch.setattr(instance, "WorkspaceCatalog", lambda _path: Catalog())
    monkeypatch.setattr(instance, "_ensure_ports_available", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(instance, "_spawn_child", lambda *_args, **_kwargs: next(processes))
    monkeypatch.setattr(instance, "_write_state", write_state)
    monkeypatch.setattr(instance, "_wait_ready", fail_readiness)
    monkeypatch.setattr(instance, "_pid_is_alive", lambda _pid: True)
    monkeypatch.setattr(instance, "_terminate_pid", terminated.append)
    monkeypatch.setattr(instance, "_wait_pid", lambda pid, _timeout: waited.append(pid))

    with pytest.raises(instance.InstanceRuntimeError) as raised:
        instance.start_instance(project_root=workspace.root)

    assert raised.value.code == "INSTANCE_READINESS_TIMEOUT"
    assert written == [("starting", None), ("starting", 302)]
    assert terminated == [302, 301]
    assert waited == [302, 301]
    assert not paths.state.exists()


def test_start_forwards_the_exact_ui_origin_to_the_api_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = instance.InstancePaths.under(tmp_path / "runtime")
    workspace = Workspace(
        project_id=_PROJECT_ID,
        workspace_id=_WORKSPACE_ID,
        project_name="fixture",
        branch="main",
        root=tmp_path / "project",
    )

    class Catalog:
        def attach(self, _root: Path) -> Workspace:
            return workspace

    class Process:
        def __init__(self, pid: int) -> None:
            self.pid = pid

    commands: list[list[str]] = []
    processes = iter((Process(401), Process(402)))

    def spawn(command: list[str], _log_path: Path) -> Process:
        commands.append(command)
        return next(processes)

    monkeypatch.setattr(instance, "runtime_paths", lambda: paths)
    monkeypatch.setattr(instance, "workspace_catalog_path", lambda: tmp_path / "catalog.yaml")
    monkeypatch.setattr(instance, "WorkspaceCatalog", lambda _path: Catalog())
    monkeypatch.setattr(instance, "_ensure_ports_available", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(instance, "_spawn_child", spawn)
    monkeypatch.setattr(instance, "_wait_ready", lambda *_args: None)
    monkeypatch.setattr(instance, "_pid_is_alive", lambda _pid: True)

    instance.start_instance(
        project_root=workspace.root,
        api_host="::1",
        api_port=9126,
        ui_host="::1",
        ui_port=8126,
    )

    assert commands[0] == [
        instance._child_interpreter(),  # noqa: SLF001 - exact child command contract.
        "-m",
        "asgs.visualization.server",
        "--host",
        "::1",
        "--port",
        "9126",
        "--catalog",
        str(tmp_path / "catalog.yaml"),
        "--ui-origin",
        "http://[::1]:8126",
    ]


def test_status_is_read_only_even_when_recorded_processes_are_dead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = instance.InstancePaths.under(tmp_path)
    instance._write_state(paths.state, _state())  # noqa: SLF001
    before = paths.state.read_bytes()
    monkeypatch.setattr(instance, "runtime_paths", lambda: paths)
    monkeypatch.setattr(instance, "_pid_is_alive", lambda _pid: False)

    result = instance.status_instance()

    assert result["status"] == "ready"
    assert result["api_alive"] is False
    assert result["ui_alive"] is False
    assert paths.state.read_bytes() == before


def test_main_prints_stable_start_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _state()
    monkeypatch.setattr(instance, "start_instance", lambda **_kwargs: state)

    instance.main(["start", "--project-root", str(tmp_path)])

    document = json.loads(capsys.readouterr().out)
    assert document["status"] == "ready"
    assert document["instance"]["schema"] == "asgs-visualization-instance/v1"
    assert document["instance"]["ui_url"] == state.ui_url


def test_arguments_accept_the_service_subcommands(tmp_path: Path) -> None:
    installed = instance._arguments(  # noqa: SLF001
        ["install-service", "--project-root", str(tmp_path)]
    )
    assert installed.command == "install-service"
    assert installed.api_port == 9125
    assert installed.ui_port == 8125

    uninstalled = instance._arguments(  # noqa: SLF001
        ["uninstall-service", "--project-root", str(tmp_path)]
    )
    assert uninstalled.command == "uninstall-service"

    service_run = instance._arguments(  # noqa: SLF001
        [
            "service-run",
            "--project-root",
            str(tmp_path),
            "--api-port",
            "9001",
            "--ui-port",
            "9002",
        ]
    )
    assert service_run.command == "service-run"
    assert service_run.api_port == 9001
    assert service_run.ui_port == 9002


def test_arguments_honor_service_port_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASGS_BACKEND_PORT", "9100")
    monkeypatch.setenv("ASGS_WEB_UI_PORT", "9200")

    arguments = instance._arguments(  # noqa: SLF001
        ["service-run", "--project-root", str(tmp_path)]
    )

    assert arguments.api_port == 9100
    assert arguments.ui_port == 9200


def test_arguments_reject_out_of_range_service_ports(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as raised:
        instance._arguments(  # noqa: SLF001
            ["service-run", "--project-root", str(tmp_path), "--api-port", "70000"]
        )
    assert raised.value.code == 2


def test_port_owner_that_is_an_asgs_process_is_force_killed_then_rechecked() -> None:
    terminated: list[int] = []
    waited: list[tuple[int, float]] = []

    def is_available(_host: str, _port: int) -> bool:
        # Occupied until the ASGS visualization owner is stopped.
        return bool(terminated)

    instance._ensure_ports_available(  # noqa: SLF001
        (("127.0.0.1", 9125),),
        is_available=is_available,
        port_owner=lambda _host, _port: 555,
        is_asgs_process=lambda pid: pid == 555,
        is_alive=lambda _pid: True,
        terminate=terminated.append,
        wait=lambda pid, timeout: waited.append((pid, timeout)),
    )

    assert terminated == [555]
    assert waited == [(555, instance._STOP_TIMEOUT)]  # noqa: SLF001


def test_non_asgs_port_owner_raises_port_in_use_without_terminating() -> None:
    terminated: list[int] = []

    with pytest.raises(instance.InstanceRuntimeError) as raised:
        instance._ensure_ports_available(  # noqa: SLF001
            (("127.0.0.1", 9125),),
            is_available=lambda _host, _port: False,
            port_owner=lambda _host, _port: 777,
            is_asgs_process=lambda _pid: False,
            is_alive=lambda _pid: True,
            terminate=terminated.append,
            wait=lambda _pid, _timeout: None,
        )

    assert raised.value.code == "PORT_IN_USE"
    assert raised.value.details == {"host": "127.0.0.1", "port": 9125}
    assert terminated == []


def test_undiscoverable_port_owner_raises_port_in_use() -> None:
    terminated: list[int] = []

    with pytest.raises(instance.InstanceRuntimeError) as raised:
        instance._ensure_ports_available(  # noqa: SLF001
            (("127.0.0.1", 9125),),
            is_available=lambda _host, _port: False,
            port_owner=lambda _host, _port: None,
            is_asgs_process=lambda _pid: True,
            is_alive=lambda _pid: True,
            terminate=terminated.append,
            wait=lambda _pid, _timeout: None,
        )

    assert raised.value.code == "PORT_IN_USE"
    assert terminated == []


def test_free_ports_proceed_without_owner_discovery() -> None:
    owners: list[tuple[str, int]] = []

    instance._ensure_ports_available(  # noqa: SLF001
        (("127.0.0.1", 9125), ("127.0.0.1", 8125)),
        is_available=lambda _host, _port: True,
        port_owner=lambda host, port: owners.append((host, port)) or None,
        is_asgs_process=lambda _pid: True,
        is_alive=lambda _pid: True,
        terminate=lambda _pid: None,
        wait=lambda _pid, _timeout: None,
    )

    assert owners == []


def test_start_force_kills_an_unrecorded_asgs_port_owner_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = instance.InstancePaths.under(tmp_path / "runtime")
    workspace = Workspace(
        project_id=_PROJECT_ID,
        workspace_id=_WORKSPACE_ID,
        project_name="fixture",
        branch="main",
        root=tmp_path / "project",
    )

    class Catalog:
        def attach(self, _root: Path) -> Workspace:
            return workspace

    class Process:
        def __init__(self, pid: int) -> None:
            self.pid = pid

    processes = iter((Process(701), Process(702)))
    killed: list[int] = []

    def port_is_available(_host: str, port: int) -> bool:
        # The api port stays occupied until the stale ASGS owner is killed.
        return bool(killed) or port != 9125

    monkeypatch.setattr(instance, "runtime_paths", lambda: paths)
    monkeypatch.setattr(instance, "workspace_catalog_path", lambda: tmp_path / "catalog.yaml")
    monkeypatch.setattr(instance, "WorkspaceCatalog", lambda _path: Catalog())
    monkeypatch.setattr(instance, "_spawn_child", lambda *_args, **_kwargs: next(processes))
    monkeypatch.setattr(instance, "_wait_ready", lambda *_args: None)
    monkeypatch.setattr(instance, "_pid_is_alive", lambda _pid: True)
    monkeypatch.setattr(instance, "_port_is_available", port_is_available)
    monkeypatch.setattr(instance, "_port_owner_pid", lambda _host, _port: 650)
    monkeypatch.setattr(instance, "_is_asgs_visualization_process", lambda pid: pid == 650)
    monkeypatch.setattr(instance, "_terminate_pid", killed.append)
    monkeypatch.setattr(instance, "_wait_pid", lambda _pid, _timeout: None)

    state = instance.start_instance(project_root=workspace.root, api_port=9125, ui_port=8125)

    assert killed == [650]
    assert state.phase == "ready"
    assert state.api_pid == 701
    assert state.ui_pid == 702


def test_start_stops_the_recorded_instance_before_force_killing_an_unrecorded_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = instance.InstancePaths.under(tmp_path / "runtime")
    workspace = Workspace(
        project_id=_PROJECT_ID,
        workspace_id=_WORKSPACE_ID,
        project_name="fixture",
        branch="main",
        root=tmp_path / "project",
    )
    instance._write_state(paths.state, _state())  # noqa: SLF001

    class Catalog:
        def attach(self, _root: Path) -> Workspace:
            return workspace

    class Process:
        def __init__(self, pid: int) -> None:
            self.pid = pid

    processes = iter((Process(801), Process(802)))
    trace: list[str] = []
    killed: list[int] = []

    def stop_state(_state: instance.InstanceState) -> tuple[int, ...]:
        trace.append("stop_state")
        return (101,)

    def port_is_available(_host: str, port: int) -> bool:
        return bool(killed) or port != 9125

    def terminate(pid: int) -> None:
        trace.append(f"kill:{pid}")
        killed.append(pid)

    monkeypatch.setattr(instance, "runtime_paths", lambda: paths)
    monkeypatch.setattr(instance, "workspace_catalog_path", lambda: tmp_path / "catalog.yaml")
    monkeypatch.setattr(instance, "WorkspaceCatalog", lambda _path: Catalog())
    monkeypatch.setattr(instance, "_stop_state", stop_state)
    monkeypatch.setattr(instance, "_spawn_child", lambda *_args, **_kwargs: next(processes))
    monkeypatch.setattr(instance, "_wait_ready", lambda *_args: None)
    monkeypatch.setattr(instance, "_pid_is_alive", lambda _pid: True)
    monkeypatch.setattr(instance, "_port_is_available", port_is_available)
    monkeypatch.setattr(instance, "_port_owner_pid", lambda _host, _port: 650)
    monkeypatch.setattr(instance, "_is_asgs_visualization_process", lambda _pid: True)
    monkeypatch.setattr(instance, "_terminate_pid", terminate)
    monkeypatch.setattr(instance, "_wait_pid", lambda _pid, _timeout: None)

    state = instance.start_instance(project_root=workspace.root, api_port=9125, ui_port=8125)

    assert trace == ["stop_state", "kill:650"]
    assert state.phase == "ready"
    assert state.api_pid == 801
    assert state.ui_pid == 802


def test_is_asgs_visualization_process_matches_the_server_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command_lines = {
        1: "pythonw -m asgs.visualization.server --host 127.0.0.1 --port 9125",
        2: "pythonw -m asgs.visualization.ui_server --host 127.0.0.1 --port 8125",
        3: "python -m asgs.visualization --project-root D:/repo",
        4: r'python.exe "D:/venv/Scripts/asgs-visualization-api.exe" --host 127.0.0.1 --port 9125',
        5: r'python.exe "D:/venv/Scripts/asgs-visualization-ui.exe" --host 127.0.0.1 --port 8125',
        6: "python -m some.other.module",
    }
    monkeypatch.setattr(instance, "_process_command_line", lambda pid: command_lines.get(pid))

    assert instance._is_asgs_visualization_process(1) is True  # noqa: SLF001
    assert instance._is_asgs_visualization_process(2) is True  # noqa: SLF001
    assert instance._is_asgs_visualization_process(3) is True  # noqa: SLF001
    assert instance._is_asgs_visualization_process(4) is True  # noqa: SLF001
    assert instance._is_asgs_visualization_process(5) is True  # noqa: SLF001
    assert instance._is_asgs_visualization_process(6) is False  # noqa: SLF001
    assert instance._is_asgs_visualization_process(99) is False  # noqa: SLF001


def test_is_asgs_visualization_process_matches_any_package_reference_case_insensitively(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command_lines = {
        1: r'python.exe "C:\Work\Asgs.Visualization\runner.exe" --port 9125',
        2: r'python.exe "C:\Work\asgs-visualization-tools\scan.py" --port 8125',
    }
    monkeypatch.setattr(instance, "_process_command_line", lambda pid: command_lines.get(pid))

    assert instance._is_asgs_visualization_process(1) is True  # noqa: SLF001
    assert instance._is_asgs_visualization_process(2) is True  # noqa: SLF001


def test_asgs_process_detection_is_conservative_when_command_line_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(instance, "_process_command_line", lambda _pid: None)

    assert instance._is_asgs_visualization_process(650) is False  # noqa: SLF001


def test_process_command_line_windows_reads_via_powershell_cim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []

    def fake_stdout(command: list[str]) -> str:
        commands.append(command)
        return "pythonw -m asgs.visualization.server --host 127.0.0.1 --port 9125\n"

    monkeypatch.setattr(instance.sys, "platform", "win32")
    monkeypatch.setattr(instance, "_command_stdout", fake_stdout)

    command_line = instance._process_command_line(650)  # noqa: SLF001

    assert command_line == "pythonw -m asgs.visualization.server --host 127.0.0.1 --port 9125"
    assert commands[0][0] == "powershell"
    assert commands[0][1] == "-NoProfile"
    assert "Get-CimInstance Win32_Process -Filter 'ProcessId=650'" in commands[0][-1]


def test_process_command_line_windows_parses_get_cim_single_line_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Get-CimInstance prints the raw command line with no header row, so the
    # first non-empty line is the value (wmic's "CommandLine" header is gone).
    monkeypatch.setattr(instance.sys, "platform", "win32")
    monkeypatch.setattr(
        instance,
        "_command_stdout",
        lambda _command: "pythonw -m asgs.visualization.ui_server --port 8125\n",
    )

    assert instance._process_command_line(651) == (  # noqa: SLF001
        "pythonw -m asgs.visualization.ui_server --port 8125"
    )


def test_process_command_line_windows_falls_back_to_wmic_when_cim_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outputs = {
        "powershell": "",
        "wmic": "CommandLine\npythonw -m asgs.visualization.server\n",
    }

    def fake_stdout(command: list[str]) -> str:
        return outputs[command[0]]

    monkeypatch.setattr(instance.sys, "platform", "win32")
    monkeypatch.setattr(instance, "_command_stdout", fake_stdout)

    assert instance._process_command_line(652) == (  # noqa: SLF001
        "pythonw -m asgs.visualization.server"
    )


def test_process_command_line_windows_returns_none_when_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(instance.sys, "platform", "win32")
    monkeypatch.setattr(instance, "_command_stdout", lambda _command: "")

    assert instance._process_command_line(653) is None  # noqa: SLF001


def test_process_command_line_posix_reads_via_ps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(instance.sys, "platform", "linux")
    monkeypatch.setattr(
        instance,
        "_command_stdout",
        lambda _command: "python3 -m asgs.visualization.server --port 9125\n",
    )

    assert instance._process_command_line(654) == (  # noqa: SLF001
        "python3 -m asgs.visualization.server --port 9125"
    )


def test_split_local_address_handles_ipv4_bracketed_ipv6_and_bare_ipv6() -> None:
    assert instance._split_local_address("127.0.0.1:9125") == ("127.0.0.1", 9125)  # noqa: SLF001
    assert instance._split_local_address("[::1]:9125") == ("::1", 9125)  # noqa: SLF001
    assert instance._split_local_address("[::]:9125") == ("::", 9125)  # noqa: SLF001
    assert instance._split_local_address("::1:9125") == ("::1", 9125)  # noqa: SLF001
    assert instance._split_local_address("broken") == ("", None)  # noqa: SLF001


def test_owner_covers_host_matches_exact_and_same_family_wildcards() -> None:
    assert instance._owner_covers_host("127.0.0.1", "127.0.0.1") is True  # noqa: SLF001
    assert instance._owner_covers_host("127.0.0.1", "0.0.0.0") is True  # noqa: SLF001
    assert instance._owner_covers_host("::1", "::") is True  # noqa: SLF001
    assert instance._owner_covers_host("::1", "0.0.0.0") is False  # noqa: SLF001
    assert instance._owner_covers_host("127.0.0.1", "::") is False  # noqa: SLF001


def test_windows_port_owner_parses_netstat_ano(monkeypatch: pytest.MonkeyPatch) -> None:
    sample = "\n".join(
        [
            "  Proto  Local Address          Foreign Address        State           PID",
            "  TCP    0.0.0.0:9125           0.0.0.0:0              LISTENING       1000",
            "  TCP    127.0.0.1:9125         0.0.0.0:0              LISTENING       1001",
            "  TCP    [::1]:8125             [::]:0                 LISTENING       1002",
            "  TCP    127.0.0.1:9999         0.0.0.0:0              LISTENING       1003",
        ]
    )
    monkeypatch.setattr(instance, "_command_stdout", lambda _command: sample)

    assert instance._windows_port_owner_pid("127.0.0.1", 9125) == 1001  # noqa: SLF001
    assert instance._windows_port_owner_pid("127.0.0.1", 8125) is None  # noqa: SLF001
    assert instance._windows_port_owner_pid("::1", 8125) == 1002  # noqa: SLF001


def test_posix_ss_line_parses_the_listening_pid() -> None:
    line = 'LISTEN 0 511 127.0.0.1:9125 0.0.0.0:* users:(("python",pid=650,fd=8))'
    assert instance._posix_ss_pid(line, 9125, "127.0.0.1") == 650  # noqa: SLF001
    assert instance._posix_ss_pid(line, 8125, "127.0.0.1") is None  # noqa: SLF001
    ipv6_line = 'LISTEN 0 511 [::1]:9125 0.0.0.0:* users:(("python",pid=652,fd=8))'
    assert instance._posix_ss_pid(ipv6_line, 9125, "::1") == 652  # noqa: SLF001
    wildcard_line = 'LISTEN 0 511 0.0.0.0:9125 0.0.0.0:* users:(("python",pid=653,fd=8))'
    assert instance._posix_ss_pid(wildcard_line, 9125, "127.0.0.1") == 653  # noqa: SLF001


def test_posix_netstat_line_parses_the_listening_pid() -> None:
    line = "tcp        0      0 127.0.0.1:9125          0.0.0.0:*               LISTEN      650/python"
    assert instance._posix_netstat_pid(line, 9125, "127.0.0.1") == 650  # noqa: SLF001
    assert instance._posix_netstat_pid(line, 8125, "127.0.0.1") is None  # noqa: SLF001


def test_posix_port_owner_falls_back_from_lsof_to_ss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outputs = {
        "lsof": "",
        "ss": 'LISTEN 0 511 127.0.0.1:9125 0.0.0.0:* users:(("python",pid=650,fd=8))',
        "netstat": "",
    }

    def fake_stdout(command: list[str]) -> str:
        return outputs[command[0]]

    monkeypatch.setattr(instance, "_command_stdout", fake_stdout)

    assert instance._posix_port_owner_pid("127.0.0.1", 9125) == 650  # noqa: SLF001
