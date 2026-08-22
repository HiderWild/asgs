"""Safe atomic output for read-only CLI reports."""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path

from asgs.errors import AsgsError, ErrorCode
from asgs.project import ProjectContext

_CORE_DIRECTORIES = ("registry", "records", "runtime", "transactions", "views", "assets")


def _invalid_output(path: Path, operation: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_REPO_PATH,
        "Invalid audit output path.",
        details={"path": str(path), "operation": operation},
    )


def _absolute(path: Path) -> Path:
    try:
        return Path(os.path.abspath(path))
    except (OSError, RuntimeError, TypeError, ValueError):
        raise _invalid_output(path, "absolute_output") from None


def _resolve(path: Path, raw: Path, operation: str) -> Path:
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError):
        raise _invalid_output(raw, operation) from None


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _has_reparse_point(path: Path) -> bool:
    try:
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
    except FileNotFoundError:
        return False
    except OSError:
        raise _invalid_output(path, "inspect_output") from None
    flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(flag and attributes & flag) or path.is_symlink()


def _forbidden_roots(context: ProjectContext) -> tuple[Path, ...]:
    return tuple(context.state_root / name for name in _CORE_DIRECTORIES)


def validate_report_output(context: ProjectContext, output: Path) -> Path:
    """Return a canonical output path outside every core-state directory."""
    raw = Path(output)
    absolute = _absolute(raw)
    forbidden = _forbidden_roots(context)
    if any(_is_within(absolute, root) for root in forbidden):
        raise _invalid_output(raw, "reject_core_output")
    if _has_reparse_point(absolute):
        raise _invalid_output(raw, "reject_output_link")
    canonical = _resolve(absolute, raw, "resolve_output")
    canonical_forbidden = tuple(_resolve(root, raw, "resolve_core_output") for root in forbidden)
    if any(_is_within(canonical, root) for root in canonical_forbidden):
        raise _invalid_output(raw, "reject_canonical_core_output")
    return canonical


def write_report_bytes(context: ProjectContext, output: Path, payload: bytes) -> None:
    """Validate first, then atomically replace one report with exact bytes."""
    target = validate_report_output(context, output)
    temporary_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if validate_report_output(context, target) != target:
            raise _invalid_output(output, "output_changed")
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, delete=False, prefix=f".{target.name}."
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(payload)
            temporary.flush()
            os.fsync(temporary.fileno())
        if validate_report_output(context, target) != target:
            raise _invalid_output(output, "output_changed")
        os.replace(temporary_path, target)
        temporary_path = None
    except AsgsError:
        raise
    except (OSError, RuntimeError, TypeError, ValueError):
        raise _invalid_output(output, "write_output") from None
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


__all__ = ["validate_report_output", "write_report_bytes"]
