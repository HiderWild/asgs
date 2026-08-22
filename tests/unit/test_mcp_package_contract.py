"""Package-level contract for the MCP server entry point."""

from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 test environments use the dev extra's parser.
    import tomli as tomllib


def test_mcp_dependency_and_entry_point_are_exact() -> None:
    """The MCP server is a normal exact dependency with a stable command."""
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))

    assert "mcp==1.28.1" in project["project"]["dependencies"]
    assert project["project"]["scripts"]["asgs"] == "asgs.cli:main"
    assert project["project"]["scripts"]["asgs-mcp"] == "asgs.mcp.server:main"
    assert "mcp" not in project["project"].get("optional-dependencies", {})
