"""Bootstrap a repository into the ASGS managed layout (``asgs init``).

Implements the initialization injection mechanism (layout PRD §9.2-A,
onboarding protocol PRD §5.4). ``asgs init`` generates, in one atomic
operation:

* the committed ``.asgs/`` product tree (``config.yaml``, registry copy,
  records/feedback skeleton, ``CONTROLLED.md``),
* the idempotent root ``AGENTS.md`` index block (PRD §4.1),
* the ``.gitignore`` ASGS ignore section (layout PRD §6.2),
* the ``docs/feedback/`` fallback directory (onboarding PRD §12).

Fresh initializations stage every artifact in a sibling temporary directory
and only then move the tree into place, so a failure at any step leaves the
repository untouched (A5: an index block pointing at a missing
``CONTROLLED.md`` is the half-injection failure mode this prevents). Re-runs
refresh generated artifacts in place and preserve project identity plus any
registry customization. Legacy layouts (``.asgs.yaml`` / ``.agent-state/``)
are detected and steered to the layout PRD §8.2 migration instead of being
auto-migrated (D2).
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml  # type: ignore[import-untyped]
from pydantic import BaseModel, ConfigDict, Field, StrictStr

from asgs import __version__
from asgs.errors import AsgsError, ErrorCode
from asgs.instructions import (
    CONTROLLED_FILENAME,
    EntitySemantics,
    render_controlled_md,
    render_index_block,
    replace_index_block,
)
from asgs.project import parse_project_manifest_bytes
from asgs.schema.models import Registry
from asgs.schema.registry import load_registry_bytes

__all__ = [
    "InitResult",
    "InitSummary",
    "init_project",
    "render_init_summary",
    "upsert_gitignore_section",
]

_CONFIG_POINTER_LINE = "# Governed state pointer: see .asgs/CONTROLLED.md."
_LEGACY_MANIFEST_NAME = ".asgs.yaml"
_LEGACY_STATE_DIR = ".agent-state"
_GITKEEP = ".gitkeep"
_DOCS_FEEDBACK_DIR = "docs/feedback"
_STAGING_PREFIX = ".asgs-init-"

_GITIGNORE_SECTION_BEGIN = "# ---- ASGS 产物：提交的声明 ----"
_GITIGNORE_SECTION_CLOSE = "# ---- /ASGS 产物 ----"
# Layout PRD §6.2: the ignore section written to every managed repo. The
# closing marker bounds the block so re-runs can replace it in place.
_GITIGNORE_ASGS_SECTION = """\
# ---- ASGS 产物：提交的声明 ----
# （records/registry/feedback 与 config.yaml 默认入库，无需规则）

# ---- ASGS 产物：运行时（忽略） ----
.asgs/runtime.yaml
.asgs/local/
.asgs/artifacts/
.asgs/tmp/

# ---- 旧布局（迁移后废弃） ----
.asgs.yaml
.agent-state/
# ---- /ASGS 产物 ----
"""

_NEXT_STEPS = (
    "Inspect governed state: `asgs status`.",
    "Attach this checkout: `asgs workspace attach`.",
    "Write records through the `asgs_record_create` MCP tool (or the `asgs` CLI).",
    "Declare a retrieval baseline in `.asgs/config.yaml` to render the full code-retrieval protocol.",
)


class InitResult(BaseModel):
    """Machine-readable report returned by ``asgs init --json``."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    action: StrictStr = "init"
    project_id: UUID
    project_name: StrictStr = Field(min_length=1)
    index_file: StrictStr = Field(min_length=1)
    created: tuple[StrictStr, ...] = ()
    unchanged: tuple[StrictStr, ...] = ()
    legacy_detected: tuple[StrictStr, ...] = ()
    next_steps: tuple[StrictStr, ...] = ()

    @classmethod
    def from_summary(cls, summary: InitSummary) -> InitResult:
        return cls(
            project_id=summary.project_id,
            project_name=summary.project_name,
            index_file=summary.index_file,
            created=tuple(summary.created),
            unchanged=tuple(summary.unchanged),
            legacy_detected=tuple(summary.legacy_detected),
            next_steps=tuple(summary.next_steps),
        )


@dataclass(frozen=True)
class InitSummary:
    """Human-readable outcome of one ``asgs init`` invocation."""

    project_id: UUID
    project_name: str
    index_file: str
    created: tuple[str, ...]
    unchanged: tuple[str, ...]
    next_steps: tuple[str, ...]
    legacy_detected: tuple[str, ...] = ()


def _invalid_structure(message: str, *, path: str | Path) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_PROJECT_STRUCTURE,
        message,
        details={"path": str(path)},
    )


def _invalid_repo(message: str, *, details: dict[str, Any] | None = None) -> AsgsError:
    return AsgsError(ErrorCode.INVALID_REPO_PATH, message, details=details)


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="")


def _read_existing(path: Path) -> str:
    """Read a possibly-missing text file as an empty string."""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError):
        raise _invalid_repo(
            "Unable to read an existing repository file.",
            details={"path": str(path)},
        ) from None


def _detect_legacy(root: Path) -> tuple[str, ...]:
    """Return the legacy layout markers present at ``root`` (D2)."""
    detected: list[str] = []
    if (root / _LEGACY_MANIFEST_NAME).exists():
        detected.append(_LEGACY_MANIFEST_NAME)
    if (root / _LEGACY_STATE_DIR).exists():
        detected.append(f"{_LEGACY_STATE_DIR}/")
    return tuple(detected)


def _legacy_layout_error(root: Path, detected: tuple[str, ...]) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_PROJECT_STRUCTURE,
        "Legacy ASGS layout detected; manual migration required.",
        details={
            "root": str(root),
            "detected": list(detected),
            "guidance": (
                "Follow the staged migration in the artifact-layout PRD "
                "section 8.2 (`docs/prd-2026-08-17-asgs-artifact-layout.md`); "
                "`asgs init` does not auto-migrate."
            ),
        },
    )


def _registry_bytes_from_template() -> tuple[bytes, bytes]:
    """Return the packaged default Registry v2 blobs (field-types, fields)."""
    package = files("asgs.templates.core_registry")
    return (
        package.joinpath("field-types.yaml").read_bytes(),
        package.joinpath("fields.yaml").read_bytes(),
    )


def _load_registry_dir(registry_dir: Path) -> Registry:
    """Load and validate one registry directory, raising the stable error."""
    try:
        field_types_bytes = (registry_dir / "field-types.yaml").read_bytes()
        fields_bytes = (registry_dir / "fields.yaml").read_bytes()
    except (OSError, UnicodeError):
        raise _invalid_structure(
            "ASGS registry is missing or unreadable.",
            path=registry_dir,
        ) from None
    return load_registry_bytes(
        field_types_bytes,
        fields_bytes,
        repo_registry_root=str(registry_dir),
    )


def _entity_semantics(registry: Registry) -> tuple[EntitySemantics, ...]:
    """Project the registry's declared semantic fields onto the renderer."""
    entities: list[EntitySemantics] = []
    for name, record_type in registry.record_types.items():
        if any(
            value is not None
            for value in (record_type.purpose, record_type.when_to_create, record_type.lifecycle)
        ):
            entities.append(
                EntitySemantics(
                    name=name,
                    purpose=record_type.purpose,
                    when_to_create=record_type.when_to_create,
                    lifecycle=record_type.lifecycle,
                )
            )
    return tuple(entities)


def _render_manifest(project_id: UUID, project_name: str) -> str:
    """Render ``.asgs/config.yaml`` with the first-line CONTROLLED.md pointer."""
    manifest = {
        "schema": "asgs-project/v1",
        "project_id": str(project_id),
        "project_name": project_name,
        "state_root": ".asgs",
        "engine_version": __version__,
        "registry_revision": 2,
    }
    body: str = yaml.safe_dump(
        manifest,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
    )
    return _CONFIG_POINTER_LINE + "\n" + body


def upsert_gitignore_section(
    content: str,
    section: str = _GITIGNORE_ASGS_SECTION,
) -> str:
    """Insert or refresh the ASGS ignore section (idempotent, marker-based).

    Content outside the section markers is never touched. A missing section is
    appended; a present section is replaced in place; an identical section is
    returned unchanged (layout PRD §6.2).

    Only a *paired* begin/close marker run is treated as the owned section. A
    stray begin marker with no close marker is never taken to cover the rest of
    the file (that would swallow any custom rules written after the unclosed
    marker); instead a complete section is appended after it and the existing
    lines are left exactly as they are.
    """
    start = _gitignore_section_start(content)
    if start is None:
        if not content.strip():
            return section
        return content.rstrip("\n") + "\n\n" + section
    end = _gitignore_section_end(content, start)
    if content[start:end] == section:
        return content
    return content[:start] + section + content[end:]


def _gitignore_section_start(content: str) -> int | None:
    """Return the start of the owned ASGS section, or ``None`` when absent.

    The owned section is the last begin marker that has a close marker
    somewhere after it. A begin marker with no close marker (an interrupted
    edit, or a section that was never closed) is left untouched: it never
    claims the content up to EOF, so rules written after it are preserved.
    """
    candidate: int | None = None
    search_from = 0
    while True:
        begin = content.find(_GITIGNORE_SECTION_BEGIN, search_from)
        if begin == -1:
            break
        if content.find(_GITIGNORE_SECTION_CLOSE, begin) != -1:
            candidate = begin
        search_from = begin + len(_GITIGNORE_SECTION_BEGIN)
    return candidate


def _gitignore_section_end(content: str, start: int) -> int:
    """Return the index just past the ASGS section closing marker line."""
    end_pos = content.find(_GITIGNORE_SECTION_CLOSE, start)
    if end_pos == -1:
        return len(content)
    line_end = content.find("\n", end_pos)
    if line_end == -1:
        return len(content)
    return line_end + 1


def _ensure_skeleton_dir(directory: Path) -> bool:
    """Create one skeleton directory, adding ``.gitkeep`` when it is empty.

    Returns whether the directory was newly created or given a fresh
    ``.gitkeep`` (so re-runs can report what changed).
    """
    if not directory.exists():
        directory.mkdir(parents=True)
        _write_text(directory / _GITKEEP, "")
        return True
    if not directory.is_dir():
        raise _invalid_structure("Skeleton path is not a directory.", path=directory)
    if not any(directory.iterdir()):
        _write_text(directory / _GITKEEP, "")
        return True
    return False


def _write_skeleton(asgs_dir: Path, registry: Registry) -> tuple[str, ...]:
    """Materialize the records (per type) and feedback skeleton directories."""
    changed: list[str] = []
    for record_type in registry.record_types:
        if _ensure_skeleton_dir(asgs_dir / "records" / record_type):
            changed.append(f".asgs/records/{record_type}/")
    if _ensure_skeleton_dir(asgs_dir / "feedback" / "fallback"):
        changed.append(".asgs/feedback/fallback/")
    return tuple(changed)


def _choose_project_name(root: Path, project_name: str | None) -> str:
    name = root.name if project_name is None else project_name.strip()
    if not name:
        raise AsgsError(
            ErrorCode.INVALID_PROJECT,
            "Project name must not be empty.",
            details={"project_name": project_name},
        )
    if len(name) > 100:
        raise AsgsError(
            ErrorCode.INVALID_PROJECT,
            "Project name is too long.",
            details={"project_name": name},
        )
    return name


def _resolve_root(root: Path) -> Path:
    try:
        resolved = Path(os.path.abspath(root)).resolve()
    except (OSError, RuntimeError):
        raise _invalid_repo(
            "Unable to resolve the project root.",
            details={"root": str(root)},
        ) from None
    if not resolved.is_dir():
        raise _invalid_repo(
            "Project root is not a directory.",
            details={"root": str(resolved)},
        )
    return resolved


def _validate_index_file(root: Path, index_file: str) -> str:
    raw = Path(index_file)
    if raw.is_absolute():
        raise _invalid_repo(
            "Index file must be a repository-relative path.",
            details={"index_file": index_file},
        )
    if not raw.parts or ".." in raw.parts:
        raise _invalid_repo(
            "Index file must name a file inside the repository.",
            details={"index_file": index_file},
        )
    return raw.as_posix()


def _read_existing_manifest(root: Path) -> str | None:
    """Return the current ``.asgs/config.yaml`` text, or ``None`` if absent."""
    manifest_path = root / ".asgs" / "config.yaml"
    if not manifest_path.is_file():
        return None
    try:
        return manifest_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise _invalid_structure(
            "Existing ASGS manifest is unreadable.",
            path=manifest_path,
        ) from None


def _stage_fresh_tree(
    root: Path,
    staging: Path,
    project_id: UUID,
    project_name: str,
    index_rel: str,
) -> None:
    """Write the full tree that will atomically become the managed layout."""
    staged_asgs = staging / ".asgs"
    _write_text(staged_asgs / "config.yaml", _render_manifest(project_id, project_name))

    field_types_bytes, fields_bytes = _registry_bytes_from_template()
    registry_dir = staged_asgs / "registry"
    registry_dir.mkdir(parents=True)
    (registry_dir / "field-types.yaml").write_bytes(field_types_bytes)
    (registry_dir / "fields.yaml").write_bytes(fields_bytes)
    registry = load_registry_bytes(
        field_types_bytes,
        fields_bytes,
        repo_registry_root=str(registry_dir),
    )
    _write_skeleton(staged_asgs, registry)
    _write_text(
        staged_asgs / CONTROLLED_FILENAME, render_controlled_md(_entity_semantics(registry), None)
    )

    index_block = render_index_block()
    _write_text(
        staging / index_rel, replace_index_block(_read_existing(root / index_rel), index_block)
    )
    _write_text(
        staging / ".gitignore", upsert_gitignore_section(_read_existing(root / ".gitignore"))
    )


def _validate_staged_tree(staging: Path, index_rel: str) -> None:
    """Validate every staged artifact before anything reaches the repository."""
    staged_asgs = staging / ".asgs"
    manifest_path = staged_asgs / "config.yaml"
    parse_project_manifest_bytes(
        manifest_path.read_bytes(),
        repo_path=str(manifest_path),
    )
    _load_registry_dir(staged_asgs / "registry")
    if not (staged_asgs / CONTROLLED_FILENAME).is_file():
        raise _invalid_structure(
            "Staged CONTROLLED.md is missing.",
            path=staged_asgs / CONTROLLED_FILENAME,
        )
    index_content = (staging / index_rel).read_text(encoding="utf-8")
    if "<!-- asgs:begin" not in index_content:
        raise _invalid_structure(
            "Staged index block is missing.",
            path=staging / index_rel,
        )
    gitignore_content = (staging / ".gitignore").read_text(encoding="utf-8")
    if _GITIGNORE_SECTION_BEGIN not in gitignore_content:
        raise _invalid_structure(
            "Staged gitignore section is missing.",
            path=staging / ".gitignore",
        )


def _restore_file(path: Path, original: bytes | None) -> None:
    if original is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(original)


def _staged_created_manifest(staging: Path, index_rel: str) -> list[str]:
    """Enumerate the file paths that a successful apply will create."""
    paths = [
        path.relative_to(staging).as_posix()
        for path in sorted((staging / ".asgs").rglob("*"))
        if path.is_file()
    ]
    paths.append(index_rel)
    paths.append(".gitignore")
    paths.append(_DOCS_FEEDBACK_DIR)
    return paths


def _apply_staged_tree(root: Path, staging: Path, index_rel: str) -> list[str]:
    """Move the staged tree into place, rolling back on any mid-apply failure."""
    created = _staged_created_manifest(staging, index_rel)
    target_agents = root / index_rel
    target_gitignore = root / ".gitignore"
    originals: dict[Path, bytes | None] = {}
    for target in (target_agents, target_gitignore):
        originals[target] = target.read_bytes() if target.exists() else None

    undo: list[Callable[[], None]] = []
    try:
        os.replace(staging / ".asgs", root / ".asgs")
        undo.append(lambda: shutil.rmtree(root / ".asgs", ignore_errors=True))

        os.replace(staging / index_rel, target_agents)
        undo.append(lambda: _restore_file(target_agents, originals[target_agents]))

        os.replace(staging / ".gitignore", target_gitignore)
        undo.append(lambda: _restore_file(target_gitignore, originals[target_gitignore]))

        # ``docs/feedback/`` is generated empty, so it needs a ``.gitkeep`` for
        # git to track the directory (a plain empty dir cannot be committed).
        _ensure_skeleton_dir(root / _DOCS_FEEDBACK_DIR)
    except Exception:
        for action in reversed(undo):
            try:
                action()
            except OSError:
                pass
        raise
    return created


def _fresh_init(root: Path, project_name: str | None, index_rel: str) -> InitSummary:
    project_id = uuid4()
    name = _choose_project_name(root, project_name)
    staging = Path(tempfile.mkdtemp(prefix=_STAGING_PREFIX, dir=root))
    try:
        _stage_fresh_tree(root, staging, project_id, name, index_rel)
        _validate_staged_tree(staging, index_rel)
        created = _apply_staged_tree(root, staging, index_rel)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return InitSummary(
        project_id=project_id,
        project_name=name,
        index_file=index_rel,
        created=tuple(created),
        unchanged=(),
        next_steps=_NEXT_STEPS,
    )


def _replace_if_changed(path: Path, content: str) -> bool:
    """Atomically write ``content`` only when it differs from the current file."""
    try:
        current = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        current = None
    except (OSError, UnicodeError):
        raise _invalid_repo(
            "Unable to read a managed file.",
            details={"path": str(path)},
        ) from None
    if current == content:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.asgs-tmp")
    try:
        _write_text(temporary, content)
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return True


def _refresh_existing(root: Path, manifest_text: str, index_rel: str) -> InitSummary:
    """Refresh generated artifacts in place, preserving identity and registry."""
    manifest = parse_project_manifest_bytes(
        manifest_text.encode("utf-8"),
        repo_path=str(root / ".asgs" / "config.yaml"),
    )
    registry_dir = root / ".asgs" / "registry"
    registry_files = (registry_dir / "field-types.yaml").is_file() and (
        registry_dir / "fields.yaml"
    ).is_file()
    if registry_files:
        registry = _load_registry_dir(registry_dir)
    else:
        field_types_bytes, fields_bytes = _registry_bytes_from_template()
        registry_dir.mkdir(parents=True, exist_ok=True)
        (registry_dir / "field-types.yaml").write_bytes(field_types_bytes)
        (registry_dir / "fields.yaml").write_bytes(fields_bytes)
        registry = load_registry_bytes(
            field_types_bytes,
            fields_bytes,
            repo_registry_root=str(registry_dir),
        )

    created: list[str] = []
    unchanged: list[str] = [".asgs/config.yaml"]
    if not registry_files:
        created.extend([".asgs/registry/field-types.yaml", ".asgs/registry/fields.yaml"])
    else:
        unchanged.extend([".asgs/registry/field-types.yaml", ".asgs/registry/fields.yaml"])

    skeleton_changed = _write_skeleton(root / ".asgs", registry)
    created.extend(skeleton_changed)
    if not skeleton_changed:
        unchanged.append(".asgs/records/**")
    feedback_dir = root / _DOCS_FEEDBACK_DIR
    if _ensure_skeleton_dir(feedback_dir):
        created.append(_DOCS_FEEDBACK_DIR)
    else:
        unchanged.append(_DOCS_FEEDBACK_DIR)

    controlled_rel = f".asgs/{CONTROLLED_FILENAME}"
    controlled_path = root / ".asgs" / CONTROLLED_FILENAME
    new_controlled = render_controlled_md(_entity_semantics(registry), None)
    if _replace_if_changed(controlled_path, new_controlled):
        created.append(controlled_rel)
    else:
        unchanged.append(controlled_rel)

    index_block = render_index_block()
    agents_path = root / index_rel
    new_agents = replace_index_block(_read_existing(agents_path), index_block)
    if _replace_if_changed(agents_path, new_agents):
        created.append(index_rel)
    else:
        unchanged.append(index_rel)

    gitignore_path = root / ".gitignore"
    new_gitignore = upsert_gitignore_section(_read_existing(gitignore_path))
    if _replace_if_changed(gitignore_path, new_gitignore):
        created.append(".gitignore")
    else:
        unchanged.append(".gitignore")

    return InitSummary(
        project_id=manifest.project_id,
        project_name=manifest.project_name,
        index_file=index_rel,
        created=tuple(created),
        unchanged=tuple(unchanged),
        next_steps=_NEXT_STEPS,
    )


def render_init_summary(root: Path, summary: InitSummary) -> str:
    """Render the human-readable injection manifest for CLI stdout (A8)."""
    headline = (
        "Refreshed ASGS managed repository at {root}."
        if summary.unchanged
        else "Initialized ASGS managed repository at {root}."
    ).format(root=root)
    lines = [headline]
    if summary.legacy_detected:
        lines.append("Legacy ASGS layout detected; run the manual migration (layout PRD §8.2).")
    if summary.created:
        lines.append("")
        lines.append("Created:")
        lines.extend(f"  {path}" for path in summary.created)
    if summary.unchanged:
        lines.append("")
        lines.append("Unchanged (re-run):")
        lines.extend(f"  {path}" for path in summary.unchanged)
    lines.append("")
    lines.append("Next steps:")
    lines.extend(f"  - {step}" for step in summary.next_steps)
    return "\n".join(lines) + "\n"


def init_project(
    root: Path,
    *,
    project_name: str | None = None,
    index_file: str = "AGENTS.md",
) -> InitSummary:
    """Initialize or refresh the ASGS managed layout rooted at ``root``.

    A repository with the legacy layout (``.asgs.yaml`` / ``.agent-state/``)
    is refused with migration guidance (D2). A repository with an existing
    ``.asgs/config.yaml`` is refreshed in place; every other repository is
    bootstrapped atomically from staging.
    """
    root = _resolve_root(root)
    legacy = _detect_legacy(root)
    if legacy:
        raise _legacy_layout_error(root, legacy)
    index_rel = _validate_index_file(root, index_file)

    asgs_dir = root / ".asgs"
    if asgs_dir.exists() and not asgs_dir.is_dir():
        raise _invalid_structure("`.asgs` exists but is not a directory.", path=asgs_dir)

    manifest_text = _read_existing_manifest(root)
    if manifest_text is None:
        if asgs_dir.exists():
            raise _invalid_structure(
                "`.asgs` exists without a config.yaml; remove it or choose another root.",
                path=asgs_dir,
            )
        return _fresh_init(root, project_name, index_rel)
    return _refresh_existing(root, manifest_text, index_rel)
