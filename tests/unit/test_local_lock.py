"""Cross-platform local file lock behavior."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest

import asgs.local_lock as local_lock
from asgs.local_lock import LockTimeoutError, exclusive_lock


def _hold_lock(path: Path) -> tuple[float, float]:
    with exclusive_lock(path):
        entered = time.monotonic()
        time.sleep(0.1)
        return entered, time.monotonic()


def test_exclusive_lock_serializes_contenders(tmp_path: Path) -> None:
    lock_path = tmp_path / "identity.lock"
    contender_started = threading.Event()
    contender_acquired = threading.Event()

    def contend() -> None:
        contender_started.set()
        with exclusive_lock(lock_path):
            contender_acquired.set()

    with exclusive_lock(lock_path):
        thread = threading.Thread(target=contend)
        thread.start()
        assert contender_started.wait(timeout=1)
        assert not contender_acquired.wait(timeout=0.05)

    thread.join(timeout=1)
    assert not thread.is_alive()
    assert contender_acquired.is_set()


def test_exclusive_lock_serializes_processes(tmp_path: Path) -> None:
    lock_path = tmp_path / "identity.lock"

    with ProcessPoolExecutor(max_workers=4) as executor:
        spans = [
            future.result(timeout=10)
            for future in [executor.submit(_hold_lock, lock_path) for _ in range(8)]
        ]

    ordered = sorted(spans)
    assert all(previous[1] <= current[0] for previous, current in zip(ordered, ordered[1:]))
    assert lock_path.read_bytes() == b"\0"


def test_exclusive_lock_timeout_uses_monotonic_clock_without_real_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = tmp_path / "identity.lock"
    ticks = iter([10.0, 10.0, 11.0])
    sleeps: list[float] = []
    monkeypatch.setattr(local_lock, "_try_lock", lambda _handle: False)
    monkeypatch.setattr("asgs.local_lock.time.monotonic", lambda: next(ticks))
    monkeypatch.setattr("asgs.local_lock.time.sleep", sleeps.append)

    with pytest.raises(LockTimeoutError) as caught:
        with exclusive_lock(lock_path, timeout=1.0, retry_interval=0.25):
            pytest.fail("timed-out lock must not enter its critical section")

    assert caught.value.path == lock_path
    assert sleeps == [0.25]


def test_exclusive_lock_does_not_swallow_interrupts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupt(_handle: object) -> bool:
        raise KeyboardInterrupt

    monkeypatch.setattr(local_lock, "_try_lock", interrupt)

    with pytest.raises(KeyboardInterrupt):
        with exclusive_lock(tmp_path / "identity.lock"):
            pytest.fail("interrupted lock must not enter its critical section")
