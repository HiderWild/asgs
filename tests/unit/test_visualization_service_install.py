"""Tests for the ASGS autostart service registration and supervision core."""

from __future__ import annotations

import json
import locale
import os
from pathlib import Path
import subprocess
from uuid import UUID
import xml.etree.ElementTree as ET

import pytest
from pydantic import ValidationError

import asgs.visualization.instance as instance
import asgs.visualization.service_install as service
from asgs.workspaces import Workspace


_PROJECT_ID = UUID("8ae63f7e-3d0f-4b12-9e7f-4c6cbab077fa")
_WORKSPACE_ID = UUID("2f15e12e-6bf1-41cc-a253-474af4f93e79")

_FORBIDDEN = (
    "--foreground",
    "cmd.exe",
    "cmd /k",
    "-NoExit",
    "start cmd",
    "start powershell",
    "Terminal.app",
    "xterm",
    "gnome-terminal",
    "konsole",
)


def _workspace() -> Workspace:
    return Workspace(
        project_id=_PROJECT_ID,
        workspace_id=_WORKSPACE_ID,
        project_name="fixture",
        branch="main",
        root=Path("D:/repo"),
    )


def _service(
    *, kind: str = "windows-schtasks", name: str = f"ASGS-Visualization-{_PROJECT_ID}"
) -> service.ServiceState:
    return service.ServiceState(
        kind=kind,  # type: ignore[arg-type]
        service_name=name,
        project_root="D:/repo",
        api_host="127.0.0.1",
        ui_host="127.0.0.1",
        api_port=8765,
        ui_port=4173,
        interpreter="D:/venv/Scripts/pythonw.exe",
    )


def _instance_state() -> instance.InstanceState:
    return instance.InstanceState(
        phase="ready",
        api_pid=101,
        ui_pid=202,
        project_root="D:/repo",
        catalog_path="D:/state/workspaces.yaml",
        api_host="127.0.0.1",
        api_port=8765,
        ui_host="127.0.0.1",
        ui_port=4173,
        api_url="http://127.0.0.1:8765",
        ui_url="http://127.0.0.1:4173/?api=http%3A%2F%2F127.0.0.1%3A8765",
        api_log="D:/state/logs/api.log",
        ui_log="D:/state/logs/ui.log",
        project_id=_PROJECT_ID,
        workspace_id=_WORKSPACE_ID,
    )


def _ok() -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")


class _Catalog:
    def __init__(self, workspace: Workspace) -> None:
        self._workspace = workspace

    def attach(self, _root: Path) -> Workspace:
        return self._workspace


def _windows_task_xml() -> str:
    return service.windows_task_xml(
        task_name=f"ASGS-Visualization-{_PROJECT_ID}",
        interpreter="D:/base/pythonw.exe",
        project_root=Path("D:/repo"),
        api_port=8765,
        ui_port=4173,
        bootstrap_path="D:/state/service_bootstrap.py",
    )


def _systemd_unit() -> str:
    return service.systemd_unit_text(
        unit_name=f"asgs-visualization-{_PROJECT_ID}",
        interpreter="/usr/bin/python3",
        project_root=Path("/home/user/repo"),
        project_name="fixture",
        api_port=8765,
        ui_port=4173,
    )


def _launch_agent() -> str:
    return service.launch_agent_plist(
        label=f"com.asgs.visualization.{_PROJECT_ID}",
        interpreter="/usr/local/bin/python3",
        project_root=Path("/Users/user/repo"),
        api_port=8765,
        ui_port=4173,
        log_path=Path(
            "/Users/user/Library/Application Support/ASGS/visualization/logs/service-run.log"
        ),
    )


def test_service_state_round_trips_strict_json() -> None:
    state = _service()

    assert service.ServiceState.model_validate_json(state.model_dump_json(by_alias=True)) == state

    payload = state.model_dump(mode="json")
    payload["unexpected"] = True
    with pytest.raises(ValidationError):
        service.ServiceState.model_validate(payload)


def test_service_state_file_is_atomically_round_tripped(tmp_path: Path) -> None:
    state_path = tmp_path / "service.json"
    state = _service()

    service._write_service_state(state_path, state)  # noqa: SLF001

    assert service._read_service_state(state_path) == state  # noqa: SLF001
    document = json.loads(state_path.read_text(encoding="utf-8"))
    assert document["schema"] == "asgs-service/v1"
    assert "state_schema" not in document
    assert not tuple(tmp_path.glob(".service.json.*"))


def test_service_state_invalid_file_has_a_stable_error(tmp_path: Path) -> None:
    state_path = tmp_path / "service.json"
    state_path.write_text('{"kind":"unknown"}', encoding="utf-8")

    with pytest.raises(instance.InstanceRuntimeError) as raised:
        service._read_service_state(state_path)  # noqa: SLF001

    assert raised.value.code == "SERVICE_STATE_INVALID"
    assert raised.value.details == {"path": str(state_path)}


def test_service_state_write_failure_cleans_the_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "service.json"

    def fail_replace(_source: object, _target: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(service.os, "replace", fail_replace)

    with pytest.raises(instance.InstanceRuntimeError) as raised:
        service._write_service_state(state_path, _service())  # noqa: SLF001

    assert raised.value.code == "SERVICE_STATE_WRITE_FAILED"
    assert not state_path.exists()
    assert not tuple(tmp_path.glob(".service.json.*"))


def test_resolve_service_interpreter_prefers_the_real_base_pythonw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service.sys, "platform", "win32")
    monkeypatch.setattr(service.sys, "base_prefix", str(Path("D:/base")))
    monkeypatch.setattr(service.sys, "executable", str(Path("D:/venv/Scripts/python.exe")))
    monkeypatch.setattr(service.Path, "is_file", lambda self: self.name == "pythonw.exe")

    assert service.resolve_service_interpreter() == str(Path("D:/base/pythonw.exe"))


def test_resolve_service_interpreter_falls_back_without_base_pythonw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service.sys, "platform", "win32")
    monkeypatch.setattr(service.sys, "base_prefix", str(Path("D:/base")))
    monkeypatch.setattr(service.sys, "executable", str(Path("D:/venv/Scripts/python.exe")))
    monkeypatch.setattr(service.Path, "is_file", lambda _self: False)

    assert service.resolve_service_interpreter() == str(Path("D:/venv/Scripts/python.exe"))


def test_resolve_service_interpreter_uses_executable_on_posix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(service.sys, "executable", "/usr/bin/python3")

    assert service.resolve_service_interpreter() == str(Path("/usr/bin/python3"))


def test_venv_site_packages_finds_the_windows_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "Lib" / "site-packages"
    site.mkdir(parents=True)
    monkeypatch.setattr(service.sys, "prefix", str(tmp_path))

    assert service.venv_site_packages() == str(site)


def test_venv_site_packages_returns_empty_when_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service.sys, "prefix", str(tmp_path))

    assert service.venv_site_packages() == ""


def test_venv_python_path_includes_site_packages_and_pth_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "Lib" / "site-packages"
    (site / "win32").mkdir(parents=True)
    (site / "win32" / "lib").mkdir(parents=True)
    src = tmp_path / "src"
    src.mkdir()
    (site / "pywin32.pth").write_text("win32\nwin32\\lib\n", encoding="utf-8")
    (site / "_editable_impl_asgs.pth").write_text(f"{src.as_posix()}\n", encoding="utf-8")
    monkeypatch.setattr(service.sys, "prefix", str(tmp_path))

    value = service.venv_python_path()

    parts = value.split(os.pathsep)
    assert str(site) in parts
    assert str(site / "win32") in parts
    assert str(site / "win32" / "lib") in parts
    assert str(src) in parts


def test_venv_python_path_is_empty_without_site_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service.sys, "prefix", str(tmp_path))

    assert service.venv_python_path() == ""


def test_venv_editable_roots_reads_hatchling_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "Lib" / "site-packages"
    site.mkdir(parents=True)
    (site / "_editable_impl_asgs.pth").write_text(
        f"{tmp_path.as_posix()}/src\n# comment\n", encoding="utf-8"
    )
    monkeypatch.setattr(service.sys, "prefix", str(tmp_path))

    roots = service.venv_editable_roots()

    assert roots == f"{tmp_path.as_posix()}/src"


def test_bootstrap_script_embeds_the_site_packages_path() -> None:
    code = service._bootstrap_script("D:/venv/Lib/site-packages")  # noqa: SLF001

    assert "site_packages = 'D:/venv/Lib/site-packages'" in code
    assert "site.addsitedir(site_packages)" in code
    assert "from asgs.visualization.instance import main" in code
    assert "os.environ['PYTHONPATH']" in code


def test_write_service_bootstrap_writes_and_returns_the_path(
    tmp_path: Path,
) -> None:
    paths = instance.InstancePaths.under(tmp_path / "runtime")

    path = service._write_service_bootstrap(  # noqa: SLF001
        paths, "D:/venv/Lib/site-packages"
    )

    assert path == str(paths.root / "service_bootstrap.py")
    content = (paths.root / "service_bootstrap.py").read_text(encoding="utf-8")
    assert "from asgs.visualization.instance import main" in content


@pytest.mark.parametrize(
    ("platform_name", "expected"),
    [
        ("win32", "windows-schtasks"),
        ("darwin", "launchagent"),
        ("linux", "systemd-user"),
        ("freebsd", "systemd-user"),
    ],
)
def test_platform_service_kind_maps_platform_families(platform_name: str, expected: str) -> None:
    assert service.platform_service_kind(platform_name=platform_name) == expected


def test_service_name_is_stable_and_repository_associated() -> None:
    workspace = _workspace()

    assert (
        service.service_name("windows-schtasks", workspace) == f"ASGS-Visualization-{_PROJECT_ID}"
    )
    assert service.service_name("launchagent", workspace) == f"com.asgs.visualization.{_PROJECT_ID}"
    assert service.service_name("systemd-user", workspace) == f"asgs-visualization-{_PROJECT_ID}"


def test_windows_task_xml_is_hidden_windowless_and_absolute() -> None:
    xml = _windows_task_xml()
    root = ET.fromstring(xml)
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

    assert root.find("t:Triggers/t:LogonTrigger", ns) is not None
    principal = root.find("t:Principals/t:Principal", ns)
    assert principal is not None
    assert principal.findtext("t:LogonType", namespaces=ns) == "InteractiveToken"
    assert principal.findtext("t:RunLevel", namespaces=ns) == "LeastPrivilege"
    settings = root.find("t:Settings", ns)
    assert settings is not None
    assert settings.findtext("t:Hidden", namespaces=ns) == "true"
    exec_node = root.find("t:Actions/t:Exec", ns)
    assert exec_node is not None
    assert exec_node.findtext("t:Command", namespaces=ns) == "D:/base/pythonw.exe"
    arguments = exec_node.findtext("t:Arguments", namespaces=ns)
    assert "D:/state/service_bootstrap.py" in arguments
    assert "service-run" in arguments
    assert "--project-root" in arguments and str(Path("D:/repo")) in arguments
    assert "--api-port 8765" in arguments and "--ui-port 4173" in arguments
    assert exec_node.findtext("t:WorkingDirectory", namespaces=ns) == str(Path("D:/repo"))
    for forbidden in _FORBIDDEN:
        assert forbidden not in xml


def test_windows_management_commands_have_a_stable_shape() -> None:
    assert service.build_windows_task_create_command("task", "D:/state/service_task.xml") == [
        "schtasks",
        "/Create",
        "/F",
        "/XML",
        "D:/state/service_task.xml",
        "/TN",
        "task",
    ]
    assert service.build_windows_run_task_args("task") == ["schtasks", "/Run", "/TN", "task"]
    assert service.build_windows_stop_task_args("task") == ["schtasks", "/End", "/TN", "task"]
    assert service.build_windows_delete_task_args("task") == [
        "schtasks",
        "/Delete",
        "/F",
        "/TN",
        "task",
    ]


def test_systemd_unit_directly_supervises_the_service_run_entry() -> None:
    unit = _systemd_unit()
    repo = str(Path("/home/user/repo"))

    assert "Type=simple" in unit
    assert f"WorkingDirectory={repo}" in unit
    assert (
        "ExecStart=/usr/bin/python3 -m asgs.visualization.instance service-run "
        f"--project-root {repo} --api-port 8765 --ui-port 4173" in unit
    )
    assert "Restart=on-failure" in unit
    assert "StandardOutput=journal" in unit and "StandardError=journal" in unit
    assert "WantedBy=default.target" in unit
    for forbidden in _FORBIDDEN:
        assert forbidden not in unit


def test_launch_agent_plist_is_well_formed_and_windowless() -> None:
    plist = _launch_agent()
    root = ET.fromstring(plist)
    plist_dict = root.find("dict")
    assert plist_dict is not None
    keys = [key.text for key in plist_dict.findall("key")]

    assert "Label" in keys
    assert "ProgramArguments" in keys
    assert "WorkingDirectory" in keys
    assert "RunAtLoad" in keys
    assert "StandardOutPath" in keys and "StandardErrorPath" in keys
    assert "service-run" in plist
    assert str(Path("/Users/user/repo")) in plist
    assert (
        str(Path("/Users/user/Library/Application Support/ASGS/visualization/logs/service-run.log"))
        in plist
    )
    for forbidden in _FORBIDDEN:
        assert forbidden not in plist


def test_service_definitions_never_open_a_terminal_or_call_foreground() -> None:
    definitions = (_windows_task_xml(), _systemd_unit(), _launch_agent())

    for definition in definitions:
        assert "--foreground" not in definition
        assert "cmd.exe" not in definition
        assert "NoExit" not in definition
        assert "Terminal.app" not in definition
        assert "xterm" not in definition
        assert "gnome-terminal" not in definition and "konsole" not in definition
        assert "service-run" in definition


def test_write_service_task_xml_writes_and_returns_the_path(
    tmp_path: Path,
) -> None:
    paths = instance.InstancePaths.under(tmp_path / "runtime")
    xml = _windows_task_xml()

    path = service._write_service_task_xml(paths, xml)  # noqa: SLF001

    assert path == str(paths.root / "service_task.xml")
    assert "LogonTrigger" in (paths.root / "service_task.xml").read_text(encoding="utf-16")


def test_ensure_ui_assets_resolves_the_static_ui() -> None:
    service.ensure_ui_assets()  # must not raise on this checkout


def test_ensure_ui_assets_has_a_stable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail() -> Path:
        raise RuntimeError("missing")

    monkeypatch.setattr(service, "_ui_directory", fail)

    with pytest.raises(instance.InstanceRuntimeError) as raised:
        service.ensure_ui_assets()

    assert raised.value.code == "UI_ASSETS_MISSING"


def test_install_service_registers_and_starts_the_windows_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = instance.InstancePaths.under(tmp_path / "runtime")
    commands: list[list[str]] = []

    def fake_run(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        commands.append(list(arguments))
        return _ok()

    monkeypatch.setattr(service, "WorkspaceCatalog", lambda _path: _Catalog(_workspace()))
    monkeypatch.setattr(service, "workspace_catalog_path", lambda: tmp_path / "catalog.yaml")
    monkeypatch.setattr(
        service, "resolve_service_interpreter", lambda: "D:/venv/Scripts/pythonw.exe"
    )
    monkeypatch.setattr(service, "ensure_ui_assets", lambda: None)
    monkeypatch.setattr(service, "_wait_url", lambda _url, _timeout: None)

    result = service.install_service(project_root=tmp_path / "repo", run=fake_run, paths=paths)

    assert result["status"] == "installed"
    assert commands[0][0] == "schtasks" and "/Create" in commands[0]
    assert commands[1][0] == "schtasks" and "/Run" in commands[1]
    document = json.loads((paths.root / "service.json").read_text(encoding="utf-8"))
    assert document["schema"] == "asgs-service/v1"
    assert document["kind"] == "windows-schtasks"
    assert document["interpreter"] == "D:/venv/Scripts/pythonw.exe"


def test_install_service_resolves_relative_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The task registration must embed an absolute project root, never '.'."""
    paths = instance.InstancePaths.under(tmp_path / "runtime")
    commands: list[list[str]] = []

    def fake_run(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        commands.append(list(arguments))
        return _ok()

    monkeypatch.setattr(service, "WorkspaceCatalog", lambda _path: _Catalog(_workspace()))
    monkeypatch.setattr(service, "workspace_catalog_path", lambda: tmp_path / "catalog.yaml")
    monkeypatch.setattr(
        service, "resolve_service_interpreter", lambda: "D:/venv/Scripts/pythonw.exe"
    )
    monkeypatch.setattr(service, "ensure_ui_assets", lambda: None)
    monkeypatch.setattr(service, "_wait_url", lambda _url, _timeout: None)

    service.install_service(project_root=Path("."), run=fake_run, paths=paths)

    resolved = str(Path(".").resolve())
    task_xml = (paths.root / "service_task.xml").read_text(encoding="utf-16")
    assert f'--project-root "{resolved}"' in task_xml
    document = json.loads((paths.root / "service.json").read_text(encoding="utf-8"))
    assert document["project_root"] == resolved


def test_install_service_writes_the_systemd_unit_and_enables_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = instance.InstancePaths.under(tmp_path / "runtime")
    unit_dir = tmp_path / "units"
    commands: list[list[str]] = []

    def fake_run(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        commands.append(list(arguments))
        return _ok()

    monkeypatch.setattr(service, "WorkspaceCatalog", lambda _path: _Catalog(_workspace()))
    monkeypatch.setattr(service, "workspace_catalog_path", lambda: tmp_path / "catalog.yaml")
    monkeypatch.setattr(service, "resolve_service_interpreter", lambda: "/usr/bin/python3")
    monkeypatch.setattr(service, "ensure_ui_assets", lambda: None)
    monkeypatch.setattr(service, "platform_service_kind", lambda **_: "systemd-user")
    monkeypatch.setattr(
        service,
        "_systemd_user_unit_path",
        lambda name: unit_dir / f"{name}.service",
    )
    monkeypatch.setattr(service, "_wait_url", lambda _url, _timeout: None)

    result = service.install_service(
        project_root=Path("/home/user/repo"), run=fake_run, paths=paths
    )

    assert result["status"] == "installed"
    assert commands == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", f"asgs-visualization-{_PROJECT_ID}"],
        ["systemctl", "--user", "start", f"asgs-visualization-{_PROJECT_ID}"],
    ]
    unit = (unit_dir / f"asgs-visualization-{_PROJECT_ID}.service").read_text(encoding="utf-8")
    assert "Type=simple" in unit
    assert f"WorkingDirectory={Path('/home/user/repo').resolve()}" in unit


def test_install_service_writes_the_launch_agent_and_bootstraps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = instance.InstancePaths.under(tmp_path / "runtime")
    plist_dir = tmp_path / "launchagents"
    commands: list[list[str]] = []

    def fake_run(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        commands.append(list(arguments))
        return _ok()

    monkeypatch.setattr(service, "WorkspaceCatalog", lambda _path: _Catalog(_workspace()))
    monkeypatch.setattr(service, "workspace_catalog_path", lambda: tmp_path / "catalog.yaml")
    monkeypatch.setattr(service, "resolve_service_interpreter", lambda: "/usr/local/bin/python3")
    monkeypatch.setattr(service, "ensure_ui_assets", lambda: None)
    monkeypatch.setattr(service, "platform_service_kind", lambda **_: "launchagent")
    monkeypatch.setattr(
        service,
        "_launch_agent_plist_path",
        lambda label: plist_dir / f"{label}.plist",
    )
    monkeypatch.setattr(service, "_current_uid", lambda: 501)
    monkeypatch.setattr(service, "_wait_url", lambda _url, _timeout: None)

    result = service.install_service(
        project_root=Path("/Users/user/repo"), run=fake_run, paths=paths
    )

    assert result["status"] == "installed"
    assert commands[0][0] == "launchctl" and "bootout" in commands[0]
    assert commands[1][0] == "launchctl" and "bootstrap" in commands[1]
    plist = (plist_dir / f"com.asgs.visualization.{_PROJECT_ID}.plist").read_text(encoding="utf-8")
    assert "RunAtLoad" in plist


def test_decode_output_falls_back_to_the_host_locale() -> None:
    raw = bytes([0xB4, 0xFA])  # not valid UTF-8

    decoded = service._decode_output(raw)  # noqa: SLF001

    assert isinstance(decoded, str) and decoded
    assert decoded == raw.decode(locale.getpreferredencoding(False), errors="replace")


def test_decode_output_passes_through_utf8_and_empty() -> None:
    assert service._decode_output(b"ok") == "ok"  # noqa: SLF001
    assert service._decode_output(b"") == ""  # noqa: SLF001


def test_install_service_reports_elevation_when_task_creation_is_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = instance.InstancePaths.under(tmp_path / "runtime")

    def denied_run(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=list(arguments), returncode=1, stdout="", stderr="错误: 拒绝访问。"
        )

    monkeypatch.setattr(service, "WorkspaceCatalog", lambda _path: _Catalog(_workspace()))
    monkeypatch.setattr(service, "workspace_catalog_path", lambda: tmp_path / "catalog.yaml")
    monkeypatch.setattr(
        service, "resolve_service_interpreter", lambda: "D:/venv/Scripts/pythonw.exe"
    )
    monkeypatch.setattr(service, "ensure_ui_assets", lambda: None)

    with pytest.raises(instance.InstanceRuntimeError) as raised:
        service.install_service(project_root=tmp_path / "repo", run=denied_run, paths=paths)

    assert raised.value.code == "SERVICE_ELEVATION_REQUIRED"
    assert "elevation" in str(raised.value)
    assert not (paths.root / "service.json").exists()


def test_install_service_leaves_no_state_when_registration_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = instance.InstancePaths.under(tmp_path / "runtime")

    def fail_run(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=list(arguments), returncode=1, stdout="", stderr="boom"
        )

    monkeypatch.setattr(service, "WorkspaceCatalog", lambda _path: _Catalog(_workspace()))
    monkeypatch.setattr(service, "workspace_catalog_path", lambda: tmp_path / "catalog.yaml")
    monkeypatch.setattr(
        service, "resolve_service_interpreter", lambda: "D:/venv/Scripts/pythonw.exe"
    )
    monkeypatch.setattr(service, "ensure_ui_assets", lambda: None)

    with pytest.raises(instance.InstanceRuntimeError) as raised:
        service.install_service(project_root=tmp_path / "repo", run=fail_run, paths=paths)

    assert raised.value.code == "SERVICE_COMMAND_FAILED"
    assert not (paths.root / "service.json").exists()


def test_uninstall_service_stops_and_deletes_the_windows_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = instance.InstancePaths.under(tmp_path / "runtime")
    service._write_service_state(paths.root / "service.json", _service())  # noqa: SLF001
    commands: list[list[str]] = []

    def fake_run(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        commands.append(list(arguments))
        return _ok()

    result = service.uninstall_service(project_root=Path("D:/repo"), run=fake_run, paths=paths)

    assert result["status"] == "uninstalled"
    assert result["stopped_pids"] == []
    assert commands == [
        ["schtasks", "/End", "/TN", f"ASGS-Visualization-{_PROJECT_ID}"],
        ["schtasks", "/Delete", "/F", "/TN", f"ASGS-Visualization-{_PROJECT_ID}"],
    ]
    assert not (paths.root / "service.json").exists()


def test_uninstall_service_disables_and_removes_the_systemd_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = instance.InstancePaths.under(tmp_path / "runtime")
    name = f"asgs-visualization-{_PROJECT_ID}"
    service._write_service_state(  # noqa: SLF001
        paths.root / "service.json", _service(kind="systemd-user", name=name)
    )
    unit_dir = tmp_path / "units"
    unit_dir.mkdir(parents=True, exist_ok=True)
    (unit_dir / f"{name}.service").write_text("placeholder", encoding="utf-8")
    commands: list[list[str]] = []

    def fake_run(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        commands.append(list(arguments))
        return _ok()

    monkeypatch.setattr(
        service, "_systemd_user_unit_path", lambda unit_name: unit_dir / f"{unit_name}.service"
    )

    result = service.uninstall_service(
        project_root=Path("/home/user/repo"), run=fake_run, paths=paths
    )

    assert result["status"] == "uninstalled"
    assert commands == [
        ["systemctl", "--user", "disable", "--now", name],
        ["systemctl", "--user", "daemon-reload"],
    ]
    assert not (unit_dir / f"{name}.service").exists()
    assert not (paths.root / "service.json").exists()


def test_uninstall_service_reports_when_no_service_is_installed(tmp_path: Path) -> None:
    paths = instance.InstancePaths.under(tmp_path / "runtime")
    commands: list[list[str]] = []

    def fake_run(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        commands.append(list(arguments))
        return _ok()

    result = service.uninstall_service(project_root=Path("D:/repo"), run=fake_run, paths=paths)

    assert result["status"] == "not_installed"
    assert commands == []


def test_supervise_returns_one_when_a_child_dies() -> None:
    code = service.supervise(
        children=(101, 202),
        is_alive=lambda pid: pid != 101,
        stop_requested=lambda: False,
        sleep=lambda _seconds: None,
    )

    assert code == 1


def test_supervise_stops_cleanly_on_a_stop_request() -> None:
    stopped: list[str] = []

    code = service.supervise(
        children=(101,),
        is_alive=lambda _pid: True,
        stop_requested=lambda: True,
        sleep=lambda _seconds: None,
        stop=lambda: stopped.append("stop"),
    )

    assert code == 0
    assert stopped == ["stop"]


def test_supervise_requires_at_least_one_live_child() -> None:
    with pytest.raises(ValueError):
        service.supervise(
            children=(0,),
            is_alive=lambda _pid: True,
            stop_requested=lambda: False,
            sleep=lambda _seconds: None,
        )


def test_status_includes_the_installed_service_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = instance.InstancePaths.under(tmp_path)
    service._write_service_state(paths.root / "service.json", _service())  # noqa: SLF001
    instance._write_state(paths.state, _instance_state())  # noqa: SLF001
    monkeypatch.setattr(instance, "runtime_paths", lambda: paths)
    monkeypatch.setattr(instance, "_pid_is_alive", lambda _pid: True)

    result = instance.status_instance()

    assert result["status"] == "ready"
    assert result["service"] == {
        "installed": True,
        "schema": "asgs-service/v1",
        "kind": "windows-schtasks",
        "service_name": f"ASGS-Visualization-{_PROJECT_ID}",
        "project_root": "D:/repo",
        "api_host": "127.0.0.1",
        "ui_host": "127.0.0.1",
        "api_port": 8765,
        "ui_port": 4173,
        "interpreter": "D:/venv/Scripts/pythonw.exe",
    }


def test_status_reports_no_installed_service_when_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = instance.InstancePaths.under(tmp_path)
    monkeypatch.setattr(instance, "runtime_paths", lambda: paths)

    result = instance.status_instance()

    assert result["status"] == "stopped"
    assert result["service"] == {"installed": False}


def test_status_service_block_uses_the_same_runtime_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The service block and instance state must agree on one state directory."""
    paths = instance.InstancePaths.under(tmp_path / "runtime")
    service._write_service_state(paths.root / "service.json", _service())  # noqa: SLF001
    monkeypatch.setattr(instance, "runtime_paths", lambda: paths)

    result = instance.status_instance()

    assert result["service"]["installed"] is True
    assert os.path.dirname(str(instance.runtime_paths().state)) == str(paths.root)
