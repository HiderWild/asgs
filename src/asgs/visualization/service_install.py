"""Autostart service registration for the ASGS product workspace.

This module adds an internal ``service-run`` entry point for the operating
system service manager, plus ``install-service`` / ``uninstall-service``
registration. The supervised ``service-run`` process is the real process the
service manager tracks: it starts the API/UI children, then stays alive so
Task Scheduler, systemd, or launchd can query, stop, and restart it. It never
detaches behind the service manager's back and never opens a terminal.

Windows prefers ``pythonw.exe`` for the supervisor so that no console host is
ever created; the API/UI children already spawn with ``CREATE_NO_WINDOW``.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import locale
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Literal
import urllib.error
import urllib.request
import xml.sax.saxutils

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    ValidationError,
)

from asgs.application import workspace_catalog_path
from asgs.visualization.instance import (
    InstancePaths,
    InstanceRuntimeError,
    _lifecycle_lock,
    _stop_instance_locked,
    _url_host,
    runtime_paths,
)
from asgs.visualization.ui_server import _ui_directory
from asgs.workspaces import Workspace, WorkspaceCatalog


_SERVICE_KINDS = ("windows-schtasks", "systemd-user", "launchagent")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
_SERVICE_READINESS_TIMEOUT = 20.0
_SERVICE_WAIT_DELAY = 0.25
_COMMAND_TIMEOUT = 30.0


class ServiceState(BaseModel):
    """Strict machine-local identity of one installed autostart service."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, populate_by_name=True)

    state_schema: Literal["asgs-service/v1"] = Field(default="asgs-service/v1", alias="schema")
    kind: Literal["windows-schtasks", "systemd-user", "launchagent"]
    service_name: StrictStr = Field(min_length=1)
    project_root: StrictStr = Field(min_length=1)
    api_host: Literal["127.0.0.1", "::1"]
    ui_host: Literal["127.0.0.1", "::1"]
    api_port: StrictInt = Field(ge=1, le=65535)
    ui_port: StrictInt = Field(ge=1, le=65535)
    interpreter: StrictStr = Field(min_length=1)


def service_state_path(paths: InstancePaths | None = None) -> Path:
    """Return the machine-local service registration document path."""
    return (paths if paths is not None else runtime_paths()).root / "service.json"


def _service_state_error(code: str, message: str, path: Path) -> InstanceRuntimeError:
    return InstanceRuntimeError(code, message, details={"path": str(path)})


def _read_service_state(path: Path) -> ServiceState | None:
    """Read one strict service document without changing service state."""
    state_path = Path(path)
    try:
        payload = state_path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        raise _service_state_error(
            "SERVICE_STATE_READ_FAILED", "Unable to read ASGS service state.", state_path
        ) from None
    try:
        return ServiceState.model_validate_json(payload)
    except (ValidationError, ValueError):
        raise _service_state_error(
            "SERVICE_STATE_INVALID", "Invalid ASGS service state.", state_path
        ) from None


def read_service_state(paths: InstancePaths | None = None) -> ServiceState | None:
    """Return the installed service document for the current machine state."""
    return _read_service_state(service_state_path(paths))


def _write_service_state(path: Path, state: ServiceState) -> None:
    """Atomically persist one service registration document."""
    state_path = Path(path)
    temporary_path: Path | None = None
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = (state.model_dump_json(by_alias=True) + "\n").encode("utf-8")
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=state_path.parent,
            delete=False,
            prefix=f".{state_path.name}.",
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(payload)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, state_path)
    except (OSError, TypeError, ValueError):
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise _service_state_error(
            "SERVICE_STATE_WRITE_FAILED", "Unable to write ASGS service state.", state_path
        ) from None


def _remove_service_state(path: Path) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        raise _service_state_error(
            "SERVICE_STATE_WRITE_FAILED", "Unable to remove ASGS service state.", Path(path)
        ) from None


def resolve_service_interpreter(*, platform_name: str | None = None) -> str:
    """Return the absolute real interpreter the service manager should execute.

    The venv ``pythonw.exe`` on Windows is an ``uv`` launcher stub that re-spawns
    a console ``python.exe`` and would open a visible window, so the real GUI
    ``pythonw.exe`` from ``sys.base_prefix`` is used instead. POSIX venv
    interpreters are already real binaries.
    """
    detected = sys.platform if platform_name is None else platform_name
    if detected == "win32":
        candidate = Path(sys.base_prefix) / "pythonw.exe"
        if candidate.is_file():
            return str(candidate)
    return str(Path(sys.executable))


def venv_site_packages() -> str:
    """Return the active virtual environment's site-packages directory."""
    prefix = Path(sys.prefix)
    for candidate in (prefix / "Lib" / "site-packages", prefix / "lib" / "site-packages"):
        if candidate.is_dir():
            return str(candidate)
    return ""


def venv_editable_roots() -> str:
    """Return editable source roots declared by the venv's hatchling markers.

    The base interpreter does not process the venv ``.pth`` files when launched
    directly, so the editable project root must be passed through the bootstrap.
    """
    site_packages = Path(sys.prefix) / "Lib" / "site-packages"
    roots: list[str] = []
    if site_packages.is_dir():
        for pth in sorted(site_packages.glob("_editable_impl_*.pth")):
            try:
                for line in pth.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        roots.append(line)
            except OSError:
                continue
    return os.pathsep.join(roots)


def venv_python_path() -> str:
    """Return the PYTHONPATH value that reproduces the active venv for a bare interpreter.

    Includes the venv site-packages and every directory its ``.pth`` files point
    to (pywin32, the editable project root), so a bare ``pythonw.exe`` child
    resolves the same packages as the venv itself without opening a console.
    """
    site_packages = venv_site_packages()
    if not site_packages:
        return ""
    paths = [site_packages]
    site_dir = Path(site_packages)
    if site_dir.is_dir():
        for pth in sorted(site_dir.glob("*.pth")):
            try:
                for line in pth.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#") and not line.startswith("import"):
                        candidate = Path(line)
                        if not candidate.is_absolute():
                            candidate = site_dir / candidate
                        if candidate.is_dir():
                            paths.append(str(candidate))
            except OSError:
                continue
    return os.pathsep.join(paths)


def _bootstrap_script(site_packages: str) -> str:
    """Return a generated windowless bootstrap the scheduled task executes.

    The real ``pythonw.exe`` interpreter cannot locate the virtual environment by
    itself, so the bootstrap processes the venv site-packages with
    ``site.addsitedir`` (which applies its ``.pth`` files, exposing pywin32 and
    the editable project root) before invoking ``asgs-workspace``. The scheduled
    task's ``/TR`` value is length-limited, so the script is generated at install
    time rather than embedded on the command line.
    """
    return (
        '"""Windowless ASGS service bootstrap generated by install-service."""\n'
        "import os\n"
        "import site\n"
        "import sys\n"
        f"site_packages = {site_packages!r}\n"
        "_before = list(sys.path)\n"
        "site.addsitedir(site_packages)\n"
        "_extra = [path for path in sys.path if path not in _before]\n"
        "os.environ['PYTHONPATH'] = os.pathsep.join(_extra)\n"
        "from asgs.visualization.instance import main\n"
        "sys.exit(main())\n"
    )


def _write_service_bootstrap(paths: InstancePaths, site_packages: str) -> str:
    """Write the generated bootstrap next to the service state and return its path."""
    bootstrap_path = paths.root / "service_bootstrap.py"
    bootstrap_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        payload = _bootstrap_script(site_packages).encode("utf-8")
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=bootstrap_path.parent,
            delete=False,
            prefix=f".{bootstrap_path.name}.",
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(payload)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, bootstrap_path)
    except (OSError, TypeError, ValueError):
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise InstanceRuntimeError(
            "SERVICE_BOOTSTRAP_WRITE_FAILED",
            "Unable to write the ASGS service bootstrap.",
            details={"path": str(bootstrap_path)},
        ) from None
    return str(bootstrap_path)


def platform_service_kind(
    *, platform_name: str | None = None
) -> Literal["windows-schtasks", "systemd-user", "launchagent"]:
    """Return the service mechanism for the current platform family."""
    detected = sys.platform if platform_name is None else platform_name
    if detected == "win32":
        return "windows-schtasks"
    if detected == "darwin":
        return "launchagent"
    return "systemd-user"


def service_name(kind: str, workspace: Workspace) -> str:
    """Return a stable, repository-associated service name for one kind."""
    project_id = str(workspace.project_id)
    if kind == "windows-schtasks":
        return f"ASGS-Visualization-{project_id}"
    if kind == "launchagent":
        return f"com.asgs.visualization.{project_id}"
    return f"asgs-visualization-{project_id}"


def ensure_ui_assets() -> None:
    """Fail installation when the packaged or source UI assets do not resolve.

    The UI is a static SPA served in production mode; there is no Vite HMR or
    separate build step, so the availability check is the 13.7 build gate.
    """
    try:
        _ui_directory()
    except RuntimeError as error:
        raise InstanceRuntimeError(
            "UI_ASSETS_MISSING", "ASGS visualization UI assets are not available."
        ) from error


def windows_task_xml(
    *,
    task_name: str,
    interpreter: str,
    project_root: Path,
    api_port: int,
    ui_port: int,
    bootstrap_path: str = "",
) -> str:
    """Return the Task Scheduler XML for a hidden, windowless ONLOGON task.

    The command line is too long for schtasks ``/TR``, so the task is registered
    from XML, which also declares the working directory explicitly. The real GUI
    ``pythonw.exe`` runs a generated bootstrap so the venv packages resolve;
    every process stays on the GUI subsystem interpreter with no console host.
    """
    if bootstrap_path:
        entry = f'"{bootstrap_path}" service-run'
    else:
        entry = "-m asgs.visualization.instance service-run"
    command_text = _xml_text(interpreter)
    arguments_text = _xml_text(
        f'{entry} --project-root "{project_root}" --api-port {api_port} --ui-port {ui_port}'
    )
    working_text = _xml_text(str(project_root))
    description_text = _xml_text(f"ASGS visualization service for {task_name}")
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        f"    <Description>{description_text}</Description>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        "    <LogonTrigger>\n"
        "      <Enabled>true</Enabled>\n"
        "    </LogonTrigger>\n"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <IdleSettings>\n"
        "      <StopOnIdleEnd>false</StopOnIdleEnd>\n"
        "      <RestartOnIdle>false</RestartOnIdle>\n"
        "    </IdleSettings>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>true</Hidden>\n"
        "    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n"
        "    <WakeToRun>false</WakeToRun>\n"
        "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
        "    <Priority>7</Priority>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{command_text}</Command>\n"
        f"      <Arguments>{arguments_text}</Arguments>\n"
        f"      <WorkingDirectory>{working_text}</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def _write_service_task_xml(paths: InstancePaths, xml: str) -> str:
    """Write the generated task XML next to the service state and return its path."""
    xml_path = paths.root / "service_task.xml"
    xml_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        payload = xml.encode("utf-16")
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=xml_path.parent,
            delete=False,
            prefix=f".{xml_path.name}.",
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(payload)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, xml_path)
    except (OSError, TypeError, ValueError):
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise InstanceRuntimeError(
            "SERVICE_TASK_XML_WRITE_FAILED",
            "Unable to write the ASGS service task definition.",
            details={"path": str(xml_path)},
        ) from None
    return str(xml_path)


def build_windows_task_create_command(task_name: str, xml_path: str) -> list[str]:
    """Return the schtasks command that registers the task from its XML file."""
    return ["schtasks", "/Create", "/F", "/XML", str(xml_path), "/TN", task_name]


def build_windows_run_task_args(task_name: str) -> list[str]:
    """Return the schtasks command that starts the installed task immediately."""
    return ["schtasks", "/Run", "/TN", task_name]


def build_windows_stop_task_args(task_name: str) -> list[str]:
    """Return the schtasks command that ends the running task's process tree."""
    return ["schtasks", "/End", "/TN", task_name]


def build_windows_delete_task_args(task_name: str) -> list[str]:
    """Return the schtasks command that removes the installed task."""
    return ["schtasks", "/Delete", "/F", "/TN", task_name]


def systemd_unit_text(
    *,
    unit_name: str,
    interpreter: str,
    project_root: Path,
    project_name: str,
    api_port: int,
    ui_port: int,
) -> str:
    """Return the systemd user unit that directly supervises ``service-run``."""
    return (
        "[Unit]\n"
        f"Description=ASGS visualization service for {project_name}\n"
        "After=network.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={interpreter} -m asgs.visualization.instance service-run "
        f"--project-root {project_root} --api-port {api_port} --ui-port {ui_port}\n"
        f"WorkingDirectory={project_root}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n"
        "StandardOutput=journal\n"
        "StandardError=journal\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _xml_text(value: str) -> str:
    return xml.sax.saxutils.escape(value, {"'": "&apos;"})


def launch_agent_plist(
    *,
    label: str,
    interpreter: str,
    project_root: Path,
    api_port: int,
    ui_port: int,
    log_path: Path,
) -> str:
    """Return the LaunchAgent plist that directly supervises ``service-run``."""
    interpreter_text = _xml_text(interpreter)
    root_text = _xml_text(str(project_root))
    log_text = _xml_text(str(log_path))
    label_text = _xml_text(label)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        "<dict>\n"
        "    <key>Label</key>\n"
        f"    <string>{label_text}</string>\n"
        "    <key>ProgramArguments</key>\n"
        "    <array>\n"
        f"        <string>{interpreter_text}</string>\n"
        "        <string>-m</string>\n"
        "        <string>asgs.visualization.instance</string>\n"
        "        <string>service-run</string>\n"
        "        <string>--project-root</string>\n"
        f"        <string>{root_text}</string>\n"
        "        <string>--api-port</string>\n"
        f"        <string>{api_port}</string>\n"
        "        <string>--ui-port</string>\n"
        f"        <string>{ui_port}</string>\n"
        "    </array>\n"
        "    <key>WorkingDirectory</key>\n"
        f"    <string>{root_text}</string>\n"
        "    <key>RunAtLoad</key>\n"
        "    <true/>\n"
        "    <key>KeepAlive</key>\n"
        "    <false/>\n"
        "    <key>ProcessType</key>\n"
        "    <string>Background</string>\n"
        "    <key>StandardOutPath</key>\n"
        f"    <string>{log_text}</string>\n"
        "    <key>StandardErrorPath</key>\n"
        f"    <string>{log_text}</string>\n"
        "</dict>\n"
        "</plist>\n"
    )


def _current_uid() -> int:
    return int(getattr(os, "getuid")())


def _systemd_user_unit_path(name: str) -> Path:
    return Path.home() / ".config" / "systemd" / "user" / f"{name}.service"


def _launch_agent_plist_path(label: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"


def _decode_output(data: bytes) -> str:
    """Decode one command output without crashing on the host's locale encoding."""
    if not data:
        return ""
    for encoding in ("utf-8", locale.getpreferredencoding(False)):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _default_run(arguments: Sequence[str]) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        list(arguments),
        capture_output=True,
        timeout=_COMMAND_TIMEOUT,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return subprocess.CompletedProcess(
        args=list(arguments),
        returncode=completed.returncode,
        stdout=_decode_output(completed.stdout),
        stderr=_decode_output(completed.stderr),
    )


def _checked_run(
    execute: Callable[[Sequence[str]], subprocess.CompletedProcess[str]],
    arguments: Sequence[str],
    *,
    operation: str,
) -> subprocess.CompletedProcess[str]:
    completed = execute(arguments)
    if completed.returncode != 0:
        raise InstanceRuntimeError(
            "SERVICE_COMMAND_FAILED",
            "ASGS service command failed.",
            details={
                "operation": operation,
                "command": arguments[0],
                "returncode": completed.returncode,
                "stderr": (completed.stderr or "")[-2000:],
            },
        )
    return completed


def _best_effort_run(
    execute: Callable[[Sequence[str]], subprocess.CompletedProcess[str]],
    arguments: Sequence[str],
) -> None:
    try:
        execute(arguments)
    except (OSError, subprocess.SubprocessError, InstanceRuntimeError):
        return None


def _is_access_denied(details: dict[str, object] | None) -> bool:
    """Recognize the localized Task Scheduler access-denied failure."""
    if not details:
        return False
    stderr = str(details.get("stderr", "")).casefold()
    return ("access" in stderr and "denied" in stderr) or "拒绝访问" in stderr


def _wait_url(url: str, timeout: float) -> None:
    """Poll one loopback health URL without requiring a process ID."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=0.5) as response:  # noqa: S310
                if response.status == 200:
                    return
        except (OSError, TimeoutError, urllib.error.URLError):
            time.sleep(_SERVICE_WAIT_DELAY)
    raise InstanceRuntimeError(
        "SERVICE_READINESS_TIMEOUT",
        "ASGS autostart service did not become ready in time.",
        details={"url": url, "timeout": timeout},
    )


def _service_document(
    *,
    kind: Literal["windows-schtasks", "systemd-user", "launchagent"],
    service_name: str,
    project_root: Path,
    api_host: Literal["127.0.0.1", "::1"],
    api_port: int,
    ui_host: Literal["127.0.0.1", "::1"],
    ui_port: int,
    interpreter: str,
) -> ServiceState:
    return ServiceState(
        kind=kind,
        service_name=service_name,
        project_root=str(project_root),
        api_host=api_host,
        ui_host=ui_host,
        api_port=api_port,
        ui_port=ui_port,
        interpreter=interpreter,
    )


def install_service(
    *,
    project_root: Path,
    api_host: Literal["127.0.0.1", "::1"] = "127.0.0.1",
    api_port: int = 9125,
    ui_host: Literal["127.0.0.1", "::1"] = "127.0.0.1",
    ui_port: int = 8125,
    run: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
    paths: InstancePaths | None = None,
) -> dict[str, object]:
    """Register and start the autostart service, then wait until it is ready."""
    execute = run if run is not None else _default_run
    paths = paths if paths is not None else runtime_paths()
    project_root = Path(project_root).resolve()
    with _lifecycle_lock(paths.lock):
        workspace = WorkspaceCatalog(workspace_catalog_path()).attach(project_root)
        interpreter = resolve_service_interpreter()
        ensure_ui_assets()
        kind = platform_service_kind()
        name = service_name(kind, workspace)
        service = _service_document(
            kind=kind,
            service_name=name,
            project_root=project_root,
            api_host=api_host,
            api_port=api_port,
            ui_host=ui_host,
            ui_port=ui_port,
            interpreter=interpreter,
        )
        if kind == "windows-schtasks":
            site_packages = venv_site_packages()
            bootstrap_path = _write_service_bootstrap(paths, site_packages) if site_packages else ""
            task_xml = windows_task_xml(
                task_name=name,
                interpreter=interpreter,
                project_root=project_root,
                api_port=api_port,
                ui_port=ui_port,
                bootstrap_path=bootstrap_path,
            )
            xml_path = _write_service_task_xml(paths, task_xml)
            try:
                _checked_run(
                    execute,
                    build_windows_task_create_command(name, xml_path),
                    operation="create_scheduled_task",
                )
            except InstanceRuntimeError as error:
                # Do not leak generated task artifacts when registration failed.
                Path(bootstrap_path).unlink(missing_ok=True) if bootstrap_path else None
                Path(xml_path).unlink(missing_ok=True)
                if error.code == "SERVICE_COMMAND_FAILED" and _is_access_denied(error.details):
                    raise InstanceRuntimeError(
                        "SERVICE_ELEVATION_REQUIRED",
                        "ASGS logon-task registration requires elevation for an administrator account.",
                        details={
                            "hint": (
                                "Run install-service from an elevated (Administrator) "
                                "PowerShell or CMD, or run as a standard user."
                            )
                        },
                    ) from error
                raise
        elif kind == "systemd-user":
            unit_path = _systemd_user_unit_path(name)
            unit_path.parent.mkdir(parents=True, exist_ok=True)
            unit_path.write_text(
                systemd_unit_text(
                    unit_name=name,
                    interpreter=interpreter,
                    project_root=project_root,
                    project_name=workspace.project_name,
                    api_port=api_port,
                    ui_port=ui_port,
                ),
                encoding="utf-8",
            )
            _checked_run(
                execute, ["systemctl", "--user", "daemon-reload"], operation="daemon_reload"
            )
            _checked_run(
                execute,
                ["systemctl", "--user", "enable", name],
                operation="enable_systemd_unit",
            )
        else:
            plist_path = _launch_agent_plist_path(name)
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            plist_path.write_text(
                launch_agent_plist(
                    label=name,
                    interpreter=interpreter,
                    project_root=project_root,
                    api_port=api_port,
                    ui_port=ui_port,
                    log_path=paths.logs / "service-run.log",
                ),
                encoding="utf-8",
            )
            _best_effort_run(execute, ["launchctl", "bootout", f"gui/{_current_uid()}/{name}"])
        _write_service_state(service_state_path(paths), service)

    # Start the registered service after releasing the lifecycle lock so the
    # supervised instance can acquire it and run start_instance cleanly.
    if kind == "windows-schtasks":
        _checked_run(execute, build_windows_run_task_args(name), operation="run_scheduled_task")
    elif kind == "systemd-user":
        _checked_run(
            execute, ["systemctl", "--user", "start", name], operation="start_systemd_unit"
        )
    else:
        _checked_run(
            execute,
            ["launchctl", "bootstrap", f"gui/{_current_uid()}", str(plist_path)],
            operation="bootstrap_launch_agent",
        )

    api_url = f"http://{_url_host(api_host)}:{api_port}"
    ui_url = f"http://{_url_host(ui_host)}:{ui_port}"
    _wait_url(f"{api_url}/api/v1/health", _SERVICE_READINESS_TIMEOUT)
    _wait_url(f"{ui_url}/healthz", _SERVICE_READINESS_TIMEOUT)
    return {"status": "installed", "service": service.model_dump(mode="json", by_alias=True)}


def uninstall_service(
    *,
    project_root: Path,
    run: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
    paths: InstancePaths | None = None,
) -> dict[str, object]:
    """Stop and remove the autostart service and its machine-local state."""
    del project_root
    execute = run if run is not None else _default_run
    paths = paths if paths is not None else runtime_paths()
    with _lifecycle_lock(paths.lock):
        service = _read_service_state(service_state_path(paths))
        if service is None:
            return {"status": "not_installed", "service_name": None, "stopped_pids": []}
        name = service.service_name
        # Stop the managed service first so the whole supervised tree exits
        # (Task Scheduler /End terminates the task's job, systemd/launchd stop
        # their supervised process trees) before touching recorded child PIDs.
        if service.kind == "windows-schtasks":
            _best_effort_run(execute, build_windows_stop_task_args(name))
        elif service.kind == "systemd-user":
            _best_effort_run(execute, ["systemctl", "--user", "disable", "--now", name])
        else:
            _best_effort_run(execute, ["launchctl", "bootout", f"gui/{_current_uid()}/{name}"])
        stopped = _stop_instance_locked(paths)["stopped_pids"]
        if service.kind == "windows-schtasks":
            _checked_run(
                execute, build_windows_delete_task_args(name), operation="delete_scheduled_task"
            )
        elif service.kind == "systemd-user":
            _systemd_user_unit_path(name).unlink(missing_ok=True)
            _checked_run(
                execute, ["systemctl", "--user", "daemon-reload"], operation="daemon_reload"
            )
        else:
            _launch_agent_plist_path(name).unlink(missing_ok=True)
        Path(paths.root / "service_bootstrap.py").unlink(missing_ok=True)
        Path(paths.root / "service_task.xml").unlink(missing_ok=True)
        _remove_service_state(service_state_path(paths))
    return {"status": "uninstalled", "service_name": name, "stopped_pids": stopped}


def supervise(
    *,
    children: Sequence[int],
    is_alive: Callable[[int], bool],
    stop_requested: Callable[[], bool],
    sleep: Callable[[float], None],
    stop: Callable[[], object] | None = None,
    interval: float = 1.0,
) -> int:
    """Supervise the recorded children until a stop is requested or one dies.

    Returns ``0`` on a clean stop request and ``1`` when a child exited, so the
    service manager can restart the supervised instance on child failure.
    """
    live = tuple(child for child in children if child > 0)
    if not live:
        raise ValueError("children must contain at least one process ID")
    while not stop_requested():
        if any(not is_alive(pid) for pid in live):
            return 1
        sleep(interval)
    if stop is not None:
        stop()
    return 0


__all__ = [
    "ServiceState",
    "build_windows_delete_task_args",
    "build_windows_run_task_args",
    "build_windows_stop_task_args",
    "build_windows_task_create_command",
    "ensure_ui_assets",
    "install_service",
    "launch_agent_plist",
    "platform_service_kind",
    "read_service_state",
    "resolve_service_interpreter",
    "service_name",
    "service_state_path",
    "supervise",
    "systemd_unit_text",
    "uninstall_service",
    "venv_editable_roots",
    "venv_site_packages",
    "windows_task_xml",
]
