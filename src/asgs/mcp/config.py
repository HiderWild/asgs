"""Startup configuration and fixed-root opening for the MCP process."""

from __future__ import annotations

import argparse
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from platformdirs import user_state_path

from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext, find_project_manifest_at, load_project_context
from asgs.workspaces import WorkspaceCatalog
from asgs.worktree.agent_identity import AGENT_TYPES, AgentType
from asgs.worktree.resolver import WorktreeId, bound_directory

_PORT_TEXT = re.compile(r"[0-9]+")
_TRANSPORTS = ("stdio", "http")


class StartupConfigError(ValueError):
    """A stable, user-facing invalid MCP process configuration."""


@dataclass(frozen=True)
class McpConfig:
    """The complete, immutable configuration for one MCP server process."""

    project_root: Path
    transport: Literal["stdio", "http"]
    host: str | None
    port: int | None
    catalog_path: Path
    actor: str
    bound_workdir: Path | None = None  # declared ASGS_PWD / --pwd (startup-validated member)
    bound_worktree_id: WorktreeId | None = None  # the bound worktree's id, resolved at startup
    agent_type: AgentType = (
        "explorer"  # declared --agent-type / ASGS_AGENT_TYPE; audit metadata only
    )
    agent_type_declared: bool = False  # True only when the type was explicitly declared at startup


class ExactRoot:
    """Open exactly one configured project without parent discovery fallback."""

    def __init__(self, configured_root: Path) -> None:
        self._configured_root = Path(configured_root)

    def open(self) -> ProjectContext:
        """Load the direct project at the configured root or fail closed."""
        root = self._configured_root.resolve()
        if not root.is_dir() or find_project_manifest_at(root) is None:
            raise _fixed_root_error(root)
        context = load_project_context(root)
        if context.root.resolve() != root:
            raise _fixed_root_error(root)
        return context


def _parse_cli_port(value: str) -> int:
    if _PORT_TEXT.fullmatch(value) is None:
        raise argparse.ArgumentTypeError("HTTP port must contain only ASCII base-10 digits")
    return int(value, 10)


def build_parser() -> argparse.ArgumentParser:
    """Build the stable MCP process command-line parser."""
    parser = argparse.ArgumentParser(
        prog="asgs-mcp", description="Serve one fixed ASGS project over MCP."
    )
    parser.add_argument("--project-root")
    parser.add_argument("--transport", choices=_TRANSPORTS)
    parser.add_argument("--host")
    parser.add_argument("--port", type=_parse_cli_port)
    parser.add_argument("--workspace-catalog")
    parser.add_argument("--actor")
    parser.add_argument("--pwd")
    parser.add_argument("--agent-type")
    return parser


def configured(
    cli_value: object, environment: Mapping[str, str], name: str, default: object
) -> object:
    """Return the selected CLI/environment/default value without reading losers."""
    if cli_value is not None:
        if type(cli_value) is not str:
            raise StartupConfigError(f"{name} must be a string")
        if cli_value == "":
            raise StartupConfigError(f"{name} must not be empty")
        return cli_value
    if name in environment:
        value = environment[name]
        if type(value) is not str:
            raise StartupConfigError(f"{name} must be a string")
        if value == "":
            raise StartupConfigError(f"{name} must not be empty")
        return value
    return default


def parse_selected_port(cli_port: object, environment: Mapping[str, str]) -> int | None:
    """Return the selected HTTP port without interpreting lower-priority input."""
    if cli_port is not None:
        if type(cli_port) is not int or not 1 <= cli_port <= 65535:
            raise StartupConfigError("HTTP port must be a base-10 integer from 1 through 65535")
        return cli_port
    if "ASGS_MCP_PORT" not in environment:
        return None
    raw_port = environment["ASGS_MCP_PORT"]
    if type(raw_port) is not str:
        raise StartupConfigError("ASGS_MCP_PORT must contain only base-10 digits")
    if raw_port == "":
        raise StartupConfigError("ASGS_MCP_PORT must not be empty")
    if _PORT_TEXT.fullmatch(raw_port) is None:
        raise StartupConfigError("ASGS_MCP_PORT must contain only base-10 digits")
    port = int(raw_port, 10)
    if not 1 <= port <= 65535:
        raise StartupConfigError("ASGS_MCP_PORT must be from 1 through 65535")
    return port


def validate_transport(transport: str, host: object, port: object) -> tuple[str | None, int | None]:
    """Require either stdio or one explicitly configured literal loopback listener."""
    if transport == "stdio":
        if host is not None or port is not None:
            raise StartupConfigError("stdio transport does not allow host or port configuration")
        return None, None
    if (
        transport != "http"
        or type(host) is not str
        or host not in {"127.0.0.1", "::1"}
        or type(port) is not int
        or not 1 <= port <= 65535
    ):
        raise StartupConfigError("HTTP requires literal loopback host and port 1 through 65535")
    return host, port


def parse_config(argv: Sequence[str], environment: Mapping[str, str] | None = None) -> McpConfig:
    """Parse one process configuration using CLI, environment, then defaults."""
    effective_environment = os.environ if environment is None else environment
    namespace = build_parser().parse_args(argv)

    project_root_value = configured(
        namespace.project_root, effective_environment, "ASGS_MCP_PROJECT_ROOT", None
    )
    if project_root_value is None:
        raise StartupConfigError("ASGS MCP project root is required")
    transport_value = configured(
        namespace.transport, effective_environment, "ASGS_MCP_TRANSPORT", "stdio"
    )
    if transport_value not in _TRANSPORTS:
        raise StartupConfigError("ASGS_MCP_TRANSPORT must be exactly stdio or http")
    transport = cast(Literal["stdio", "http"], transport_value)
    actor_value = configured(namespace.actor, effective_environment, "ASGS_MCP_ACTOR", "asgs-mcp")
    catalog_value = configured(
        namespace.workspace_catalog,
        effective_environment,
        "ASGS_MCP_WORKSPACE_CATALOG",
        Path(user_state_path("asgs", "ASGS")) / "workspaces.yaml",
    )
    pwd_value = configured(namespace.pwd, effective_environment, "ASGS_PWD", None)
    agent_type_value = configured(
        namespace.agent_type, effective_environment, "ASGS_AGENT_TYPE", "explorer"
    )
    if agent_type_value not in AGENT_TYPES:
        raise StartupConfigError("ASGS_AGENT_TYPE must be exactly explorer, planner, or executor")
    agent_type = cast(AgentType, agent_type_value)
    agent_type_declared = (
        namespace.agent_type is not None or "ASGS_AGENT_TYPE" in effective_environment
    )

    if type(project_root_value) is not str:
        raise StartupConfigError("ASGS_MCP_PROJECT_ROOT must be a path string")
    if type(actor_value) is not str or actor_value == "":
        raise StartupConfigError("ASGS MCP actor must not be empty")
    if not isinstance(catalog_value, (str, Path)):
        raise StartupConfigError("ASGS_MCP_WORKSPACE_CATALOG must be a path string")

    project_root = Path(project_root_value).resolve()
    catalog_path = Path(catalog_value).resolve()
    if transport == "stdio":
        if (
            namespace.host is not None
            or namespace.port is not None
            or "ASGS_MCP_HOST" in effective_environment
            or "ASGS_MCP_PORT" in effective_environment
        ):
            raise StartupConfigError("stdio transport does not allow host or port configuration")
        host, port = validate_transport(transport, None, None)
    else:
        host_value = configured(namespace.host, effective_environment, "ASGS_MCP_HOST", "127.0.0.1")
        if type(host_value) is not str:
            raise StartupConfigError("ASGS_MCP_HOST must be a string")
        selected_port = parse_selected_port(namespace.port, effective_environment)
        host, port = validate_transport(transport, host_value, selected_port)

    bound_workdir: Path | None = None
    bound_worktree_id: WorktreeId | None = None
    if pwd_value is not None:
        if type(pwd_value) is not str:
            raise StartupConfigError("ASGS_PWD must be a path string")
        bound_workdir = Path(pwd_value).resolve()
        catalog_entries = {
            workspace.root.resolve(): workspace
            for workspace in WorkspaceCatalog(catalog_path).list_all()
        }
        bound_worktree_id = bound_directory(
            project_root, bound_workdir, catalog_entries=catalog_entries
        )
        if bound_worktree_id is None:
            raise StartupConfigError(
                "ASGS_PWD must be a working directory of the configured repository"
            )

    return McpConfig(
        project_root=project_root,
        transport=transport,
        host=host,
        port=port,
        catalog_path=catalog_path,
        actor=actor_value,
        bound_workdir=bound_workdir,
        bound_worktree_id=bound_worktree_id,
        agent_type=agent_type,
        agent_type_declared=agent_type_declared,
    )


def catalog_for(config: McpConfig) -> WorkspaceCatalog:
    """Construct the process-selected workspace catalog without changing CLI behavior."""
    return WorkspaceCatalog(config.catalog_path)


def _fixed_root_error(root: Path) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_PROJECT,
        "Invalid ASGS project.",
        details={"root": str(root), "operation": "fixed_root"},
    )


__all__ = [
    "ExactRoot",
    "McpConfig",
    "StartupConfigError",
    "build_parser",
    "catalog_for",
    "configured",
    "parse_config",
    "parse_selected_port",
    "validate_transport",
]
