"""Cross-worktree identification and addressing (v1, read-only).

The enumerator in ``enumeration`` turns ``git worktree list --porcelain``
into per-worktree probes; later tasks add id resolution against the
workspace catalog, pwd binding, and the committed per-worktree reader.
"""

from asgs.worktree.enumeration import WorktreeEnumerator, WorktreeProbe, parse_porcelain

__all__ = ["WorktreeEnumerator", "WorktreeProbe", "parse_porcelain"]
