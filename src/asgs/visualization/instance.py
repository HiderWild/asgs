"""Persistent lifecycle primitives for the ASGS visualization instance."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Literal, Protocol
import urllib.error
import urllib.parse
import urllib.request
from uuid import UUID

from platformdirs import user_state_path
import portalocker
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    ValidationError,
    model_validator,
)

from asgs.application import workspace_catalog_path
from asgs.errors import AsgsError
from asgs.workspaces import Workspace, WorkspaceCatalog


_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
_STOP_TIMEOUT = 5.0
_LOCK_TIMEOUT = 5.0
_READINESS_TIMEOUT = 10.0
_ERROR_ACCESS_DENIED = 5
_ERROR_INVALID_PARAMETER = 87
_PROCESS_TERMINATE = 0x0001
_SYNCHRONIZE = 0x00100000
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102


class InstanceRuntimeError(RuntimeError):
    """Stable lifecycle error emitted by the workspace instance command."""

    def __init__(
        self, code: str, message: str, details: dict[str, object] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
        self.args = (code, message, details)

    def __str__(self) -> str:
        return self.message


class InstanceState(BaseModel):
    """Strict machine-local identity for one API/UI process pair."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, populate_by_name=True)

    state_schema: Literal["asgs-visualization-instance/v1"] = Field(
        default="asgs-visualization-instance/v1", alias="schema"
    )
    phase: Literal["starting", "ready"]
    api_pid: StrictInt = Field(gt=0)
    ui_pid: StrictInt | None = Field(default=None, gt=0)
    project_root: StrictStr = Field(min_length=1)
    catalog_path: StrictStr = Field(min_length=1)
    api_host: Literal["127.0.0.1", "::1"]
    api_port: StrictInt = Field(ge=1, le=65535)
    ui_host: Literal["127.0.0.1", "::1"]
    ui_port: StrictInt = Field(ge=1, le=65535)
    api_url: StrictStr = Field(min_length=1)
    ui_url: StrictStr = Field(min_length=1)
    api_log: StrictStr = Field(min_length=1)
    ui_log: StrictStr = Field(min_length=1)
    project_id: UUID
    workspace_id: UUID

    @model_validator(mode="after")
    def _ready_has_both_children(self) -> InstanceState:
        if self.phase == "ready" and self.ui_pid is None:
            raise ValueError("ready instances require both API and UI process IDs")
        return self


@dataclass(frozen=True)
class InstancePaths:
    """Machine-local files owned by the visualization instance lifecycle."""

    root: Path
    state: Path
    lock: Path
    logs: Path

    @classmethod
    def under(cls, root: Path) -> InstancePaths:
        normalized = Path(root)
        return cls(
            root=normalized,
            state=normalized / "instance.json",
            lock=normalized / "instance.lock",
            logs=normalized / "logs",
        )


class _ChildProcess(Protocol):
    pid: int


def runtime_paths() -> InstancePaths:
    """Return the machine-local directory shared by formal and debug instances."""
    return InstancePaths.under(Path(user_state_path("asgs", "ASGS")) / "visualization")


def _state_error(code: str, message: str, path: Path) -> InstanceRuntimeError:
    return InstanceRuntimeError(code, message, details={"path": str(path)})


def _read_state(path: Path) -> InstanceState | None:
    """Read one strict state document without changing lifecycle state."""
    state_path = Path(path)
    try:
        payload = state_path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        raise _state_error(
            "INSTANCE_STATE_READ_FAILED", "Unable to read ASGS instance state.", state_path
        ) from None
    try:
        return InstanceState.model_validate_json(payload)
    except (ValidationError, ValueError):
        raise _state_error(
            "INSTANCE_STATE_INVALID", "Invalid ASGS instance state.", state_path
        ) from None


def _write_state(path: Path, state: InstanceState) -> None:
    """Atomically persist one starting or ready lifecycle state."""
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
        raise _state_error(
            "INSTANCE_STATE_WRITE_FAILED", "Unable to write ASGS instance state.", state_path
        ) from None


def _stop_recorded_processes(
    state: InstanceState,
    *,
    is_alive: Callable[[int], bool],
    terminate: Callable[[int], None],
    wait: Callable[[int, float], None],
) -> tuple[int, ...]:
    """Stop only live PIDs explicitly recorded by ASGS instance state."""
    stopped: list[int] = []
    for pid in (state.api_pid, state.ui_pid):
        if pid is None or pid in stopped or not is_alive(pid):
            continue
        terminate(pid)
        wait(pid, _STOP_TIMEOUT)
        stopped.append(pid)
    return tuple(stopped)


def _port_in_use_error(host: str, port: int) -> InstanceRuntimeError:
    return InstanceRuntimeError(
        "PORT_IN_USE",
        "ASGS visualization port is already in use.",
        details={"host": host, "port": port},
    )


def _ensure_ports_available(
    endpoints: Iterable[tuple[str, int]],
    *,
    is_available: Callable[[str, int], bool],
    port_owner: Callable[[str, int], int | None] | None = None,
    is_asgs_process: Callable[[int], bool] | None = None,
    is_alive: Callable[[int], bool] | None = None,
    terminate: Callable[[int], None] | None = None,
    wait: Callable[[int, float], None] | None = None,
) -> None:
    """Reject an occupied endpoint, force-killing ASGS visualization owners first.

    With only ``is_available`` the legacy behavior is preserved: any occupied
    endpoint raises PORT_IN_USE without discovering or acting on its owner.
    When ``port_owner``/``is_asgs_process``/``is_alive``/``terminate``/``wait``
    are supplied, an occupied endpoint whose owner is an ASGS visualization
    process is force-stopped and re-checked; any other owner or an unknown
    owner raises PORT_IN_USE (conservative, never kills on suspicion).
    """
    for host, port in endpoints:
        if is_available(host, port):
            continue
        if port_owner is None or is_asgs_process is None:
            raise _port_in_use_error(host, port)
        if is_alive is None or terminate is None or wait is None:
            raise _port_in_use_error(host, port)
        owner = port_owner(host, port)
        if owner is None or not is_asgs_process(owner):
            raise _port_in_use_error(host, port)
        if is_alive(owner):
            terminate(owner)
            wait(owner, _STOP_TIMEOUT)
        if not is_available(host, port):
            raise _port_in_use_error(host, port)


def _background_spawn_options(platform_name: str) -> dict[str, object]:
    """Return the process-detachment options for the current platform family."""
    if platform_name == "win32":
        return {"creationflags": _CREATE_NO_WINDOW | _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


@contextmanager
def _lifecycle_lock(path: Path, *, timeout: float = _LOCK_TIMEOUT) -> Iterator[None]:
    """Serialize local instance lifecycle commands without coordinating other machines."""
    lock_path = Path(path)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock = portalocker.Lock(
            lock_path,
            mode="a+",
            timeout=timeout,
            flags=portalocker.LockFlags.EXCLUSIVE | portalocker.LockFlags.NON_BLOCKING,
            encoding="utf-8",
        )
        lock.acquire()
    except (OSError, portalocker.exceptions.LockException):
        raise InstanceRuntimeError(
            "INSTANCE_LOCKED",
            "Another ASGS instance lifecycle command is running.",
            details={"path": str(lock_path)},
        ) from None
    try:
        yield
    finally:
        lock.release()


def _pid_is_alive(pid: int) -> bool:
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(_SYNCHRONIZE, False, pid)
        if not handle:
            return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
        try:
            result = int(kernel32.WaitForSingleObject(handle, 0))
            return result == _WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _terminate_single_pid(pid: int) -> None:
    """Terminate exactly one recorded ASGS process on the current platform."""
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(_PROCESS_TERMINATE | _SYNCHRONIZE, False, pid)
        if not handle:
            error = ctypes.get_last_error()
            if error == _ERROR_INVALID_PARAMETER:
                return
            raise InstanceRuntimeError(
                "INSTANCE_STOP_FAILED",
                "Unable to stop a recorded ASGS instance process.",
                details={"pid": pid, "winerror": error},
            ) from None
        try:
            if not kernel32.TerminateProcess(handle, 0):
                raise InstanceRuntimeError(
                    "INSTANCE_STOP_FAILED",
                    "Unable to stop a recorded ASGS instance process.",
                    details={"pid": pid, "winerror": ctypes.get_last_error()},
                )
        finally:
            kernel32.CloseHandle(handle)
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        raise InstanceRuntimeError(
            "INSTANCE_STOP_FAILED",
            "Unable to stop a recorded ASGS instance process.",
            details={"pid": pid},
        ) from None


def _terminate_pid(pid: int) -> None:
    """Terminate one recorded process on the current platform."""
    _terminate_single_pid(pid)


def _wait_pid(pid: int, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_is_alive(pid):
            return
        time.sleep(0.05)
    raise InstanceRuntimeError(
        "INSTANCE_STOP_TIMEOUT",
        "A recorded ASGS instance process did not stop in time.",
        details={"pid": pid, "timeout": timeout},
    )


def _port_is_available(host: str, port: int) -> bool:
    family = socket.AF_INET6 if host == "::1" else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as listener:
            listener.bind((host, port))
    except OSError:
        return False
    return True


def _command_stdout(command: Sequence[str]) -> str:
    """Run one read-only discovery command and return its stdout text.

    Returns an empty string on any launch or read failure so callers can
    treat an unknown owner conservatively instead of crashing.
    """
    try:
        if sys.platform == "win32":
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5.0,
                creationflags=_CREATE_NO_WINDOW,
            )
        else:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5.0,
            )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout


def _split_local_address(local: str) -> tuple[str, int | None]:
    """Split one netstat ``host:port`` local address into its parts.

    Handles bracket-wrapped IPv6 (``[::1]:9125``), plain IPv4, and bare IPv6.
    """
    if local.startswith("["):
        closing = local.find("]")
        if closing == -1:
            return local, None
        host = local[1:closing]
        port_text = local[closing + 1 :]
        if port_text.startswith(":"):
            port_text = port_text[1:]
    else:
        host, _, port_text = local.rpartition(":")
    try:
        return host, int(port_text)
    except (TypeError, ValueError):
        return host, None


def _owner_covers_host(host: str, owner_host: str) -> bool:
    """True when a listener bound to ``owner_host`` also receives ``host``."""
    if owner_host == host:
        return True
    if "." in host and owner_host == "0.0.0.0":
        return True
    if ":" in host and owner_host == "::":
        return True
    return False


def _windows_port_owner_pid(host: str, port: int) -> int | None:
    """Return the PID listening on ``port`` from ``netstat -ano`` output."""
    wildcard: int | None = None
    for line in _command_stdout(["netstat", "-ano"]).splitlines():
        fields = line.split()
        if len(fields) < 5 or fields[0].upper() != "TCP" or "LISTENING" not in line.upper():
            continue
        owner_host, owner_port = _split_local_address(fields[1])
        if owner_port != port:
            continue
        try:
            pid = int(fields[-1])
        except (TypeError, ValueError):
            continue
        if owner_host == host:
            return pid
        if wildcard is None and _owner_covers_host(host, owner_host):
            wildcard = pid
    return wildcard


def _posix_ss_pid(line: str, port: int, host: str) -> int | None:
    """Return the listening PID encoded in one ``ss -tlnp`` line, else None."""
    fields = line.split()
    if len(fields) < 5 or fields[0] != "LISTEN":
        return None
    owner_host, owner_port = _split_local_address(fields[3])
    if owner_port != port or not _owner_covers_host(host, owner_host):
        return None
    match = re.search(r"pid=(\d+)", line)
    if match is None:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _posix_netstat_pid(line: str, port: int, host: str) -> int | None:
    """Return the listening PID encoded in one ``netstat -tlnp`` line, else None."""
    fields = line.split()
    if len(fields) < 7 or fields[0] not in ("tcp", "tcp6") or fields[5] != "LISTEN":
        return None
    owner_host, owner_port = _split_local_address(fields[3])
    if owner_port != port or not _owner_covers_host(host, owner_host):
        return None
    pid_text = fields[-1].split("/", 1)[0]
    try:
        return int(pid_text)
    except ValueError:
        return None


def _posix_port_owner_pid(host: str, port: int) -> int | None:
    """Return the PID listening on ``port`` using the first working POSIX tool."""
    for item in _command_stdout(["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"]).split():
        try:
            return int(item)
        except (TypeError, ValueError):
            continue
    for line in _command_stdout(["ss", "-tlnp"]).splitlines():
        pid = _posix_ss_pid(line, port, host)
        if pid is not None:
            return pid
    for line in _command_stdout(["netstat", "-tlnp"]).splitlines():
        pid = _posix_netstat_pid(line, port, host)
        if pid is not None:
            return pid
    return None


def _port_owner_pid(host: str, port: int) -> int | None:
    """Return the PID of a process listening on ``port``, else None.

    ``None`` covers both an unoccupied port and a discovery failure; callers
    must treat an unknown owner conservatively (report PORT_IN_USE).
    """
    if sys.platform == "win32":
        return _windows_port_owner_pid(host, port)
    return _posix_port_owner_pid(host, port)


def _process_command_line(pid: int) -> str | None:
    """Return one process's command line, or None when it cannot be read."""
    if sys.platform == "win32":
        # wmic is removed on Windows 11, so read via PowerShell CIM instead.
        # Get-CimInstance prints the raw command line on a single line with no
        # header row (unlike wmic's "CommandLine" table output).
        output = _command_stdout(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_Process -Filter "
                f"'ProcessId={pid}' | Select-Object -ExpandProperty CommandLine",
            ]
        )
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        if lines:
            return lines[0]
        # Fall back to legacy wmic where it is still installed. wmic emits a
        # "CommandLine" header row before the value.
        wmic_output = _command_stdout(
            ["wmic", "process", "where", f"ProcessId={pid}", "get", "CommandLine"]
        )
        wmic_lines = [line.strip() for line in wmic_output.splitlines() if line.strip()]
        return wmic_lines[1] if len(wmic_lines) > 1 else None
    output = _command_stdout(["ps", "-p", str(pid), "-o", "command="])
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return None
    return lines[0]


_ASGS_VISUALIZATION_MARKERS = (
    # -m module form: python -m asgs.visualization.server / asgs.visualization.ui_server
    "asgs.visualization",
    # console-script shim form: python.exe "...\asgs-visualization-api.exe" / "...\asgs-visualization-ui.exe"
    "asgs-visualization",
)


def _is_asgs_visualization_process(pid: int) -> bool:
    """True when ``pid`` runs an ASGS visualization API/UI server child.

    Recognized command-line shapes (case-insensitive substring match):
    - ``-m asgs.visualization.server`` / ``-m asgs.visualization.ui_server`` module form
    - console-script shims ``asgs-visualization-api.exe`` / ``asgs-visualization-ui.exe``
    - any other reference to ``asgs.visualization`` or ``asgs-visualization``

    Command-line discovery failures return False so an unidentifiable process
    is never terminated on suspicion alone.
    """
    command_line = _process_command_line(pid)
    if command_line is None:
        return False
    text = command_line.lower()
    return any(marker in text for marker in _ASGS_VISUALIZATION_MARKERS)


def _child_interpreter() -> str:
    """Return the real interpreter used to spawn API/UI child processes.

    The venv ``python.exe``/``pythonw.exe`` on Windows are ``uv`` launcher stubs
    that re-spawn a console interpreter with a visible window, so the real GUI
    ``pythonw.exe`` from the base prefix is used instead. Children receive the
    venv package path through ``PYTHONPATH`` in ``_spawn_child``.
    """
    if sys.platform == "win32":
        candidate = Path(sys.base_prefix) / "pythonw.exe"
        if candidate.is_file():
            return str(candidate)
    return str(Path(sys.executable))


def _spawn_child(
    command: list[str],
    log_path: Path,
    *,
    popen: Callable[..., _ChildProcess] = subprocess.Popen,
) -> _ChildProcess:
    """Start one detached child with no terminal ownership and durable logs."""
    from asgs.visualization.service_install import venv_python_path

    target_log = Path(log_path)
    target_log.parent.mkdir(parents=True, exist_ok=True)
    child_env: dict[str, str] | None = None
    python_path = venv_python_path()
    if python_path:
        child_env = {**os.environ, "PYTHONPATH": python_path}
    try:
        with target_log.open("ab") as log:
            return popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                close_fds=True,
                env=child_env,
                **_background_spawn_options(sys.platform),
            )
    except OSError:
        raise InstanceRuntimeError(
            "INSTANCE_START_FAILED",
            "Unable to start an ASGS visualization child process.",
            details={"command": command[2] if len(command) > 2 else command[0]},
        ) from None


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _wait_ready(url: str, pid: int, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_is_alive(pid):
            raise InstanceRuntimeError(
                "INSTANCE_START_FAILED",
                "An ASGS visualization child exited before readiness.",
                details={"pid": pid, "url": url},
            )
        try:
            with urllib.request.urlopen(url, timeout=0.5) as response:  # noqa: S310
                if response.status == 200:
                    return
        except (OSError, TimeoutError, urllib.error.URLError):
            time.sleep(0.05)
    raise InstanceRuntimeError(
        "INSTANCE_READINESS_TIMEOUT",
        "ASGS visualization services did not become ready in time.",
        details={"pid": pid, "url": url, "timeout": timeout},
    )


def _remove_state(path: Path) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        raise _state_error(
            "INSTANCE_STATE_WRITE_FAILED", "Unable to remove ASGS instance state.", Path(path)
        ) from None


def _stop_state(state: InstanceState) -> tuple[int, ...]:
    return _stop_recorded_processes(
        state,
        is_alive=_pid_is_alive,
        terminate=_terminate_pid,
        wait=_wait_pid,
    )


def _state_for(
    *,
    phase: Literal["starting", "ready"],
    api_pid: int,
    ui_pid: int | None,
    workspace: Workspace,
    catalog_path: Path,
    api_host: Literal["127.0.0.1", "::1"],
    api_port: int,
    ui_host: Literal["127.0.0.1", "::1"],
    ui_port: int,
    paths: InstancePaths,
) -> InstanceState:
    api_url = f"http://{_url_host(api_host)}:{api_port}"
    ui_base = f"http://{_url_host(ui_host)}:{ui_port}"
    query = urllib.parse.urlencode(
        {
            "api": api_url,
            "project": str(workspace.project_id),
            "workspace": str(workspace.workspace_id),
        }
    )
    return InstanceState(
        phase=phase,
        api_pid=api_pid,
        ui_pid=ui_pid,
        project_root=str(workspace.root),
        catalog_path=str(catalog_path),
        api_host=api_host,
        api_port=api_port,
        ui_host=ui_host,
        ui_port=ui_port,
        api_url=api_url,
        ui_url=f"{ui_base}/?{query}",
        api_log=str(paths.logs / "api.log"),
        ui_log=str(paths.logs / "ui.log"),
        project_id=workspace.project_id,
        workspace_id=workspace.workspace_id,
    )


def start_instance(
    *,
    project_root: Path,
    api_host: Literal["127.0.0.1", "::1"] = "127.0.0.1",
    api_port: int = 9125,
    ui_host: Literal["127.0.0.1", "::1"] = "127.0.0.1",
    ui_port: int = 8125,
    readiness_timeout: float = _READINESS_TIMEOUT,
) -> InstanceState:
    """Replace the recorded instance and return after both detached children are ready."""
    paths = runtime_paths()
    catalog_path = workspace_catalog_path()
    started: list[int] = []
    with _lifecycle_lock(paths.lock):
        workspace = WorkspaceCatalog(catalog_path).attach(Path(project_root))
        existing = _read_state(paths.state)
        if existing is not None:
            _stop_state(existing)
            _remove_state(paths.state)
        _ensure_ports_available(
            ((api_host, api_port), (ui_host, ui_port)),
            is_available=_port_is_available,
            port_owner=_port_owner_pid,
            is_asgs_process=_is_asgs_visualization_process,
            is_alive=_pid_is_alive,
            terminate=_terminate_pid,
            wait=_wait_pid,
        )
        try:
            interpreter = _child_interpreter()
            ui_origin = f"http://{_url_host(ui_host)}:{ui_port}"
            api = _spawn_child(
                [
                    interpreter,
                    "-m",
                    "asgs.visualization.server",
                    "--host",
                    api_host,
                    "--port",
                    str(api_port),
                    "--catalog",
                    str(catalog_path),
                    "--ui-origin",
                    ui_origin,
                ],
                paths.logs / "api.log",
            )
            started.append(api.pid)
            state = _state_for(
                phase="starting",
                api_pid=api.pid,
                ui_pid=None,
                workspace=workspace,
                catalog_path=catalog_path,
                api_host=api_host,
                api_port=api_port,
                ui_host=ui_host,
                ui_port=ui_port,
                paths=paths,
            )
            _write_state(paths.state, state)

            ui = _spawn_child(
                [
                    interpreter,
                    "-m",
                    "asgs.visualization.ui_server",
                    "--host",
                    ui_host,
                    "--port",
                    str(ui_port),
                ],
                paths.logs / "ui.log",
            )
            started.append(ui.pid)
            state = _state_for(
                phase="starting",
                api_pid=api.pid,
                ui_pid=ui.pid,
                workspace=workspace,
                catalog_path=catalog_path,
                api_host=api_host,
                api_port=api_port,
                ui_host=ui_host,
                ui_port=ui_port,
                paths=paths,
            )
            _write_state(paths.state, state)
            _wait_ready(f"{state.api_url}/api/v1/health", api.pid, readiness_timeout)
            _wait_ready(f"http://{_url_host(ui_host)}:{ui_port}/healthz", ui.pid, readiness_timeout)
            ready = state.model_copy(update={"phase": "ready"})
            _write_state(paths.state, ready)
            _log_lifecycle(
                "start",
                paths,
                phase="ready",
                api_pid=ready.api_pid,
                ui_pid=ready.ui_pid,
                api_url=ready.api_url,
            )
            return ready
        except BaseException as error:
            for pid in reversed(started):
                try:
                    if _pid_is_alive(pid):
                        _terminate_pid(pid)
                        _wait_pid(pid, _STOP_TIMEOUT)
                except InstanceRuntimeError:
                    pass
            try:
                _remove_state(paths.state)
            except InstanceRuntimeError:
                pass
            if isinstance(error, (AsgsError, InstanceRuntimeError, KeyboardInterrupt, SystemExit)):
                raise
            raise InstanceRuntimeError(
                "INSTANCE_START_FAILED", "Unable to start the ASGS visualization instance."
            ) from None


def _stop_instance_locked(paths: InstancePaths) -> dict[str, object]:
    """Stop recorded children and clear state while the lifecycle lock is held."""
    state = _read_state(paths.state)
    if state is None:
        return {"status": "stopped", "stopped_pids": []}
    stopped = _stop_state(state)
    _remove_state(paths.state)
    _log_lifecycle("stop", paths, stopped_pids=list(stopped))
    return {"status": "stopped", "stopped_pids": list(stopped)}


def stop_instance() -> dict[str, object]:
    """Stop only the process IDs recorded in the current instance state."""
    paths = runtime_paths()
    with _lifecycle_lock(paths.lock):
        return _stop_instance_locked(paths)


def status_instance() -> dict[str, object]:
    """Read the current state without cleaning, stopping, or starting processes."""
    from asgs.visualization.service_install import read_service_state

    paths = runtime_paths()
    state = _read_state(paths.state)
    service = read_service_state(paths)
    result: dict[str, object]
    if state is None:
        result = {"status": "stopped"}
    else:
        result = {
            "status": state.phase,
            "api_alive": _pid_is_alive(state.api_pid),
            "ui_alive": state.ui_pid is not None and _pid_is_alive(state.ui_pid),
            "instance": state.model_dump(mode="json", by_alias=True),
        }
    result["service"] = (
        {"installed": False}
        if service is None
        else {"installed": True, **service.model_dump(mode="json", by_alias=True)}
    )
    return result


def _env_port(name: str, default: int) -> int:
    """Return a fixed service port from the environment, else the default."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if 1 <= value <= 65535 else default


def _redirect_service_log(paths: InstancePaths) -> None:
    """Point the supervisor's own output at one durable service log file."""
    paths.logs.mkdir(parents=True, exist_ok=True)
    log_path = paths.logs / "service-run.log"
    log = open(log_path, "a", encoding="utf-8", errors="backslashreplace")
    if sys.stdout is not None:
        reconfigure = getattr(sys.stdout, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(errors="backslashreplace")
            except (AttributeError, ValueError, OSError, io.UnsupportedOperation, TypeError):
                pass
    sys.stdout = log
    sys.stderr = log


def _log_lifecycle(event: str, paths: InstancePaths, **details: object) -> None:
    """Append one start/stop lifecycle event to a durable audit log."""
    try:
        paths.logs.mkdir(parents=True, exist_ok=True)
        with (paths.logs / "lifecycle.log").open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps({"event": event, **details}, ensure_ascii=False, sort_keys=True) + "\n"
            )
    except OSError:
        pass


def _service_run(
    *,
    project_root: Path,
    api_host: Literal["127.0.0.1", "::1"],
    api_port: int,
    ui_host: Literal["127.0.0.1", "::1"],
    ui_port: int,
) -> int:
    """Run the supervised internal service entry for the service manager."""
    from asgs.visualization.service_install import (
        supervise,
        venv_editable_roots,
        venv_site_packages,
    )

    project_root = Path(project_root).resolve()
    _redirect_service_log(runtime_paths())
    print(
        json.dumps(
            {"event": "service-run-start", "project_root": str(project_root)},
            ensure_ascii=False,
            sort_keys=True,
        ),
        flush=True,
    )
    os.chdir(project_root)
    site_packages = venv_site_packages()
    editable_roots = venv_editable_roots()
    python_path = os.pathsep.join(filter(None, (editable_roots, site_packages)))
    if python_path and "PYTHONPATH" not in os.environ:
        os.environ["PYTHONPATH"] = python_path
    state = start_instance(
        project_root=project_root,
        api_host=api_host,
        api_port=api_port,
        ui_host=ui_host,
        ui_port=ui_port,
    )
    stop_requested = threading.Event()

    def _on_signal(_signum: int, _frame: object) -> None:
        stop_requested.set()

    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_signal)
    if hasattr(signal, "SIGINT"):
        signal.signal(signal.SIGINT, _on_signal)
    code = supervise(
        children=(state.api_pid, state.ui_pid or 0),
        is_alive=_pid_is_alive,
        stop_requested=stop_requested.is_set,
        sleep=time.sleep,
        stop=stop_instance,
    )
    reason = "stop_requested" if code == 0 else "child_exit"
    print(
        json.dumps(
            {"event": "service-run-exit", "reason": reason, "exit_code": code},
            ensure_ascii=False,
            sort_keys=True,
        ),
        flush=True,
    )
    return code


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Manage the local ASGS product workspace.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    start = subparsers.add_parser("start", help="Replace and start the background instance.")
    start.add_argument("--project-root", required=True, type=Path)
    start.add_argument("--api-host", choices=sorted(_LOOPBACK_HOSTS), default="127.0.0.1")
    start.add_argument("--api-port", type=int, default=_env_port("ASGS_BACKEND_PORT", 9125))
    start.add_argument("--ui-host", choices=sorted(_LOOPBACK_HOSTS), default="127.0.0.1")
    start.add_argument("--ui-port", type=int, default=_env_port("ASGS_WEB_UI_PORT", 8125))
    subparsers.add_parser("stop", help="Stop the recorded background instance.")
    subparsers.add_parser("status", help="Read the recorded background instance state.")
    install = subparsers.add_parser(
        "install-service", help="Register and start the autostart service for this project."
    )
    install.add_argument("--project-root", required=True, type=Path)
    install.add_argument("--api-host", choices=sorted(_LOOPBACK_HOSTS), default="127.0.0.1")
    install.add_argument("--api-port", type=int, default=_env_port("ASGS_BACKEND_PORT", 9125))
    install.add_argument("--ui-host", choices=sorted(_LOOPBACK_HOSTS), default="127.0.0.1")
    install.add_argument("--ui-port", type=int, default=_env_port("ASGS_WEB_UI_PORT", 8125))
    uninstall = subparsers.add_parser(
        "uninstall-service", help="Stop and remove the autostart service for this project."
    )
    uninstall.add_argument("--project-root", required=True, type=Path)
    service_run = subparsers.add_parser(
        "service-run", help="(internal) supervised service entry for the service manager."
    )
    service_run.add_argument("--project-root", required=True, type=Path)
    service_run.add_argument("--api-host", choices=sorted(_LOOPBACK_HOSTS), default="127.0.0.1")
    service_run.add_argument("--api-port", type=int, default=_env_port("ASGS_BACKEND_PORT", 9125))
    service_run.add_argument("--ui-host", choices=sorted(_LOOPBACK_HOSTS), default="127.0.0.1")
    service_run.add_argument("--ui-port", type=int, default=_env_port("ASGS_WEB_UI_PORT", 8125))
    arguments = parser.parse_args(argv)
    if arguments.command in ("start", "install-service", "service-run"):
        if not 1 <= arguments.api_port <= 65535 or not 1 <= arguments.ui_port <= 65535:
            parser.error("ports must be between 1 and 65535")
    return arguments


def _success_payload(state: InstanceState) -> dict[str, object]:
    return {
        "status": "ready",
        "instance": state.model_dump(mode="json", by_alias=True),
    }


def main(argv: Sequence[str] | None = None) -> None:
    """Run the start, stop, status, install-service, or uninstall-service command."""
    arguments = _arguments(argv)
    try:
        if arguments.command == "start":
            result: dict[str, object] = _success_payload(
                start_instance(
                    project_root=arguments.project_root,
                    api_host=arguments.api_host,
                    api_port=arguments.api_port,
                    ui_host=arguments.ui_host,
                    ui_port=arguments.ui_port,
                )
            )
        elif arguments.command == "stop":
            result = stop_instance()
        elif arguments.command == "status":
            result = status_instance()
        elif arguments.command == "install-service":
            from asgs.visualization.service_install import install_service

            result = install_service(
                project_root=arguments.project_root,
                api_host=arguments.api_host,
                api_port=arguments.api_port,
                ui_host=arguments.ui_host,
                ui_port=arguments.ui_port,
            )
        elif arguments.command == "uninstall-service":
            from asgs.visualization.service_install import uninstall_service

            result = uninstall_service(project_root=arguments.project_root)
        else:
            exit_code = _service_run(
                project_root=arguments.project_root,
                api_host=arguments.api_host,
                api_port=arguments.api_port,
                ui_host=arguments.ui_host,
                ui_port=arguments.ui_port,
            )
            raise SystemExit(exit_code)
    except (AsgsError, InstanceRuntimeError) as error:
        if isinstance(error, AsgsError):
            code = error.code.value
            details = error.details
        else:
            code = error.code
            details = error.details
        print(
            json.dumps(
                {
                    "status": "error",
                    "error": {"code": code, "message": str(error), "details": details},
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})


if __name__ == "__main__":  # pragma: no cover - module entry point.
    main()


__all__ = [
    "InstancePaths",
    "InstanceRuntimeError",
    "InstanceState",
    "main",
    "runtime_paths",
    "start_instance",
    "status_instance",
    "stop_instance",
]
