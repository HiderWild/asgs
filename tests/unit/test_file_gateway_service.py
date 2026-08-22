"""File gateway core contracts (implementation plan Task 1, plan section 4 T1).

Lifecycle (lazy initialization, idle destruction, crash self-healing, request
timeout with initialization time excluded), handle protocol (opaque token,
ownership/mode/state checks, 64-handle cap, idle sweep, explicit fd close on
every revocation path), error mapping, per-worktree serial execution with
cross-worktree parallelism, read/write semantics, and shutdown with zero fd
leaks.  Every scenario uses real files under ``tmp_path`` and an injected fake
validator that opens real descriptors without membership checks -- security
logic lives in T2's ``membership.py``.

Structural note (plan section 3.4): this kernel test file must not import any
``asgs.mcp.*`` module -- removing the tool surface must not affect the kernel.
The fixed root is therefore injected as a duck-typed ``.open()`` object.
"""

from __future__ import annotations

import os
import re
import time
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal
from uuid import UUID, uuid4

import pytest

from asgs.errors import AsgsError, ErrorCode
from asgs.file_gateway.service import (
    FileGateway,
    FileGatewayRequest,
    FileOpenResult,
    GatewayThread,
)
from asgs.project import ProjectContext, load_project_context
from asgs.workspaces import WorkspaceCatalog

_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{22}$")


@dataclass(frozen=True)
class _Env:
    """One real (non-git) project plus its catalog entry, under tmp_path."""

    project_id: UUID
    project_root: Path
    catalog_path: Path
    worktree_id: UUID
    context: ProjectContext


def _write_manifest(root: Path, project_id: UUID) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".asgs.yaml").write_text(
        "schema: asgs-project/v1\n"
        f"project_id: {project_id}\n"
        "project_name: gateway test\n"
        "state_root: .agent-state\n"
        "engine_version: 0.1.0\n"
        "registry_revision: 1\n",
        encoding="utf-8",
    )


def _write_catalog(path: Path, project_id: UUID, workspaces: dict[UUID, Path]) -> None:
    if not workspaces:
        document = "schema: asgs-workspace-catalog/v1\nworkspaces: {}\n"
    else:
        blocks = [
            f"    {worktree_id}:\n"
            "      branch: main\n"
            "      project_name: gateway test\n"
            f"      root: {root.as_posix()}\n"
            for worktree_id, root in workspaces.items()
        ]
        document = f"schema: asgs-workspace-catalog/v1\nworkspaces:\n  {project_id}:\n" + "".join(
            blocks
        )
    path.write_text(document, encoding="utf-8")


@pytest.fixture
def env(tmp_path: Path) -> _Env:
    project_id = uuid4()
    worktree_id = uuid4()
    project_root = tmp_path / "project"
    _write_manifest(project_root, project_id)
    catalog_path = tmp_path / "catalog.yaml"
    _write_catalog(catalog_path, project_id, {worktree_id: project_root})
    return _Env(
        project_id=project_id,
        project_root=project_root,
        catalog_path=catalog_path,
        worktree_id=worktree_id,
        context=load_project_context(project_root),
    )


def _add_worktree(env: _Env) -> tuple[UUID, Path]:
    """Register a second linked worktree of the same project in the catalog."""
    worktree_id = uuid4()
    root = env.project_root.parent / f"linked-{worktree_id.hex[:8]}"
    _write_manifest(root, env.project_id)
    _write_catalog(
        env.catalog_path,
        env.project_id,
        {env.worktree_id: env.project_root, worktree_id: root},
    )
    return worktree_id, root


class _FakeFixedRoot:
    """Duck-typed ``ExactRoot``: returns the prebuilt project context on open."""

    def __init__(self, context: ProjectContext) -> None:
        self._context = context

    def open(self) -> ProjectContext:
        return self._context


class FakeValidator:
    """Inline fake for ``PathValidator``: real fd opens, no membership checks."""

    def __init__(
        self,
        *,
        fail_build: AsgsError | None = None,
        build_delay: float = 0.0,
        open_delays: dict[str, float] | None = None,
    ) -> None:
        self.fail_build = fail_build
        self.build_delay = build_delay
        self.open_delays = open_delays or {}
        self.build_calls = 0
        self.opened: list[tuple[int, Path]] = []

    def build_member_set(
        self, *, worktree_root: Path, fixed_root: ProjectContext, catalog: WorkspaceCatalog
    ) -> object:
        self.build_calls += 1
        if self.build_delay:
            time.sleep(self.build_delay)
        if self.fail_build is not None:
            raise self.fail_build
        return object()

    def validate_and_open(
        self,
        member_set: object,
        worktree_root: Path,
        rel_path: str,
        mode: Literal["read", "write"],
    ) -> tuple[int, Path]:
        delay = self.open_delays.get(rel_path, 0.0)
        if delay:
            time.sleep(delay)
        target = worktree_root / rel_path
        if mode == "read":
            fd = os.open(target, os.O_RDONLY)
        else:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        self.opened.append((fd, target))
        return fd, target


def _recording_factory(
    created: list[GatewayThread], thread_cls: type[GatewayThread] = GatewayThread
) -> Callable[..., GatewayThread]:
    def factory(**kwargs: Any) -> GatewayThread:
        thread = thread_cls(**kwargs)
        created.append(thread)
        return thread

    return factory


def _make_gateway(
    env: _Env,
    validator: FakeValidator,
    *,
    thread_factory: Callable[..., GatewayThread] | None = None,
    **overrides: Any,
) -> FileGateway:
    return FileGateway(
        catalog_path=env.catalog_path,
        fixed_root=_FakeFixedRoot(env.context),
        validator=validator,
        thread_factory=thread_factory or GatewayThread,
        **overrides,
    )


def _assert_fd_closed(fd: int) -> None:
    with pytest.raises(OSError):
        os.fstat(fd)


def test_lazy_init_creates_thread_on_first_request_and_reuses_it(env: _Env) -> None:
    validator = FakeValidator()
    created: list[GatewayThread] = []
    gateway = _make_gateway(env, validator, thread_factory=_recording_factory(created))

    # 构造零开销:无线程、无初始化调用
    assert gateway.thread_count() == 0
    assert validator.build_calls == 0

    (env.project_root / "a.txt").write_text("hello", encoding="utf-8")
    result = gateway.open(env.worktree_id, "a.txt", "read")
    assert validator.build_calls == 1
    assert gateway.thread_count() == 1
    first = created[0]
    assert first.is_alive()

    # 第二次请求复用同一线程
    gateway.close(env.worktree_id, result.handle_id)
    gateway.open(env.worktree_id, "a.txt", "read")
    assert validator.build_calls == 1
    assert len(created) == 1


def test_idle_timeout_destroys_thread_and_next_requests_rebuild(env: _Env) -> None:
    validator = FakeValidator()
    created: list[GatewayThread] = []
    gateway = _make_gateway(
        env,
        validator,
        thread_factory=_recording_factory(created),
        idle_timeout=0.2,
        sweep_interval=0.05,
    )
    result = gateway.open(env.worktree_id, "write.txt", "write")
    opened_fd = validator.opened[0][0]
    first = created[0]

    # 队列空后空闲销毁:线程退出、注册表条目移除、句柄 fd 显式 close
    first.join(timeout=5)
    assert not first.is_alive()
    assert gateway.thread_count() == 0
    assert created[0].handles[result.handle_id].state == "revoked"
    _assert_fd_closed(opened_fd)

    # 销毁后首个请求 → UNAVAILABLE(客户端重试)
    with pytest.raises(AsgsError) as error:
        gateway.open(env.worktree_id, "write.txt", "write")
    assert error.value.code is ErrorCode.FILE_GATEWAY_UNAVAILABLE
    assert error.value.details["worktree_id"] == str(env.worktree_id)

    # 再次请求 → 懒初始化重建(新线程)且成功
    rebuilt = gateway.open(env.worktree_id, "write.txt", "write")
    assert rebuilt.handle_id
    assert validator.build_calls == 2
    assert len(created) == 2
    assert created[1].ident != first.ident


def test_handle_token_shape_and_invalidations(env: _Env) -> None:
    validator = FakeValidator()
    gateway = _make_gateway(env, validator)
    (env.project_root / "a.txt").write_text("hello", encoding="utf-8")

    opened = gateway.open(env.worktree_id, "a.txt", "read")
    assert _TOKEN_PATTERN.fullmatch(opened.handle_id)
    assert opened.size == 5

    # 未知 token
    with pytest.raises(AsgsError) as error:
        gateway.read(env.worktree_id, "unknown-token", 5)
    assert error.value.code is ErrorCode.FILE_HANDLE_INVALID

    # close 后 read/write/close 全部失效
    gateway.close(env.worktree_id, opened.handle_id)
    with pytest.raises(AsgsError) as error:
        gateway.read(env.worktree_id, opened.handle_id, 5)
    assert error.value.code is ErrorCode.FILE_HANDLE_INVALID
    with pytest.raises(AsgsError) as error:
        gateway.write(env.worktree_id, opened.handle_id, b"x")
    assert error.value.code is ErrorCode.FILE_HANDLE_INVALID
    with pytest.raises(AsgsError) as error:
        gateway.close(env.worktree_id, opened.handle_id)
    assert error.value.code is ErrorCode.FILE_HANDLE_INVALID

    # 模式不符:读句柄用于写
    read_handle = gateway.open(env.worktree_id, "a.txt", "read")
    with pytest.raises(AsgsError) as error:
        gateway.write(env.worktree_id, read_handle.handle_id, b"x")
    assert error.value.code is ErrorCode.FILE_HANDLE_INVALID
    gateway.close(env.worktree_id, read_handle.handle_id)


def test_handle_ownership_across_worktrees(env: _Env) -> None:
    validator = FakeValidator()
    gateway = _make_gateway(env, validator)
    other_wid, _ = _add_worktree(env)
    (env.project_root / "a.txt").write_text("hello", encoding="utf-8")

    handle = gateway.open(env.worktree_id, "a.txt", "read")
    # 用另一工作树的 worktree_id 路由同一 token → 归属线程不符
    with pytest.raises(AsgsError) as error:
        gateway.read(other_wid, handle.handle_id, 5)
    assert error.value.code is ErrorCode.FILE_HANDLE_INVALID


def test_handle_limit_blocks_extra_opens_until_close(env: _Env) -> None:
    validator = FakeValidator()
    gateway = _make_gateway(env, validator, max_handles=3)

    handles = [gateway.open(env.worktree_id, "write.txt", "write").handle_id for _ in range(3)]
    with pytest.raises(AsgsError) as error:
        gateway.open(env.worktree_id, "write.txt", "write")
    assert error.value.code is ErrorCode.FILE_HANDLE_LIMIT

    gateway.close(env.worktree_id, handles[0])
    reopened = gateway.open(env.worktree_id, "write.txt", "write")
    assert reopened.handle_id


def test_handle_idle_expiry_revokes_and_closes_fd(env: _Env) -> None:
    validator = FakeValidator()
    created: list[GatewayThread] = []
    gateway = _make_gateway(
        env,
        validator,
        thread_factory=_recording_factory(created),
        handle_timeout=0.2,
        sweep_interval=0.05,
        idle_timeout=2.0,
    )
    handle = gateway.open(env.worktree_id, "write.txt", "write")
    opened_fd = validator.opened[0][0]

    time.sleep(0.5)  # 超过句柄空闲时限,惰性清扫触发
    assert created[0].handles[handle.handle_id].state == "revoked"
    _assert_fd_closed(opened_fd)
    assert created[0].is_alive()  # 线程本身未销毁

    with pytest.raises(AsgsError) as error:
        gateway.write(env.worktree_id, handle.handle_id, b"x")
    assert error.value.code is ErrorCode.FILE_HANDLE_INVALID


def test_fifo_order_within_worktree(env: _Env) -> None:
    validator = FakeValidator()
    created: list[GatewayThread] = []
    order: list[str] = []

    class RecordingThread(GatewayThread):
        def _execute(self, request: FileGatewayRequest) -> None:
            order.append(request.request_id)
            super()._execute(request)

    def factory(**kwargs: Any) -> GatewayThread:
        thread = RecordingThread(**kwargs)
        created.append(thread)
        return thread

    gateway = _make_gateway(env, validator, thread_factory=factory)
    (env.project_root / "a.txt").write_text("hello", encoding="utf-8")
    handle = gateway.open(env.worktree_id, "a.txt", "read")

    requests = [
        FileGatewayRequest(
            worktree_id=env.worktree_id,
            op="read",
            handle_id=handle.handle_id,
            request_id=str(i),
            payload={"limit": 1},
        )
        for i in range(10)
    ]
    thread = created[0]
    for request in requests:
        thread.enqueue(request)
    for request in requests:
        assert request.done.wait(5)
    # 首条记录是 gateway.open 自身请求;其后执行顺序 == 入队顺序(FIFO 域内串行)
    assert order[1:] == [str(i) for i in range(10)]


def test_worktrees_process_in_parallel(env: _Env) -> None:
    validator = FakeValidator(open_delays={"slow.txt": 0.4})
    gateway = _make_gateway(env, validator)
    other_wid, _ = _add_worktree(env)
    slow_results: list[FileOpenResult] = []

    def run_slow() -> None:
        slow_results.append(gateway.open(other_wid, "slow.txt", "write"))

    slow_thread = threading.Thread(target=run_slow)
    slow_started = time.monotonic()
    slow_thread.start()
    time.sleep(0.1)  # 慢请求已在另一工作树的线程内执行

    fast_started = time.monotonic()
    fast = gateway.open(env.worktree_id, "fast.txt", "write")
    fast_elapsed = time.monotonic() - fast_started
    assert fast.handle_id
    assert fast_elapsed < 0.35  # 不被慢请求阻塞(跨工作树并行)

    slow_thread.join(timeout=5)
    assert slow_results
    assert time.monotonic() - slow_started >= 0.3  # 慢请求确实耗时(执行交错)


def test_request_timeout_maps_to_gateway_timeout_and_thread_survives(env: _Env) -> None:
    validator = FakeValidator(open_delays={"stuck.txt": 0.5})
    gateway = _make_gateway(env, validator, queue_wait_timeout=0.2)

    with pytest.raises(AsgsError) as error:
        gateway.open(env.worktree_id, "stuck.txt", "write")
    assert error.value.code is ErrorCode.FILE_GATEWAY_TIMEOUT
    assert error.value.details["worktree_id"] == str(env.worktree_id)

    time.sleep(0.6)  # 等挂起请求完成,队列清空
    result = gateway.open(env.worktree_id, "ok.txt", "write")
    assert result.handle_id


def test_init_time_is_not_charged_against_wait_budget(env: _Env) -> None:
    validator = FakeValidator(build_delay=0.4)
    gateway = _make_gateway(env, validator, queue_wait_timeout=0.2)
    (env.project_root / "a.txt").write_text("x", encoding="utf-8")

    started = time.monotonic()
    result = gateway.open(env.worktree_id, "a.txt", "read")
    # init 0.4s 单独计时:0.2s 预算只覆盖队列等待,首请求不超时
    assert result.handle_id
    assert time.monotonic() - started < 0.8
    assert validator.build_calls == 1


def test_init_failure_maps_to_init_failed_and_retries(env: _Env) -> None:
    validator = FakeValidator(fail_build=AsgsError(ErrorCode.FILE_GATEWAY_INIT_FAILED, "boom"))
    gateway = _make_gateway(env, validator)

    with pytest.raises(AsgsError) as error:
        gateway.open(env.worktree_id, "a.txt", "read")
    assert error.value.code is ErrorCode.FILE_GATEWAY_INIT_FAILED
    assert error.value.details["worktree_id"] == str(env.worktree_id)
    assert gateway.thread_count() == 0  # 线程不建立

    # 下次请求再次尝试初始化
    with pytest.raises(AsgsError) as error:
        gateway.open(env.worktree_id, "a.txt", "read")
    assert error.value.code is ErrorCode.FILE_GATEWAY_INIT_FAILED
    assert validator.build_calls == 2


def test_unknown_worktree_maps_to_init_failed(env: _Env) -> None:
    validator = FakeValidator()
    gateway = _make_gateway(env, validator)

    with pytest.raises(AsgsError) as error:
        gateway.open(uuid4(), "a.txt", "read")
    assert error.value.code is ErrorCode.FILE_GATEWAY_INIT_FAILED
    assert validator.build_calls == 0  # catalog 复核先于线程构造


def test_crash_self_heals_with_rebuilt_thread(env: _Env) -> None:
    validator = FakeValidator()
    created: list[GatewayThread] = []

    class CrashingThread(GatewayThread):
        def _request_loop(self) -> None:
            raise RuntimeError("injected thread crash")

    def factory(**kwargs: Any) -> GatewayThread:
        thread = CrashingThread(**kwargs) if not created else GatewayThread(**kwargs)
        created.append(thread)
        return thread

    gateway = _make_gateway(env, validator, thread_factory=factory, queue_wait_timeout=0.5)
    (env.project_root / "a.txt").write_text("x", encoding="utf-8")

    # 线程启动即崩:该请求映射 UNAVAILABLE(未处理请求在退出时被 drain)
    with pytest.raises(AsgsError) as error:
        gateway.open(env.worktree_id, "a.txt", "read")
    assert error.value.code is ErrorCode.FILE_GATEWAY_UNAVAILABLE
    assert created[0].dead
    assert not created[0].is_alive()

    # 下次请求:get() 发现 dead → 移除重建 → 成功(客户端无感)
    result = gateway.open(env.worktree_id, "a.txt", "read")
    assert result.handle_id
    assert len(created) == 2
    assert not created[1].dead
    assert created[1].ident != created[0].ident
    assert validator.build_calls == 2


def test_io_error_maps_and_marks_handle_closed_thread_survives(env: _Env) -> None:
    validator = FakeValidator()
    created: list[GatewayThread] = []
    gateway = _make_gateway(env, validator, thread_factory=_recording_factory(created))
    (env.project_root / "a.txt").write_text("hello", encoding="utf-8")

    handle = gateway.open(env.worktree_id, "a.txt", "read")
    os.close(validator.opened[0][0])  # 外部关闭 fd → 模拟 fd 失效

    with pytest.raises(AsgsError) as error:
        gateway.read(env.worktree_id, handle.handle_id, 5)
    assert error.value.code is ErrorCode.FILE_IO_ERROR
    assert error.value.details["errno"] is not None
    assert created[0].handles[handle.handle_id].state == "closed"
    assert created[0].is_alive()  # 线程存活

    # 后续请求正常
    reopened = gateway.open(env.worktree_id, "b.txt", "write")
    assert reopened.handle_id


def test_read_semantics_use_opened_fd(env: _Env) -> None:
    validator = FakeValidator()
    gateway = _make_gateway(env, validator)
    (env.project_root / "a.txt").write_text("hello world", encoding="utf-8")

    handle = gateway.open(env.worktree_id, "a.txt", "read")
    assert gateway.read(env.worktree_id, handle.handle_id, 5) == b"hello"
    # 顺序读从 fd 当前偏移继续
    assert gateway.read(env.worktree_id, handle.handle_id, 100) == b" world"
    gateway.close(env.worktree_id, handle.handle_id)


def test_read_above_limit_maps_to_file_too_large(env: _Env) -> None:
    validator = FakeValidator()
    gateway = _make_gateway(env, validator, max_read_size=16)
    (env.project_root / "a.txt").write_text("x", encoding="utf-8")

    handle = gateway.open(env.worktree_id, "a.txt", "read")
    with pytest.raises(AsgsError) as error:
        gateway.read(env.worktree_id, handle.handle_id, 17)
    assert error.value.code is ErrorCode.FILE_TOO_LARGE


def test_read_non_utf8_maps_to_decode_error(env: _Env) -> None:
    validator = FakeValidator()
    gateway = _make_gateway(env, validator)
    (env.project_root / "bin.dat").write_bytes(b"\xff\xfe\x00binary")

    handle = gateway.open(env.worktree_id, "bin.dat", "read")
    with pytest.raises(AsgsError) as error:
        gateway.read(env.worktree_id, handle.handle_id, 32)
    assert error.value.code is ErrorCode.FILE_DECODE_ERROR


def test_write_persists_content_through_fd(env: _Env) -> None:
    validator = FakeValidator()
    gateway = _make_gateway(env, validator)

    handle = gateway.open(env.worktree_id, "new.txt", "write")
    assert handle.size == 0
    payload = b"payload bytes"
    assert gateway.write(env.worktree_id, handle.handle_id, payload) == len(payload)
    gateway.close(env.worktree_id, handle.handle_id)
    assert (env.project_root / "new.txt").read_bytes() == payload


def test_write_mode_truncates_on_open(env: _Env) -> None:
    validator = FakeValidator()
    gateway = _make_gateway(env, validator)
    (env.project_root / "t.txt").write_text("old content", encoding="utf-8")

    handle = gateway.open(env.worktree_id, "t.txt", "write")
    assert handle.size == 0  # 打开即截断
    gateway.write(env.worktree_id, handle.handle_id, b"new")
    gateway.close(env.worktree_id, handle.handle_id)
    assert (env.project_root / "t.txt").read_bytes() == b"new"


def test_shutdown_joins_threads_and_closes_every_fd(env: _Env, monkeypatch: Any) -> None:
    validator = FakeValidator()
    created: list[GatewayThread] = []
    gateway = _make_gateway(env, validator, thread_factory=_recording_factory(created))
    other_wid, other_root = _add_worktree(env)

    # 打补丁前完成全部 io 写盘,此后只有网关会 close fd
    (other_root / "x.txt").write_text("x", encoding="utf-8")
    closes: list[int] = []
    real_close = os.close

    def recording_close(fd: int) -> None:
        closes.append(fd)
        real_close(fd)

    monkeypatch.setattr(os, "close", recording_close)

    first = gateway.open(env.worktree_id, "a.txt", "write")
    second = gateway.open(env.worktree_id, "b.txt", "write")
    other = gateway.open(other_wid, "x.txt", "read")
    gateway.close(env.worktree_id, second.handle_id)

    gateway.shutdown()
    for thread in created:
        assert not thread.is_alive()
    # close 计数 == open 计数:每个网关打开的 fd 恰好关闭一次(无泄漏、无双重关闭)
    opened_fds = [fd for fd, _ in validator.opened]
    assert sorted(closes) == sorted(opened_fds)
    for fd in opened_fds:
        _assert_fd_closed(fd)
    assert other.handle_id
    assert first.handle_id


def test_catalog_removal_destroys_thread_and_revokes_handles(env: _Env) -> None:
    validator = FakeValidator()
    created: list[GatewayThread] = []
    gateway = _make_gateway(env, validator, thread_factory=_recording_factory(created))

    handle = gateway.open(env.worktree_id, "a.txt", "write")
    opened_fd = validator.opened[0][0]
    assert gateway.thread_count() == 1

    # 工作树从 catalog 移除(§8-6 目录移除近似:请求时复核)
    _write_catalog(env.catalog_path, env.project_id, {})
    with pytest.raises(AsgsError) as error:
        gateway.open(env.worktree_id, "a.txt", "write")
    assert error.value.code is ErrorCode.FILE_GATEWAY_UNAVAILABLE
    assert gateway.thread_count() == 0  # 线程已销毁

    created[0].join(timeout=5)
    assert created[0].handles[handle.handle_id].state == "revoked"
    _assert_fd_closed(opened_fd)


def test_errors_carry_worktree_id_in_details(env: _Env) -> None:
    validator = FakeValidator()
    gateway = _make_gateway(env, validator)

    with pytest.raises(AsgsError) as error:
        gateway.read(env.worktree_id, "missing", 1)
    raised = error.value
    assert isinstance(raised, AsgsError)
    assert raised.code is ErrorCode.FILE_HANDLE_INVALID
    assert raised.details["worktree_id"] == str(env.worktree_id)
    assert str(raised)  # message 非空
