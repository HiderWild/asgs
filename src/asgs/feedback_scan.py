"""Scan the feedback inboxes into canonical items.

The recycling half of the feedback dual-channel (onboarding protocol PRD
section 12): files that landed directly in ``docs/feedback/`` or in
``<state_root>/feedback/fallback/`` are imported through the strict Markdown
algorithm in ``asgs_feedback`` into canonical ``<state_root>/feedback/items``
entities, then archived under ``.imported/``. Invalid files are rejected and
reported, never silently swallowed.

Dependency direction: ``asgs_feedback`` imports ``asgs`` at its top level, so
this module never imports ``asgs_feedback`` at module scope; every import
happens lazily inside a function. When the optional ``feedback`` extra is not
installed the scan reports the capability as unavailable instead of failing.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

_SCAN_ACTOR = "cli:feedback:scan"
_DOCS_INBOX_REPO_PREFIX = "docs/feedback/"
_ARCHIVE_DIR = ".imported"
_UNAVAILABLE_MESSAGE = (
    "ASGS feedback capability is not installed "
    "(install with `uv sync --extra feedback`)."
)


class FeedbackScanEntry(BaseModel):
    """The outcome for one inbox file."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repo_path: str
    status: Literal["imported", "duplicate", "invalid"]
    feedback_id: str | None = None
    error: str | None = None
    reason: str | None = None


class FeedbackScanReport(BaseModel):
    """Aggregate outcome of one ``asgs feedback scan`` run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    capability: Literal["available", "unavailable"]
    scanned: int = 0
    imported: int = 0
    duplicate: int = 0
    invalid: int = 0
    entries: tuple[FeedbackScanEntry, ...] = ()
    message: str | None = None


def scan_feedback_inbox(project_root: Path) -> FeedbackScanReport:
    """Import every inbox file into the canonical store and archive it.

    Scans the repository-root ``docs/feedback/`` inbox and the
    ``<state_root>/feedback/fallback/`` inbox. Each ``.md`` file is imported
    with the strict fallback Markdown algorithm; on success (or on a duplicate
    of already-canonicalized content) the original is archived under
    ``.imported/``. Invalid files stay in place and are reported per entry.
    """
    try:
        from asgs_feedback.composition.runtime import build_feedback_runtime
        from asgs_feedback.domain.commands import ImportMarkdownCommand
        from asgs_feedback.domain.errors import FeedbackError
    except ImportError:
        return _unavailable_report()

    root = project_root.resolve()
    runtime = build_feedback_runtime(root)
    project = runtime.loader.load(root)

    entries: list[FeedbackScanEntry] = []
    for source, repo_path in _inbox_files(
        project_root=root,
        state_root=project.state_root,
        state_root_repo_path=project.state_root_repo_path,
    ):
        command = ImportMarkdownCommand(fallback_path=repo_path, actor=_SCAN_ACTOR)
        try:
            item = runtime.gate.import_markdown(command)
        except FeedbackError as error:
            if error.code == "duplicate_source":
                entries.append(
                    FeedbackScanEntry(
                        repo_path=repo_path,
                        status="duplicate",
                        feedback_id=_string_or_none(error.details.get("feedback_id")),
                    )
                )
                _archive(source)
            else:
                entries.append(
                    FeedbackScanEntry(
                        repo_path=repo_path,
                        status="invalid",
                        error=error.message,
                        reason=_string_or_none(error.details.get("reason")),
                    )
                )
        else:
            entries.append(
                FeedbackScanEntry(
                    repo_path=repo_path,
                    status="imported",
                    feedback_id=item.id,
                )
            )
            _archive(source)
    return _report(entries)


def _unavailable_report() -> FeedbackScanReport:
    return FeedbackScanReport(
        capability="unavailable",
        message=_UNAVAILABLE_MESSAGE,
    )


def _report(entries: list[FeedbackScanEntry]) -> FeedbackScanReport:
    imported = sum(1 for entry in entries if entry.status == "imported")
    duplicate = sum(1 for entry in entries if entry.status == "duplicate")
    invalid = sum(1 for entry in entries if entry.status == "invalid")
    return FeedbackScanReport(
        capability="available",
        scanned=len(entries),
        imported=imported,
        duplicate=duplicate,
        invalid=invalid,
        entries=tuple(entries),
    )


def _inbox_files(
    *,
    project_root: Path,
    state_root: Path,
    state_root_repo_path: str,
) -> Iterator[tuple[Path, str]]:
    """Yield ``(absolute_source, repo_relative_path)`` for both inboxes."""
    docs_inbox = project_root / "docs" / "feedback"
    if docs_inbox.is_dir():
        for source in sorted(docs_inbox.glob("*.md")):
            if source.is_file():
                yield source, f"{_DOCS_INBOX_REPO_PREFIX}{source.name}"

    fallback_dir = state_root / "feedback" / "fallback"
    if fallback_dir.is_dir():
        if state_root_repo_path == ".":
            prefix = "feedback/fallback/"
        else:
            prefix = f"{state_root_repo_path}/feedback/fallback/"
        for source in sorted(fallback_dir.glob("*.md")):
            if source.is_file():
                yield source, f"{prefix}{source.name}"


def _archive(source: Path) -> None:
    """Move one imported source under an ``.imported/`` sibling directory."""
    archive_dir = source.parent / _ARCHIVE_DIR
    archive_dir.mkdir(parents=True, exist_ok=True)
    os.replace(source, archive_dir / source.name)


def _string_or_none(value: object) -> str | None:
    if isinstance(value, str):
        return value
    return None


__all__ = [
    "FeedbackScanEntry",
    "FeedbackScanReport",
    "scan_feedback_inbox",
]
