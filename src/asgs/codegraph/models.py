"""Neutral, frozen DTOs for the CodeGraph L0 diagnostic tier.

These models deliberately exclude every provider diagnostic that the foundation
design forbids from entering ASGS identity: absolute project/index paths,
database size and backend, journal mode, daemon timing, node IDs, and scores.
Nothing here participates in a digest, an attestation, or a record field.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr

__all__ = [
    "IndexFreshness",
    "IndexPendingChanges",
    "ProviderIdentity",
    "ProviderIndexState",
    "ProviderStatusReport",
]

IndexFreshness = Literal[
    "current",
    "stale",
    "building",
    "extraction_mismatch",
    "worktree_mismatch",
]


class _ProviderModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ProviderIdentity(_ProviderModel):
    """The partial provider identity that CodeGraph 1.4.1 actually exposes."""

    name: StrictStr = Field(min_length=1)
    version: StrictStr = Field(min_length=1)
    built_with_extraction_version: StrictInt = Field(ge=0)
    current_extraction_version: StrictInt = Field(ge=0)


class IndexPendingChanges(_ProviderModel):
    """Working-tree changes the provider has not yet folded into its index."""

    added: StrictInt = Field(ge=0)
    modified: StrictInt = Field(ge=0)
    removed: StrictInt = Field(ge=0)

    @property
    def total(self) -> int:
        """Return the number of pending changes across all three kinds."""
        return self.added + self.modified + self.removed


class ProviderIndexState(_ProviderModel):
    """Operational index facts used to decide whether retrieval is trustworthy."""

    state: StrictStr = Field(min_length=1)
    reindex_recommended: StrictBool
    last_indexed: StrictStr | None = None
    file_count: StrictInt = Field(ge=0)
    node_count: StrictInt = Field(ge=0)
    edge_count: StrictInt = Field(ge=0)
    languages: tuple[StrictStr, ...]
    pending_changes: IndexPendingChanges
    worktree_mismatch: StrictBool


class ProviderStatusReport(_ProviderModel):
    """One L0 diagnostic reading of the pinned provider."""

    identity: ProviderIdentity
    index: ProviderIndexState
    freshness: IndexFreshness
    usable_for_retrieval: StrictBool
