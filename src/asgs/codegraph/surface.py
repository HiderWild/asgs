"""Declared facts about a CodeGraph public command surface.

These are recorded observations, not runtime probes, so a tier assessment is
reproducible on a machine where the provider is not installed. Each observation
is a capability question with three answers: ``True`` when the provider exposes
it, ``False`` when it demonstrably does not, and ``None`` when the question does
not apply to that operation.

The pinned facts below were observed on 2026-08-10 against CodeGraph 1.4.1.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

__all__ = [
    "CODEGRAPH_1_4_1_SURFACE",
    "IdentitySurface",
    "OperationSurface",
    "ProviderSurface",
]


class _SurfaceModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class IdentitySurface(_SurfaceModel):
    """Which provider identity and input-scope facts the surface exposes."""

    version: StrictBool
    extraction_version: StrictBool
    build_identity: StrictBool
    configuration_digest: StrictBool
    ignore_digest: StrictBool
    input_scope: StrictBool
    freshness: StrictBool


class OperationSurface(_SurfaceModel):
    """Which contract guarantees one public operation exposes."""

    name: StrictStr = Field(min_length=1)
    structured_output: StrictBool
    exact_selector: StrictBool | None = None
    total_signal: StrictBool | None = None
    truncation_signal: StrictBool | None = None
    structured_not_found: StrictBool | None = None
    edge_provenance: StrictBool | None = None
    declared_traversal: StrictBool | None = None
    declared_selection: StrictBool | None = None


class ProviderSurface(_SurfaceModel):
    """One provider version's complete observed public surface."""

    provider_name: StrictStr = Field(min_length=1)
    provider_version: StrictStr = Field(min_length=1)
    identity: IdentitySurface
    operations: tuple[OperationSurface, ...]

    def operation(self, name: str) -> OperationSurface:
        """Return one declared operation, or raise ``KeyError`` when absent."""
        for operation in self.operations:
            if operation.name == name:
                return operation
        raise KeyError(name)


CODEGRAPH_1_4_1_SURFACE = ProviderSurface(
    provider_name="codegraph",
    provider_version="1.4.1",
    identity=IdentitySurface(
        # `status --json` reports version and both extraction versions, and
        # exposes freshness through `lastIndexed`, `state`, `pendingChanges`,
        # `reindexRecommended`, and `worktreeMismatch`.
        version=True,
        extraction_version=True,
        freshness=True,
        # It reports no package/build digest, no configuration or ignore-rule
        # digest, and no declared Git input scope or commit binding.
        build_identity=False,
        configuration_digest=False,
        ignore_digest=False,
        input_scope=False,
    ),
    operations=(
        OperationSurface(name="status", structured_output=True),
        OperationSurface(
            # `--limit`/`--kind` free-text search; no qualified-name selector,
            # no `total`, no `truncated`, and `[]` with exit 0 when not found.
            name="query",
            structured_output=True,
            exact_selector=False,
            total_signal=False,
            truncation_signal=False,
            structured_not_found=False,
        ),
        OperationSurface(name="explore", structured_output=False),
        OperationSurface(name="node", structured_output=False),
        OperationSurface(
            name="callers",
            structured_output=True,
            exact_selector=False,
            total_signal=False,
            truncation_signal=False,
            structured_not_found=False,
            edge_provenance=False,
        ),
        OperationSurface(
            name="callees",
            structured_output=True,
            exact_selector=False,
            total_signal=False,
            truncation_signal=False,
            structured_not_found=False,
            edge_provenance=False,
        ),
        OperationSurface(
            # `--depth` defaults to 2 with no declared traversal contract.
            name="impact",
            structured_output=True,
            exact_selector=False,
            total_signal=False,
            truncation_signal=False,
            structured_not_found=False,
            edge_provenance=False,
            declared_traversal=False,
        ),
        OperationSurface(
            # Maps changed files to test files; the selection rule is a glob
            # default rather than a declared contract, and it exposes no
            # completeness signal. It takes files, not a symbol selector.
            name="affected",
            structured_output=True,
            total_signal=False,
            truncation_signal=False,
            declared_selection=False,
        ),
    ),
)
