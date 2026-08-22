"""Contracts for the fixed-process MCP startup configuration."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from asgs.errors import AsgsError, ErrorCode
from asgs.mcp.config import (
    ExactRoot,
    McpConfig,
    StartupConfigError,
    build_parser,
    catalog_for,
    parse_config,
    parse_selected_port,
    validate_transport,
)
from asgs.workspaces import WorkspaceCatalog


def _environment(root: Path, **overrides: str) -> dict[str, str]:
    return {
        "ASGS_MCP_PROJECT_ROOT": str(root),
        "ASGS_MCP_TRANSPORT": "stdio",
        "ASGS_MCP_ACTOR": "test-agent",
        "ASGS_MCP_WORKSPACE_CATALOG": str(root.parent / "catalog" / "workspaces.yaml"),
        **overrides,
    }


def test_cli_wins_over_environment(tmp_path: Path) -> None:
    config = parse_config(
        ["--project-root", str(tmp_path / "cli"), "--actor", "cli-agent"],
        {
            "ASGS_MCP_PROJECT_ROOT": str(tmp_path / "environment"),
            "ASGS_MCP_ACTOR": "environment-agent",
        },
    )

    assert config.project_root == (tmp_path / "cli").resolve()
    assert config.actor == "cli-agent"


@pytest.mark.parametrize(
    "name",
    [
        "ASGS_MCP_PROJECT_ROOT",
        "ASGS_MCP_TRANSPORT",
        "ASGS_MCP_ACTOR",
        "ASGS_MCP_WORKSPACE_CATALOG",
    ],
)
def test_empty_selected_environment_value_is_invalid(fixture_project: Path, name: str) -> None:
    environment = _environment(fixture_project)
    environment[name] = ""

    with pytest.raises(StartupConfigError, match=f"{name} must not be empty"):
        parse_config([], environment)


def test_cli_selection_does_not_parse_an_invalid_lower_priority_environment_port(
    fixture_project: Path,
) -> None:
    config = parse_config(
        ["--project-root", str(fixture_project), "--transport", "http", "--port", "8124"],
        {"ASGS_MCP_PORT": "+8123"},
    )

    assert config.port == 8124


def test_http_cli_host_and_port_ignore_lower_priority_environment_values(
    fixture_project: Path,
) -> None:
    config = parse_config(
        [
            "--project-root",
            str(fixture_project),
            "--transport",
            "http",
            "--host",
            "::1",
            "--port",
            "8124",
        ],
        {"ASGS_MCP_HOST": "localhost", "ASGS_MCP_PORT": "+8123"},
    )

    assert config.host == "::1"
    assert config.port == 8124


def test_project_root_is_required() -> None:
    with pytest.raises(StartupConfigError, match="ASGS MCP project root is required"):
        parse_config([], {})


def test_default_stdio_actor_and_catalog_are_selected(
    fixture_project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import asgs.mcp.config as config_module

    state_directory = tmp_path / "state"
    monkeypatch.setattr(config_module, "user_state_path", lambda *_args, **_kwargs: state_directory)

    config = parse_config(["--project-root", str(fixture_project)], {})

    assert config.transport == "stdio"
    assert config.actor == "asgs-mcp"
    assert config.host is None
    assert config.port is None
    assert config.catalog_path == (state_directory / "workspaces.yaml").resolve()
    assert config.bound_workdir is None
    assert config.bound_worktree_id is None


def test_paths_are_resolved_and_config_is_immutable(fixture_project: Path, tmp_path: Path) -> None:
    project_relative = fixture_project.parent / "." / fixture_project.name
    catalog_relative = tmp_path / "catalog" / ".." / "catalog" / "workspaces.yaml"
    config = parse_config(
        [
            "--project-root",
            str(project_relative),
            "--workspace-catalog",
            str(catalog_relative),
        ],
        {},
    )

    assert config.project_root == fixture_project.resolve()
    assert config.catalog_path == catalog_relative.resolve()
    with pytest.raises(FrozenInstanceError):
        config.actor = "other"  # type: ignore[misc]


def test_actor_must_be_nonempty(fixture_project: Path) -> None:
    with pytest.raises(StartupConfigError, match="ACTOR"):
        parse_config(["--project-root", str(fixture_project), "--actor", ""], {})


@pytest.mark.parametrize("value", ["", "HTTP", "stdio ", "socket"])
def test_transport_must_be_exact_for_environment(fixture_project: Path, value: str) -> None:
    with pytest.raises(StartupConfigError):
        parse_config(
            [], {"ASGS_MCP_PROJECT_ROOT": str(fixture_project), "ASGS_MCP_TRANSPORT": value}
        )


def test_parser_help_and_transport_choices_are_stable(capsys: pytest.CaptureFixture[str]) -> None:
    parser = build_parser()

    assert parser.prog == "asgs-mcp"
    assert parser.description == "Serve one fixed ASGS project over MCP."
    with pytest.raises(SystemExit) as caught:
        parser.parse_args(["--help"])
    assert caught.value.code == 0
    help_text = capsys.readouterr().out
    assert "--project-root" in help_text
    assert "--transport {stdio,http}" in help_text
    assert "--host" in help_text
    assert "--port" in help_text
    assert "--workspace-catalog" in help_text
    assert "--actor" in help_text
    assert "--pwd" in help_text
    assert "--agent-type" in help_text
    with pytest.raises(SystemExit) as invalid:
        parser.parse_args(["--transport", "HTTP"])
    assert invalid.value.code == 2


def test_http_port_from_environment_is_strict_base_ten(fixture_project: Path) -> None:
    config = parse_config(
        [],
        {
            "ASGS_MCP_PROJECT_ROOT": str(fixture_project),
            "ASGS_MCP_TRANSPORT": "http",
            "ASGS_MCP_PORT": "8123",
        },
    )

    assert config.host == "127.0.0.1"
    assert config.port == 8123


def test_http_requires_an_explicit_port(fixture_project: Path) -> None:
    with pytest.raises(StartupConfigError, match="HTTP requires literal loopback host and port"):
        parse_config(
            ["--project-root", str(fixture_project), "--transport", "http"],
            {},
        )


@pytest.mark.parametrize(
    "host",
    [
        "",
        " ",
        "\t",
        "localhost",
        "LOCALHOST",
        "0.0.0.0",
        "127.0.0.2",
        "[::1]",
        "::01",
        "127.0.0.1 ",
    ],
)
def test_http_rejects_every_nonliteral_loopback(host: str, fixture_project: Path) -> None:
    with pytest.raises(StartupConfigError):
        parse_config(
            [
                "--project-root",
                str(fixture_project),
                "--transport",
                "http",
                "--host",
                host,
                "--port",
                "8123",
            ],
            {},
        )


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_http_accepts_only_literal_loopback_hosts(host: str) -> None:
    assert validate_transport("http", host, 8123) == (host, 8123)


def test_http_transport_validation_rejects_an_unhashable_host_value() -> None:
    with pytest.raises(StartupConfigError, match="HTTP requires literal loopback host and port"):
        validate_transport("http", ["127.0.0.1"], 8123)


@pytest.mark.parametrize("port", [True, False, 0, -1, 65536, "8123", None])
def test_http_rejects_boolean_or_out_of_range_port(port: object) -> None:
    with pytest.raises(StartupConfigError, match="HTTP requires literal loopback host and port"):
        validate_transport("http", "127.0.0.1", port)


def test_empty_selected_http_host_environment_value_is_invalid(fixture_project: Path) -> None:
    with pytest.raises(StartupConfigError, match="ASGS_MCP_HOST must not be empty"):
        parse_config(
            [],
            {
                "ASGS_MCP_PROJECT_ROOT": str(fixture_project),
                "ASGS_MCP_TRANSPORT": "http",
                "ASGS_MCP_HOST": "",
            },
        )


@pytest.mark.parametrize(
    "value",
    ["", "+8123", "-1", " 8123", "8123 ", "8_123", "１２３", "abc", "0", "65536"],
)
def test_invalid_environment_http_port_fails(fixture_project: Path, value: str) -> None:
    with pytest.raises(StartupConfigError):
        parse_config(
            [],
            {
                "ASGS_MCP_PROJECT_ROOT": str(fixture_project),
                "ASGS_MCP_TRANSPORT": "http",
                "ASGS_MCP_PORT": value,
            },
        )


@pytest.mark.parametrize("value", ["+8123", "8_123", "１２３"])
def test_invalid_cli_http_port_requires_ascii_digits(
    fixture_project: Path,
    value: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as caught:
        parse_config(
            [
                "--project-root",
                str(fixture_project),
                "--transport",
                "http",
                "--port",
                value,
            ],
            {},
        )

    captured = capsys.readouterr()
    assert caught.value.code == 2
    assert captured.out == ""
    assert "HTTP port must contain only ASCII base-10 digits" in captured.err


def test_boolean_port_value_is_rejected() -> None:
    with pytest.raises(StartupConfigError, match="base-10 integer"):
        parse_selected_port(True, {})


@pytest.mark.parametrize(
    ("arguments", "environment"),
    [
        (["--host", "127.0.0.1"], {}),
        (["--port", "8123"], {}),
        ([], {"ASGS_MCP_HOST": "127.0.0.1"}),
        ([], {"ASGS_MCP_PORT": "8123"}),
        ([], {"ASGS_MCP_HOST": ""}),
        ([], {"ASGS_MCP_PORT": ""}),
    ],
)
def test_stdio_rejects_any_host_or_port_presence(
    fixture_project: Path, arguments: list[str], environment: dict[str, str]
) -> None:
    with pytest.raises(StartupConfigError, match="stdio"):
        parse_config(["--project-root", str(fixture_project), *arguments], environment)


def test_exact_root_rejects_parent_manifest_discovery(fixture_project: Path) -> None:
    child = fixture_project / "child"
    child.mkdir()

    with pytest.raises(AsgsError) as caught:
        ExactRoot(child).open()

    assert caught.value.code is ErrorCode.INVALID_PROJECT
    assert caught.value.details == {
        "root": str(child.resolve()),
        "operation": "fixed_root",
    }


def test_exact_root_opens_only_the_configured_project(fixture_project: Path) -> None:
    context = ExactRoot(fixture_project).open()

    assert context.root == fixture_project.resolve()


def test_catalog_for_uses_the_configured_catalog_path(
    fixture_project: Path, tmp_path: Path
) -> None:
    catalog_path = tmp_path / "configured" / "workspaces.yaml"
    config = McpConfig(
        project_root=fixture_project.resolve(),
        transport="stdio",
        host=None,
        port=None,
        catalog_path=catalog_path,
        actor="asgs-mcp",
    )

    catalog = catalog_for(config)

    assert isinstance(catalog, WorkspaceCatalog)
    assert catalog._path == catalog_path


def test_cli_agent_type_is_selected_and_marked_declared(fixture_project: Path) -> None:
    config = parse_config(["--project-root", str(fixture_project), "--agent-type", "planner"], {})

    assert config.agent_type == "planner"
    assert config.agent_type_declared is True


def test_environment_agent_type_is_selected_and_marked_declared(fixture_project: Path) -> None:
    config = parse_config(
        [],
        {
            "ASGS_MCP_PROJECT_ROOT": str(fixture_project),
            "ASGS_AGENT_TYPE": "executor",
        },
    )

    assert config.agent_type == "executor"
    assert config.agent_type_declared is True


def test_agent_type_defaults_to_explorer_without_declaration(fixture_project: Path) -> None:
    config = parse_config(["--project-root", str(fixture_project)], {})

    assert config.agent_type == "explorer"
    assert config.agent_type_declared is False


def test_cli_agent_type_wins_over_environment(fixture_project: Path) -> None:
    config = parse_config(
        ["--project-root", str(fixture_project), "--agent-type", "planner"],
        {"ASGS_AGENT_TYPE": "executor"},
    )

    assert config.agent_type == "planner"
    assert config.agent_type_declared is True


@pytest.mark.parametrize("value", ["admin", "explorer ", "plan", "EXPLORER", "explore"])
def test_agent_type_rejects_non_literal_values(fixture_project: Path, value: str) -> None:
    with pytest.raises(StartupConfigError, match="ASGS_AGENT_TYPE must be exactly"):
        parse_config(["--project-root", str(fixture_project), "--agent-type", value], {})
    with pytest.raises(StartupConfigError, match="ASGS_AGENT_TYPE must be exactly"):
        parse_config([], {"ASGS_MCP_PROJECT_ROOT": str(fixture_project), "ASGS_AGENT_TYPE": value})


def test_empty_agent_type_is_invalid(fixture_project: Path) -> None:
    with pytest.raises(StartupConfigError, match="ASGS_AGENT_TYPE must not be empty"):
        parse_config([], {"ASGS_MCP_PROJECT_ROOT": str(fixture_project), "ASGS_AGENT_TYPE": ""})
    with pytest.raises(StartupConfigError, match="ASGS_AGENT_TYPE must not be empty"):
        parse_config(["--project-root", str(fixture_project), "--agent-type", ""], {})
