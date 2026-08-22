"""Public package contract for the initial read-only foundation."""

import io
import importlib
import importlib.metadata
from importlib.resources import files
from pathlib import Path

import asgs
import asgs.cli as cli
import asgs.errors as errors
import asgs.platform as platform
import asgs.versioning as versioning
from asgs.cli import app
from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext, ProjectManifest
from asgs.report_output import validate_report_output, write_report_bytes
import pytest
from typer.testing import CliRunner


def test_package_exposes_the_published_version() -> None:
    """Package, installed metadata, and the release source agree on version 0.2.0."""
    assert asgs.__version__ == "0.2.0"
    assert asgs.__version__ == importlib.metadata.version("asgs")


def test_package_exposes_the_core_registry_resource_package() -> None:
    """The static Registry template is a package resource, not a source-tree convention."""
    registry = files("asgs.templates.core_registry")

    assert (registry / "field-types.yaml").is_file()
    assert (registry / "fields.yaml").is_file()


def test_importing_package_does_not_require_distribution_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Package import remains usable when installed distribution metadata is absent."""

    def missing_distribution(_distribution: str) -> str:
        raise importlib.metadata.PackageNotFoundError

    monkeypatch.setattr(versioning.metadata, "version", missing_distribution)

    reloaded = importlib.reload(asgs)

    assert reloaded.__version__ == "0.2.0"


def test_version_option_reports_the_package_version() -> None:
    """The CLI version flag is stable for scripts and humans."""
    result = CliRunner().invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.stdout == "asgs 0.2.0\n"


def test_write_json_bytes_normalizes_trailing_line_endings_for_buffer_output(monkeypatch) -> None:
    """Buffered JSON output has precisely one LF regardless of its input line ending."""
    buffer = io.BytesIO()

    class BufferedStdout:
        def __init__(self) -> None:
            self.buffer = buffer

    monkeypatch.setattr(platform.sys, "stdout", BufferedStdout())

    platform.write_json_bytes(b"{}\n\n")
    assert buffer.getvalue() == b"{}\n"


def test_write_json_bytes_normalizes_crlf_for_text_fallback(monkeypatch) -> None:
    """Text-only standard output still flushes normalized UTF-8 JSON."""
    stream = io.StringIO()
    monkeypatch.setattr(platform.sys, "stdout", stream)

    platform.write_json_bytes(b"{}\r\n")
    assert stream.getvalue() == "{}\n"


def test_importing_cli_does_not_reconfigure_the_host_streams(monkeypatch) -> None:
    """Library import leaves an embedding process's standard streams untouched."""
    calls: list[dict[str, str]] = []

    class TrackingStream:
        def reconfigure(self, **kwargs: str) -> None:
            calls.append(kwargs)

    stream = TrackingStream()
    monkeypatch.setattr(platform.sys, "stdout", stream)
    monkeypatch.setattr(platform.sys, "stderr", stream)

    importlib.reload(cli)

    assert calls == []


@pytest.mark.parametrize("failure", [ValueError, OSError, io.UnsupportedOperation])
def test_configure_human_stdio_continues_after_one_unsupported_stream(monkeypatch, failure) -> None:
    """One unusable stream does not prevent best-effort configuration of the other."""
    attempts: list[dict[str, str]] = []

    class FailingStream:
        def reconfigure(self, **kwargs: str) -> None:
            raise failure("stream is unavailable")

    class TrackingStream:
        def reconfigure(self, **kwargs: str) -> None:
            attempts.append(kwargs)

    monkeypatch.setattr(platform.sys, "stdout", FailingStream())
    monkeypatch.setattr(platform.sys, "stderr", TrackingStream())

    platform.configure_human_stdio()

    assert attempts == [{"errors": "backslashreplace"}]


def test_main_configures_stdio_at_the_cli_process_boundary(monkeypatch) -> None:
    """The executable entry point, rather than import, integrates with host streams."""
    calls: list[str] = []
    monkeypatch.setattr(cli, "configure_human_stdio", lambda: calls.append("stdio"))
    monkeypatch.setattr(cli, "app", lambda: calls.append("app"))

    cli.main()

    assert calls == ["stdio", "app"]


def test_str_enum_compatibility_uses_member_values_for_string_conversion() -> None:
    """The Python 3.10 fallback preserves native StrEnum's string contract."""

    class LegacyCode(errors._StrEnumCompat):
        VALUE = "legacy-value"

    assert str(LegacyCode.VALUE) == "legacy-value"
    assert f"{LegacyCode.VALUE}" == "legacy-value"


def test_package_exposes_the_architecture_asset_modules() -> None:
    """The isolated architecture asset API is importable from the package root."""
    import asgs.architecture as architecture

    assert architecture.GUIDE_SCHEMA == "asgs-architecture-guide/v1"
    assert architecture.LINKS_SCHEMA == "asgs-architecture-links/v1"
    exported = {
        "GIT_SUBJECT_KINDS",
        "GUIDE_SCHEMA",
        "LINKS_SCHEMA",
        "ArchitectureAssetError",
        "ArchitectureAssetLoadError",
        "ArchitectureAttachment",
        "ArchitectureCodeLocation",
        "ArchitectureCoverage",
        "ArchitectureGuide",
        "ArchitectureGuideSummary",
        "ArchitectureLinkSet",
        "ArchitectureMaterial",
        "ArchitectureRelation",
        "ArchitectureSection",
        "ArchitectureSubject",
        "CommittedArchitectureAssetLoader",
        "CommittedArchitectureSnapshot",
        "CommittedGuide",
        "CommittedLinkSet",
        "UnresolvableSourceCommitError",
        "archive_dir_path",
        "archive_file_path",
        "archive_guide",
        "architecture_archive_repo_path",
        "architecture_guide_repo_path",
        "architecture_link_repo_path",
        "atomic_write_asset",
        "create_guide",
        "dump_architecture_guide",
        "dump_architecture_links",
        "get_guide",
        "get_links",
        "get_todo_links",
        "guide_dir_path",
        "guide_file_path",
        "id_collision_key",
        "link_material",
        "links_file_path",
        "list_guides",
        "load_architecture_guide_bytes",
        "load_architecture_links_bytes",
        "replace_guide",
        "replace_links",
        "replace_todo_links",
        "unlink_material",
        "update_section",
        "verify_source_commit",
    }
    assert set(architecture.__all__) == exported
    for name in exported:
        assert hasattr(architecture, name), name


def test_architecture_codec_does_not_import_core_write_services() -> None:
    """The asset codec stays isolated from Registry, RecordSet and command services."""
    import sys

    # The package init imports the service layer, so snapshot after it and
    # re-execute the codec module: the codec itself must pull in nothing new.
    import asgs.architecture  # noqa: F401
    import asgs.architecture.codec as codec_module

    before = set(sys.modules)

    # Reload re-executes the module body in place, giving every class in it a
    # fresh identity. Restore the original module dict afterwards, so tests
    # that catch ArchitectureAssetError by the class bound at collection time
    # keep matching the original class after this test runs.
    codec_state = dict(codec_module.__dict__)
    try:
        importlib.reload(codec_module)
    finally:
        codec_module.__dict__.clear()
        codec_module.__dict__.update(codec_state)

    newly_loaded = set(sys.modules) - before
    assert not newly_loaded & {
        "asgs.records",
        "asgs.records.loader",
        "asgs.schema",
        "asgs.schema.registry",
        "asgs.schema.models",
        "asgs.commands",
        "asgs.commands.service",
        "asgs.transactions",
        "asgs.application",
    }


def _report_context(tmp_path: Path) -> ProjectContext:
    root = tmp_path / "project"
    root.mkdir()
    manifest = ProjectManifest.model_validate(
        {
            "schema": "asgs-project/v1",
            "project_id": "3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517",
            "project_name": "report-output-contract",
            "state_root": ".agent-state",
            "engine_version": "0.2.0",
            "registry_revision": 2,
        }
    )
    return ProjectContext(root, root / ".agent-state", root / ".asgs.yaml", manifest)


def test_report_output_rejects_the_assets_directory(tmp_path: Path) -> None:
    """Report output must never write into the ASGS-owned assets tree."""
    context = _report_context(tmp_path)
    assets_target = context.state_root / "assets" / "architecture" / "architecture.main.yaml"

    with pytest.raises(AsgsError) as caught:
        validate_report_output(context, assets_target)
    assert caught.value.code is ErrorCode.INVALID_REPO_PATH

    with pytest.raises(AsgsError):
        write_report_bytes(context, assets_target, b"{}")
    assert not assets_target.exists()

    report = context.state_root / "reports" / "audit.json"
    write_report_bytes(context, report, b"{}\n")
    assert report.read_bytes() == b"{}\n"
