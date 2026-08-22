"""ExtremePreparation: local objects for extreme parallel start (Phase 6B).

B2 lands the persistence and analysis services — ``extreme_prepare`` /
``extreme_add_mock`` / ``extreme_inspect`` — over ``{state_root}/local/
extreme/``; B3 adds ``extreme_start`` on top of the same store.  The package
never imports the core Registry or record services; the B1 frontier reads the
preparation as a duck-typed view and this package never imports
``plans/frontier`` in return.
"""

from asgs.extreme.models import (
    CorruptExtremePreparationError,
    ExtremePreparationError,
    InspectionIssue,
    InspectionView,
    MockArtifact,
    MockBindingInfo,
    PreparationIssue,
    PreparationView,
)
from asgs.extreme.service import extreme_add_mock, extreme_inspect, extreme_prepare
from asgs.extreme.store import ExtremePreparationStore

__all__ = [
    "CorruptExtremePreparationError",
    "ExtremePreparationError",
    "ExtremePreparationStore",
    "InspectionIssue",
    "InspectionView",
    "MockArtifact",
    "MockBindingInfo",
    "PreparationIssue",
    "PreparationView",
    "extreme_add_mock",
    "extreme_inspect",
    "extreme_prepare",
]
