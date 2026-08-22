"""Project test catalog resolution (Task 1 of the Phase 3A plan).

``resolve_binding`` maps a TestBinding record to the real repository test
files: normalized existing paths vs. ``missing_paths``, an executability
judgment per ``test_method``, and a stable catalog digest that will later
become ``TestEvidence.tested_paths_digest``.  Resolution is strictly read-only.
"""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path
from uuid import uuid4

import pytest

from asgs.errors import AsgsError, ErrorCode
from asgs.execution.catalog import ResolvedBinding, catalog_digest, resolve_binding
from asgs.project import ProjectContext, ProjectManifest
from asgs.records import LoadedRecord, with_record_meta
from asgs.records.canonical import canonical_record_bytes
from asgs.records.path_policy import canonical_record_repo_path
from asgs.schema.registry import load_registry_bytes

_TXN = "mcp-" + "a" * 64


def _registry():
    package = files("asgs.templates.core_registry")
    return load_registry_bytes(
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
        repo_registry_root=".agent-state/registry",
    )


def _loaded(record_type: str, record_id: str, fields: dict[str, object]) -> LoadedRecord:
    registry = _registry()
    data = with_record_meta(
        {"id": record_id, "type": record_type, **fields},
        1,
        _TXN,
        operation="create",
        new_schema_version=f"asgs-record/{record_type}/v1",
    )
    path = canonical_record_repo_path(".agent-state", record_type, record_id, data)
    return LoadedRecord(
        record_id,
        record_type,
        path,
        data,
        canonical_record_bytes(record_type, data, registry),
    )


def _binding(
    record_id: str,
    method: str,
    paths: list[str],
    *,
    test_case_id: str = "moduletestcase.catalog",
    **extra: object,
) -> LoadedRecord:
    return _loaded(
        "TestBinding",
        record_id,
        {
            "test_case_id": test_case_id,
            "test_method": method,
            "paths": paths,
            "supported_platforms": ["windows"],
            "artifact_role": "primary",
            "covers_step_ids": [],
            "produces_evidence_kinds": ["assertion_report"],
            **extra,
        },
    )


def _binding_unvalidated(method: str) -> LoadedRecord:
    """Build a TestBinding without shape validation (defensive path only)."""
    data = with_record_meta(
        {
            "id": "binding.catalog.unknown",
            "type": "TestBinding",
            "test_case_id": "moduletestcase.catalog",
            "test_method": method,
            "paths": ["tests/unit/test_a.py"],
            "supported_platforms": ["windows"],
            "artifact_role": "primary",
            "covers_step_ids": [],
            "produces_evidence_kinds": ["assertion_report"],
        },
        1,
        _TXN,
        operation="create",
        new_schema_version="asgs-record/TestBinding/v1",
    )
    path = canonical_record_repo_path(
        ".agent-state", "TestBinding", "binding.catalog.unknown", data
    )
    return LoadedRecord("binding.catalog.unknown", "TestBinding", path, data, b"")


def _context(root: Path) -> ProjectContext:
    manifest = ProjectManifest(
        schema="asgs-project/v1",
        project_id=uuid4(),
        project_name="catalog-test-project",
        state_root=".agent-state",
        engine_version="1.0.0",
        registry_revision=1,
    )
    return ProjectContext(
        root=root,
        state_root=root / ".agent-state",
        manifest_path=root / ".asgs.yaml",
        manifest=manifest,
    )


def _repo_files(root: Path, *names: str) -> None:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")


class TestPathResolution:
    def test_existing_paths_resolve_missing_paths_are_reported(self, tmp_path: Path) -> None:
        _repo_files(tmp_path, "tests/unit/test_a.py", "tests/unit/test_b.py")
        binding = _binding(
            "binding.catalog.resolve",
            "framework_test",
            ["tests/unit/test_a.py", "tests/unit/test_missing.py"],
            runner_id="pytest",
        )
        resolved = resolve_binding(binding, _context(tmp_path))
        assert resolved.paths == ("tests/unit/test_a.py",)
        assert resolved.missing_paths == ("tests/unit/test_missing.py",)
        assert resolved.binding_id == "binding.catalog.resolve"
        assert resolved.test_case_id == "moduletestcase.catalog"
        assert resolved.test_method == "framework_test"
        assert resolved.runner_id == "pytest"
        assert resolved.evidence_kinds == ("assertion_report",)
        assert resolved.selector is None
        assert resolved.native_test_id is None
        assert resolved.build_command_id is None

    def test_optional_fields_carried_through(self, tmp_path: Path) -> None:
        _repo_files(tmp_path, "scripts/smoke.py")
        binding = _binding(
            "binding.catalog.script",
            "script",
            ["scripts/smoke.py"],
            selector="smoke::main",
            native_test_id="smoke-native",
            build_command_id="python scripts/build.py",
        )
        resolved = resolve_binding(binding, _context(tmp_path))
        assert resolved.paths == ("scripts/smoke.py",)
        assert resolved.missing_paths == ()
        assert resolved.selector == "smoke::main"
        assert resolved.native_test_id == "smoke-native"
        assert resolved.build_command_id == "python scripts/build.py"

    def test_paths_are_normalized_to_canonical_form(self, tmp_path: Path) -> None:
        _repo_files(tmp_path, "tests/café/test_x.py")
        binding = _binding(
            "binding.catalog.normalize",
            "framework_test",
            ["tests/café/test_x.py"],  # decomposed form, not NFC
        )
        resolved = resolve_binding(binding, _context(tmp_path))
        # normalize_path_rule canonicalizes to NFC before existence is checked.
        assert resolved.paths == ("tests/café/test_x.py",)
        assert resolved.missing_paths == ()

    @pytest.mark.parametrize(
        "raw",
        [
            "../escape.py",  # parent traversal
            "a/../b.py",
            "/absolute/path.py",  # absolute POSIX path
            "C:/absolute.py",  # Windows drive
            "tests/con.py",  # Windows device name
            "tests/nul.txt",
            "tests\\backslash.py",  # backslash separator
        ],
    )
    def test_invalid_path_rules_are_rejected(self, tmp_path: Path, raw: str) -> None:
        binding = _binding("binding.catalog.invalid", "framework_test", [raw])
        with pytest.raises(AsgsError) as caught:
            resolve_binding(binding, _context(tmp_path))
        assert caught.value.code is ErrorCode.INVALID_REPO_PATH

    def test_glob_prefix_rule_is_unresolvable_this_slice(self, tmp_path: Path) -> None:
        _repo_files(tmp_path, "tests/unit/test_a.py")
        binding = _binding(
            "binding.catalog.glob",
            "framework_test",
            ["tests/**"],
        )
        resolved = resolve_binding(binding, _context(tmp_path))
        # The built-in resolver does not expand glob rules (the thin catalog
        # adapter contract is a follow-up); the rule cannot map to a real file.
        assert resolved.paths == ()
        assert resolved.missing_paths == ("tests/**",)
        assert resolved.executable is False
        assert resolved.reason == "paths_missing"

    def test_non_test_binding_record_is_rejected(self, tmp_path: Path) -> None:
        plan = _loaded(
            "Plan",
            "plan.catalog.wrongtype",
            {
                "summary": "wrong type",
                "description": "not a test binding",
                "requirement_ids": ["requirement.one"],
                "included_components": [],
                "included_paths": ["src/**"],
                "included_behaviors": [],
                "excluded_components": [],
                "excluded_paths": [],
                "excluded_behaviors": [],
                "execution_status": "not_started",
            },
        )
        with pytest.raises(TypeError):
            resolve_binding(plan, _context(tmp_path))

    def test_resolution_is_pure_read_only(self, tmp_path: Path) -> None:
        _repo_files(tmp_path, "tests/unit/test_a.py", "scripts/smoke.py")
        binding = _binding(
            "binding.catalog.readonly",
            "framework_test",
            ["tests/unit/test_a.py", "tests/unit/test_missing.py"],
        )
        before = sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*"))
        resolve_binding(binding, _context(tmp_path))
        resolve_binding(binding, _context(tmp_path))
        after = sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*"))
        assert after == before


class TestExecutability:
    @pytest.mark.parametrize("method", ["script", "framework_test", "binary"])
    def test_auto_executable_methods_with_existing_paths(self, tmp_path: Path, method: str) -> None:
        _repo_files(tmp_path, "tests/unit/test_a.py")
        binding = _binding("binding.catalog.exe", method, ["tests/unit/test_a.py"])
        resolved = resolve_binding(binding, _context(tmp_path))
        assert resolved.executable is True
        assert resolved.reason is None

    @pytest.mark.parametrize("method", ["manual", "hybrid"])
    def test_manual_and_hybrid_are_not_auto_executable(self, tmp_path: Path, method: str) -> None:
        _repo_files(tmp_path, "tests/unit/test_a.py")
        binding = _binding("binding.catalog.manual", method, ["tests/unit/test_a.py"])
        resolved = resolve_binding(binding, _context(tmp_path))
        assert resolved.executable is False
        assert resolved.reason == "manual_only"

    def test_missing_path_means_not_executable(self, tmp_path: Path) -> None:
        binding = _binding(
            "binding.catalog.missing",
            "framework_test",
            ["tests/unit/test_a.py"],
        )
        resolved = resolve_binding(binding, _context(tmp_path))
        assert resolved.executable is False
        assert resolved.reason == "paths_missing"

    def test_empty_paths_means_not_executable(self, tmp_path: Path) -> None:
        binding = _binding("binding.catalog.nopaths", "script", [])
        resolved = resolve_binding(binding, _context(tmp_path))
        assert resolved.executable is False
        assert resolved.reason == "paths_missing"

    def test_partial_missing_paths_means_not_executable(self, tmp_path: Path) -> None:
        _repo_files(tmp_path, "tests/unit/test_a.py")
        binding = _binding(
            "binding.catalog.partial",
            "framework_test",
            ["tests/unit/test_a.py", "tests/unit/test_gone.py"],
        )
        resolved = resolve_binding(binding, _context(tmp_path))
        assert resolved.executable is False
        assert resolved.reason == "paths_missing"

    def test_unknown_test_method_is_not_executable(self, tmp_path: Path) -> None:
        _repo_files(tmp_path, "tests/unit/test_a.py")
        resolved = resolve_binding(_binding_unvalidated("mystery"), _context(tmp_path))
        assert resolved.executable is False
        assert resolved.reason == "unknown_test_method"


class TestCatalogDigest:
    def _resolved(self, tmp_path: Path, paths: list[str], **extra: object) -> ResolvedBinding:
        _repo_files(tmp_path, *paths)
        binding = _binding(
            "binding.catalog.digest",
            "framework_test",
            paths,
            **extra,
        )
        return resolve_binding(binding, _context(tmp_path))

    def test_digest_is_stable_across_resolutions(self, tmp_path: Path) -> None:
        resolved = self._resolved(tmp_path, ["tests/unit/test_a.py"])
        assert catalog_digest(resolved) == catalog_digest(
            resolve_binding(
                _binding("binding.catalog.digest", "framework_test", ["tests/unit/test_a.py"]),
                _context(tmp_path),
            )
        )

    def test_digest_is_a_semantic_hash(self, tmp_path: Path) -> None:
        resolved = self._resolved(tmp_path, ["tests/unit/test_a.py"])
        digest = catalog_digest(resolved)
        assert digest.startswith("sha256:")
        assert len(digest) == len("sha256:") + 64

    def test_digest_changes_when_paths_change(self, tmp_path: Path) -> None:
        first = self._resolved(tmp_path, ["tests/unit/test_a.py"])
        second = self._resolved(tmp_path, ["tests/unit/test_b.py"])
        assert catalog_digest(first) != catalog_digest(second)

    def test_digest_changes_when_selector_changes(self, tmp_path: Path) -> None:
        without = self._resolved(tmp_path, ["tests/unit/test_a.py"])
        with_selector = self._resolved(tmp_path, ["tests/unit/test_a.py"], selector="test_x")
        assert catalog_digest(without) != catalog_digest(with_selector)

    def test_digest_changes_when_binding_changes(self, tmp_path: Path) -> None:
        first = self._resolved(tmp_path, ["tests/unit/test_a.py"])
        other = self._resolved(
            tmp_path,
            ["tests/unit/test_a.py"],
            native_test_id="other-native",
        )
        assert catalog_digest(first) != catalog_digest(other)

    def test_digest_sorts_resolved_paths(self, tmp_path: Path) -> None:
        ordered = self._resolved(tmp_path, ["tests/unit/test_b.py", "tests/unit/test_a.py"])
        reversed_order = self._resolved(tmp_path, ["tests/unit/test_a.py", "tests/unit/test_b.py"])
        assert catalog_digest(ordered) == catalog_digest(reversed_order)

    def test_digest_covers_only_resolved_paths(self, tmp_path: Path) -> None:
        _repo_files(tmp_path, "tests/unit/test_a.py")
        resolved_only = resolve_binding(
            _binding(
                "binding.catalog.digest",
                "framework_test",
                ["tests/unit/test_a.py"],
            ),
            _context(tmp_path),
        )
        with_missing = resolve_binding(
            _binding(
                "binding.catalog.digest",
                "framework_test",
                ["tests/unit/test_a.py", "tests/unit/test_gone.py"],
            ),
            _context(tmp_path),
        )
        assert with_missing.missing_paths == ("tests/unit/test_gone.py",)
        assert catalog_digest(resolved_only) == catalog_digest(with_missing)
