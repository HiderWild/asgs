"""``asgs init`` bootstrap contracts (layout PRD §8.1/§11, onboarding §5.4)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from importlib.resources import files
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]
from typer.testing import CliRunner

import asgs.commands.init as init_module
from asgs.cli import app
from asgs.commands.init import init_project
from asgs.errors import AsgsError, ErrorCode
from asgs.instructions import ASGS_INSTRUCTIONS_VERSION, CONTROLLED_FILENAME
from asgs.project import load_project_context
from asgs.schema.registry import load_registry, load_registry_bytes


def _git(root: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=root,
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="strict",
        text=True,
    )
    return completed.stdout


def _init_git_repo(root: Path) -> None:
    root.mkdir(parents=True)
    _git(root, "init")
    _git(root, "config", "user.email", "tests@example.invalid")
    _git(root, "config", "user.name", "ASGS tests")


def _file_digests(root: Path) -> dict[str, str]:
    digests: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if ".git" in path.parts or not path.is_file():
            continue
        digests[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digests


def _load_template_registry() -> object:
    package = files("asgs.templates.core_registry")
    return load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root="template",
    )


def _no_residue(root: Path) -> None:
    """Assert a failed init left the repository completely untouched."""
    assert not (root / ".asgs").exists()
    assert not (root / "AGENTS.md").exists()
    assert not (root / ".gitignore").exists()
    assert not (root / "docs").exists()
    assert list(root.glob(f"{init_module._STAGING_PREFIX}*")) == []


def test_init_creates_expected_managed_layout(tmp_path: Path) -> None:
    """Acceptance 1 + 8: init generates config, registry, skeleton, injection."""
    root = tmp_path / "repo"
    root.mkdir()

    summary = init_project(root)

    assert ".asgs/config.yaml" in summary.created
    assert "AGENTS.md" in summary.created
    assert ".gitignore" in summary.created

    config = yaml.safe_load((root / ".asgs" / "config.yaml").read_text(encoding="utf-8"))
    assert config["schema"] == "asgs-project/v1"
    assert config["state_root"] == ".asgs"
    assert config["engine_version"] == "0.2.0"
    assert config["registry_revision"] == 2

    registry_files = sorted(path.name for path in (root / ".asgs" / "registry").iterdir())
    assert registry_files == ["field-types.yaml", "fields.yaml"]

    template_registry = _load_template_registry()
    record_dirs = sorted(path.name for path in (root / ".asgs" / "records").iterdir())
    assert record_dirs == sorted(template_registry.record_types)
    for record_dir in (root / ".asgs" / "records").iterdir():
        assert (record_dir / ".gitkeep").is_file()

    assert (root / ".asgs" / "feedback" / "fallback" / ".gitkeep").is_file()
    assert (root / ".asgs" / CONTROLLED_FILENAME).is_file()
    assert (root / "docs" / "feedback").is_dir()

    top_level = {path.name for path in root.iterdir()}
    assert top_level == {".asgs", ".gitignore", "AGENTS.md", "docs"}


def test_init_manifest_first_line_points_at_controlled_md(tmp_path: Path) -> None:
    """Acceptance 2 + 10: pointer comment, state_root, and project discovery."""
    root = tmp_path / "repo"
    root.mkdir()

    init_project(root)

    lines = (root / ".asgs" / "config.yaml").read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("#")
    assert CONTROLLED_FILENAME in lines[0]

    context = load_project_context(root)
    assert context.root == root.resolve()
    assert context.state_root == (root / ".asgs").resolve()
    assert context.manifest_path == (root / ".asgs" / "config.yaml").resolve()

    registry = load_registry(context)
    assert "Plan" in registry.record_types
    assert "Task" in registry.record_types


def test_init_index_block_preserves_outer_content(tmp_path: Path) -> None:
    """The root AGENTS.md block is appended/replaced idempotently (PRD 4.1)."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "AGENTS.md").write_text(
        "# My repo\n\nSome instructions.\n",
        encoding="utf-8",
        newline="",
    )

    init_project(root)

    content = (root / "AGENTS.md").read_text(encoding="utf-8")
    assert content.startswith("# My repo\n\nSome instructions.\n")
    assert "<!-- asgs:begin" in content
    assert ASGS_INSTRUCTIONS_VERSION in content
    assert "<!-- asgs:end -->" in content
    assert content.count("asgs:begin") == 1

    before = (root / "AGENTS.md").read_bytes()
    init_project(root)
    assert (root / "AGENTS.md").read_bytes() == before

    bumped = content.replace(ASGS_INSTRUCTIONS_VERSION, "asgs-instructions/v9")
    (root / "AGENTS.md").write_text(bumped, encoding="utf-8")
    init_project(root)
    refreshed = (root / "AGENTS.md").read_text(encoding="utf-8")
    assert ASGS_INSTRUCTIONS_VERSION in refreshed
    assert refreshed.startswith("# My repo\n\nSome instructions.\n")
    assert refreshed.count("asgs:begin") == 1


def test_init_gitignore_keeps_runtime_files_untracked(tmp_path: Path) -> None:
    """Acceptance 4: runtime classes never enter ``git status`` (PRD §6.2)."""
    root = tmp_path / "repo"
    _init_git_repo(root)

    init_project(root)
    _git(root, "add", ".")
    _git(root, "commit", "-m", "init")

    runtime_files = (
        Path(".asgs/runtime.yaml"),
        Path(".asgs/local/instances/one.yaml"),
        Path(".asgs/artifacts/report.json"),
        Path(".asgs/tmp/transactions/txn.yaml"),
    )
    for relative in runtime_files:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("runtime\n", encoding="utf-8", newline="")

    assert _git(root, "status", "--porcelain") == ""


def test_upsert_gitignore_preserves_unclosed_section_trailing_rules() -> None:
    """Deviation #2: an unclosed begin marker never claims the file tail."""
    content = (
        "# ---- ASGS 产物：提交的声明 ----\n"
        ".asgs/runtime.yaml\n"
        "\n"
        ".runtime.yaml\n"
        ".agent-state/local/\n"
        ".superpowers/\n"
    )

    result = init_module.upsert_gitignore_section(content)

    assert init_module._GITIGNORE_SECTION_BEGIN in result
    assert init_module._GITIGNORE_SECTION_CLOSE in result
    for rule in (".runtime.yaml", ".agent-state/local/", ".superpowers/"):
        assert rule in result
    assert init_module.upsert_gitignore_section(result) == result


def test_upsert_gitignore_replaces_only_the_paired_section() -> None:
    """A paired begin/close run is replaced in place; outer lines survive."""
    content = (
        "# custom top\n"
        ".env\n"
        "\n"
        "# ---- ASGS 产物：提交的声明 ----\n"
        "STALE\n"
        "# ---- /ASGS 产物 ----\n"
        "\n"
        "# custom tail\n"
        ".log/\n"
    )

    result = init_module.upsert_gitignore_section(content)

    assert result.startswith("# custom top\n.env\n\n")
    assert result.endswith("\n# custom tail\n.log/\n")
    assert "STALE" not in result
    assert init_module._GITIGNORE_SECTION_CLOSE in result
    assert init_module.upsert_gitignore_section(result) == result


def test_init_gitignore_preserves_rules_after_unclosed_section(tmp_path: Path) -> None:
    """Deviation #2: init keeps custom rules written after an unclosed block."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".gitignore").write_text(
        "# ---- ASGS 产物：提交的声明 ----\n"
        ".asgs/runtime.yaml\n"
        "\n"
        ".runtime.yaml\n"
        ".agent-state/local/\n"
        ".superpowers/\n",
        encoding="utf-8",
    )

    init_project(root)

    content = (root / ".gitignore").read_text(encoding="utf-8")
    for rule in (".runtime.yaml", ".agent-state/local/", ".superpowers/"):
        assert rule in content
    assert init_module._GITIGNORE_SECTION_BEGIN in content
    assert init_module._GITIGNORE_SECTION_CLOSE in content

    before = (root / ".gitignore").read_bytes()
    init_project(root)
    assert (root / ".gitignore").read_bytes() == before


def test_init_creates_docs_feedback_gitkeep(tmp_path: Path) -> None:
    """Deviation #3: the empty generated dir ships a git-trackable .gitkeep."""
    root = tmp_path / "repo"
    root.mkdir()

    init_project(root)

    assert (root / "docs" / "feedback" / ".gitkeep").is_file()


def test_init_rerun_adds_gitkeep_to_empty_docs_feedback(tmp_path: Path) -> None:
    """A refresh fills in the .gitkeep an earlier init left out."""
    root = tmp_path / "repo"
    root.mkdir()

    init_project(root)
    (root / "docs" / "feedback" / ".gitkeep").unlink()
    summary = init_project(root)

    assert (root / "docs" / "feedback" / ".gitkeep").is_file()
    assert "docs/feedback" in summary.created


def test_init_rerun_is_idempotent(tmp_path: Path) -> None:
    """Re-running init changes nothing when the generator version is stable."""
    root = tmp_path / "repo"
    root.mkdir()

    init_project(root)
    first = _file_digests(root)
    summary = init_project(root)
    second = _file_digests(root)

    assert first == second
    assert summary.created == ()
    for path in (
        ".asgs/config.yaml",
        f".asgs/{CONTROLLED_FILENAME}",
        "AGENTS.md",
        ".gitignore",
        "docs/feedback",
    ):
        assert path in summary.unchanged


def test_init_rerun_preserves_project_identity(tmp_path: Path) -> None:
    """Re-running keeps the manifest's project_id/name untouched."""
    root = tmp_path / "repo"
    root.mkdir()

    init_project(root)
    first = (root / ".asgs" / "config.yaml").read_text(encoding="utf-8")
    init_project(root)

    assert (root / ".asgs" / "config.yaml").read_text(encoding="utf-8") == first


def test_init_failure_mid_staging_leaves_no_residue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A5: a failure while staging the tree leaves the repository untouched."""
    root = tmp_path / "repo"
    root.mkdir()
    original_write_text = init_module._write_text

    def failing_write(path: Path, content: str) -> None:
        if path.name == CONTROLLED_FILENAME:
            raise OSError("injected staging failure")
        original_write_text(path, content)

    monkeypatch.setattr(init_module, "_write_text", failing_write)

    with pytest.raises(OSError):
        init_project(root)

    _no_residue(root)


def test_init_apply_rollback_removes_moved_asgs_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A5: a mid-apply failure rolls the already-moved tree back out."""
    root = tmp_path / "repo"
    root.mkdir()
    original_replace = os.replace
    calls = {"count": 0}

    def failing_replace(src: Path, dst: Path) -> None:
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("injected apply failure")
        original_replace(src, dst)

    monkeypatch.setattr(os, "replace", failing_replace)

    with pytest.raises(OSError):
        init_project(root)

    _no_residue(root)


@pytest.mark.parametrize(
    ("marker", "expected_detected"),
    [
        (".asgs.yaml", [".asgs.yaml"]),
        (".agent-state", [".agent-state/"]),
    ],
)
def test_init_refuses_legacy_layout_with_guidance(
    tmp_path: Path, marker: str, expected_detected: list[str]
) -> None:
    """D2: legacy layouts are refused with migration guidance, not migrated."""
    root = tmp_path / "repo"
    root.mkdir()
    if marker == ".asgs.yaml":
        (root / ".asgs.yaml").write_text("schema: asgs-project/v1\n", encoding="utf-8")
    else:
        (root / ".agent-state").mkdir()

    with pytest.raises(AsgsError) as caught:
        init_project(root)

    assert caught.value.code is ErrorCode.INVALID_PROJECT_STRUCTURE
    assert caught.value.details["detected"] == expected_detected
    assert "8.2" in caught.value.details["guidance"]
    _no_residue(root)


def test_init_controlled_md_carries_registry_entity_map(tmp_path: Path) -> None:
    """Same-source contract: CONTROLLED.md renders the registry semantics."""
    root = tmp_path / "repo"
    root.mkdir()

    init_project(root)

    controlled = (root / ".asgs" / CONTROLLED_FILENAME).read_text(encoding="utf-8")
    assert "## Entities" in controlled
    for entity in ("Plan", "Task", "ModuleTestCase", "UserJourneyTestCase"):
        assert f"### {entity}" in controlled
    assert ASGS_INSTRUCTIONS_VERSION in controlled


def test_init_custom_project_name_and_index_file(tmp_path: Path) -> None:
    """``--name`` and ``--index-file`` customize identity and block carrier."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "CLAUDE.md").write_text("# Existing\n", encoding="utf-8", newline="")

    summary = init_project(root, project_name="My Project", index_file="CLAUDE.md")

    assert summary.project_name == "My Project"
    assert not (root / "AGENTS.md").exists()
    claude = (root / "CLAUDE.md").read_text(encoding="utf-8")
    assert "<!-- asgs:begin" in claude
    config = yaml.safe_load((root / ".asgs" / "config.yaml").read_text(encoding="utf-8"))
    assert config["project_name"] == "My Project"


def test_init_cli_json_report(tmp_path: Path) -> None:
    """A8: the CLI emits a machine-readable injection report under ``--json``."""
    root = tmp_path / "repo"
    root.mkdir()

    result = CliRunner().invoke(
        app, ["--project-root", str(root), "init", "--json"], catch_exceptions=False
    )

    assert result.exit_code == 0
    payload = json.loads(result.stdout_bytes.decode("utf-8"))
    assert payload["action"] == "init"
    assert payload["index_file"] == "AGENTS.md"
    assert ".asgs/config.yaml" in payload["created"]
    assert payload["next_steps"]


def test_init_cli_json_reports_legacy_error(tmp_path: Path) -> None:
    """Legacy refusal is structured under ``--json``."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".asgs.yaml").write_text("schema: asgs-project/v1\n", encoding="utf-8")

    result = CliRunner().invoke(
        app, ["--project-root", str(root), "init", "--json"], catch_exceptions=False
    )

    assert result.exit_code == 2
    payload = json.loads(result.stdout_bytes.decode("utf-8"))
    assert payload["error"] == "INVALID_PROJECT_STRUCTURE"
    assert payload["details"]["detected"] == [".asgs.yaml"]
