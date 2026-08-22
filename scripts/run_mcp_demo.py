"""Run the documented ASGS MCP protocol demo in one disposable local checkout."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


_ROOT = Path(__file__).resolve().parents[1]
_FIXTURE_ROOT = _ROOT / "examples" / "mcp-demo"
_TIMEOUT_SECONDS = 20


def run_git(project: Path, *arguments: str) -> None:
    """Run one local Git setup command for the copied fixture only."""
    subprocess.run(
        ["git", *arguments],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        timeout=_TIMEOUT_SECONDS,
    )


def _payload(result: object) -> Mapping[str, object]:
    """Return the structured MCP success payload or fail the demonstration."""
    is_error = getattr(result, "isError", None)
    payload = getattr(result, "structuredContent", None)
    if is_error is not False or not isinstance(payload, Mapping):
        raise RuntimeError("ASGS MCP demo received an unexpected tool result")
    return payload


async def run_stdio_demo(project: Path, catalog: Path) -> dict[str, object]:
    """Exercise attach/read/create/replay/query through the published console entry."""
    parameters = StdioServerParameters(
        command="uv",
        args=[
            "run",
            "asgs-mcp",
            "--project-root",
            str(project),
            "--workspace-catalog",
            str(catalog),
            "--actor",
            "mcp-demo",
            "--transport",
            "stdio",
        ],
        cwd=str(_ROOT),
    )
    diagnostics_path = catalog.parent / "server.stderr"
    diagnostics_path.parent.mkdir(parents=True, exist_ok=True)
    with diagnostics_path.open("w", encoding="utf-8") as diagnostics:
        async with stdio_client(parameters, errlog=diagnostics) as streams:
            async with ClientSession(*streams) as session:
                await asyncio.wait_for(session.initialize(), timeout=_TIMEOUT_SECONDS)
                attached = _payload(
                    await asyncio.wait_for(
                        session.call_tool("asgs_workspace_attach", {}), timeout=_TIMEOUT_SECONDS
                    )
                )
                workspace_id = attached.get("workspace_id")
                if type(workspace_id) is not str:
                    raise RuntimeError("ASGS MCP demo attach did not return a workspace ID")

                read = _payload(
                    await asyncio.wait_for(
                        session.call_tool("asgs_node", {"record_id": "task.demo"}),
                        timeout=_TIMEOUT_SECONDS,
                    )
                )
                nodes = read.get("nodes")
                if not isinstance(nodes, list) or not any(
                    isinstance(node, Mapping) and node.get("record_id") == "task.demo"
                    for node in nodes
                ):
                    raise RuntimeError("ASGS MCP demo could not read task.demo")

                create_arguments = {
                    "workspace_id": workspace_id,
                    "request_id": "mcp-demo-create-task",
                    "record_type": "task",
                    "record_id": "task.demo.created",
                    "expected_revision": 0,
                    "fields": {"summary": "Created by the MCP demo", "status": "active"},
                }
                created = _payload(
                    await asyncio.wait_for(
                        session.call_tool("asgs_record_create", create_arguments),
                        timeout=_TIMEOUT_SECONDS,
                    )
                )
                if created.get("idempotent") is not False:
                    raise RuntimeError("ASGS MCP demo create did not create a new record")

                replay = _payload(
                    await asyncio.wait_for(
                        session.call_tool("asgs_record_create", create_arguments),
                        timeout=_TIMEOUT_SECONDS,
                    )
                )
                if replay.get("idempotent") is not True:
                    raise RuntimeError("ASGS MCP demo create replay was not idempotent")

                queried = _payload(
                    await asyncio.wait_for(
                        session.call_tool("asgs_query", {"record_type": "task"}),
                        timeout=_TIMEOUT_SECONDS,
                    )
                )
                records = queried.get("records")
                created_visible = isinstance(records, list) and any(
                    isinstance(record, Mapping) and record.get("id") == "task.demo.created"
                    for record in records
                )

    return {
        "attached": True,
        "created_record_id": "task.demo.created",
        "created_visible": created_visible,
        "read_record_id": "task.demo",
        "replay_idempotent": True,
    }


def _clear_readonly_and_retry(function: object, path: str, _exc_info: object) -> None:
    """Allow removal of Git's read-only object files on Windows."""
    os.chmod(path, stat.S_IWRITE)
    if not callable(function):  # pragma: no cover - shutil supplies a callable.
        raise TypeError("shutil removal callback must be callable")
    function(path)


def remove_parent(parent: Path) -> None:
    """Remove exactly this run's parent, including Git's read-only objects."""
    shutil.rmtree(parent, onerror=_clear_readonly_and_retry)


def main() -> int:
    """Copy, initialize, demonstrate, and finally remove the one temporary parent."""
    parent = Path(tempfile.mkdtemp(prefix="asgs-mcp-demo-"))
    try:
        project = parent / "project"
        catalog = parent / "catalog" / "workspaces.yaml"
        shutil.copytree(_FIXTURE_ROOT, project)
        # Declare execute so the demo's record write passes the branch-mode
        # filter (plan T4 fail-closed default: a missing runtime manifest is
        # explore); the file is copied into the temporary project only.
        (project / ".asgs" / "runtime.yaml").write_text(
            "runtime_schema: asgs-runtime/v2\nbranch_mode: execute\n",
            encoding="utf-8",
            newline="",
        )
        run_git(project, "init")
        run_git(project, "config", "user.name", "ASGS MCP demo")
        run_git(project, "config", "user.email", "demo@example.invalid")
        run_git(project, "add", ".")
        run_git(project, "commit", "-m", "demo fixture")
        summary = asyncio.run(run_stdio_demo(project, catalog))
        if not catalog.resolve().is_relative_to(parent.resolve()):
            raise RuntimeError("ASGS MCP demo catalog escaped its temporary parent")
        lock_path = catalog.with_name(f".{catalog.name}.lock")
        if not lock_path.resolve().is_relative_to(parent.resolve()):
            raise RuntimeError("ASGS MCP demo catalog lock escaped its temporary parent")
        print(
            json.dumps(
                summary, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
            )
        )
        return 0
    finally:
        remove_parent(parent)


if __name__ == "__main__":
    raise SystemExit(main())
