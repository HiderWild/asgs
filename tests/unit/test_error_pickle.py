"""Exception pickle round-trip contracts for serialized cross-process errors.

Every ASGS exception constructor stores positional arguments on ``self.args``
that match its ``__init__`` signature, so ``pickle`` (and ProcessPoolExecutor
error transport) can reconstruct the original error type and attributes.
"""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import pickle
from typing import Callable

import pytest

from asgs.architecture.codec import ArchitectureAssetError
from asgs.architecture.git_snapshot import ArchitectureAssetLoadError
from asgs.architecture.storage import UnresolvableSourceCommitError
from asgs.codegraph.status import _Unreadable
from asgs.errors import AsgsError, ErrorCode
from asgs.local_lock import LockTimeoutError
from asgs.local_store import LocalStoreLockTimeout
from asgs.records.meta import MetadataFailureReason, RecordMetadataError
from asgs.visualization.instance import InstanceRuntimeError

_LOCK_PATH = Path("state/.lock")


def _asgs_error() -> AsgsError:
    return AsgsError(ErrorCode.INVALID_RECORD, "broken record", details={"key": 1})


def _asset_load_error() -> ArchitectureAssetLoadError:
    return ArchitectureAssetLoadError("head_changed", "head moved", details={"root": "."})


def _asset_error() -> ArchitectureAssetError:
    return ArchitectureAssetError("invalid_yaml", "document is not parseable YAML")


def _metadata_error() -> RecordMetadataError:
    return RecordMetadataError(MetadataFailureReason.INVALID_SHAPE, "bad metadata")


def _instance_error() -> InstanceRuntimeError:
    return InstanceRuntimeError("INSTANCE_LOCKED", "instance locked", details={"path": "."})


def _local_store_lock_timeout() -> LocalStoreLockTimeout:
    return LocalStoreLockTimeout(_LOCK_PATH, 0.5)


def _unresolvable_source_commit() -> UnresolvableSourceCommitError:
    return UnresolvableSourceCommitError(Path("."), "a" * 40)


def _lock_timeout() -> LockTimeoutError:
    return LockTimeoutError(_LOCK_PATH)


def _unreadable() -> _Unreadable:
    return _Unreadable("index.state", "missing")


_CASES: list[tuple[type[BaseException], Callable[[], BaseException], tuple[str, ...]]] = [
    (AsgsError, _asgs_error, ("code", "message", "details")),
    (ArchitectureAssetLoadError, _asset_load_error, ("reason", "message", "details")),
    (ArchitectureAssetError, _asset_error, ("reason", "message")),
    (RecordMetadataError, _metadata_error, ("reason", "message")),
    (InstanceRuntimeError, _instance_error, ("code", "message", "details")),
    (LocalStoreLockTimeout, _local_store_lock_timeout, ("path", "timeout", "message")),
    (
        UnresolvableSourceCommitError,
        _unresolvable_source_commit,
        ("code", "message", "details"),
    ),
    (LockTimeoutError, _lock_timeout, ("path",)),
    (_Unreadable, _unreadable, ("field", "reason", "message")),
]


@pytest.mark.parametrize(
    ("error_type", "factory", "attributes"),
    _CASES,
    ids=[error_type.__name__ for error_type, _, _ in _CASES],
)
def test_exception_pickle_round_trip(
    error_type: type[BaseException],
    factory: Callable[[], BaseException],
    attributes: tuple[str, ...],
) -> None:
    original = factory()
    restored = pickle.loads(pickle.dumps(original))

    assert type(restored) is error_type
    assert restored.args == original.args
    for name in attributes:
        assert getattr(restored, name) == getattr(original, name)


def _raise_asgs_error() -> None:
    raise AsgsError(ErrorCode.INVALID_RECORD, "worker failure", details={"key": 1})


def test_process_pool_worker_receives_original_asgs_error() -> None:
    with ProcessPoolExecutor(max_workers=1) as executor:
        future = executor.submit(_raise_asgs_error)
        with pytest.raises(AsgsError) as caught:
            future.result()

    assert caught.value.code is ErrorCode.INVALID_RECORD
    assert caught.value.message == "worker failure"
    assert str(caught.value) == "worker failure"
    assert caught.value.details == {"key": 1}
