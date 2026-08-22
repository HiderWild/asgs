"""Per-worktree governed file access: registry, gateway threads, handles, lifecycle.

The file gateway is the single controlled entry point for agent file I/O in the
ASGS MCP process (design ``docs/superpowers/specs/2026-08-16-asgs-file-gateway-design.md``,
implementation plan ``2026-08-16-file-gateway-implementation.md`` Task 1).  This
module implements the gateway core:

- ``FileGateway``: process-level registry mapping ``worktree_id`` to one
  ``GatewayThread`` per worktree, with lazy initialization (any request
  triggers thread creation; binding does not), idle destruction, crash
  self-healing, and ``shutdown``.
- ``GatewayThread``: one FIFO request queue per worktree; requests execute
  serially within the worktree and in parallel across worktrees; handles are
  swept when idle, revoked with an explicit ``os.close`` on every path
  (sweep, close, thread destruction).
- Handle protocol: opaque ``secrets.token_urlsafe(16)`` tokens mapped to
  in-thread capability objects carrying the opened fd.
- ``PathValidator`` protocol: the injection point consumed by this module.
  Membership validation is deliberately NOT implemented here -- the real
  implementation lands in ``membership.py`` (plan T2).  Unit tests inject an
  inline fake validator that opens real file descriptors without membership
  checks.

Error mapping follows spec section 3.5: every ``FILE_*`` error is raised as
``AsgsError`` with ``details`` carrying ``worktree_id`` so the MCP layer can
forward it through ``domain_error_result`` unchanged.

Mechanical extensions over the plan's signature blocks, all documented here:

- ``FileGatewayRequest.payload`` carries the op arguments (``rel_path``/``mode``
  for open, ``limit`` for read, ``content`` for write); ``result`` carries the
  response.  ``done`` is the completion event.  Without these the request
  envelope could not move arguments through the FIFO queue.
- ``GatewayThread.sweep_interval`` controls the idle sweep tick (plan fixes no
  numeric value; 30 s keeps handle revocation prompt without busy waiting).
- ``GatewayThread.max_read_size`` makes the single-read cap injectable for
  tests (spec section 8.6 marks 8 MiB an experience value).
- ``GatewayThread.on_exit`` notifies the registry when the thread exits so the
  registry entry is removed immediately; the first request after a destroy
  reports ``FILE_GATEWAY_UNAVAILABLE`` and the following request lazily
  rebuilds (spec section 3.5 retry semantics).
- ``FileGateway`` holds the same timeout/resource parameters and forwards them
  to every thread it creates.
"""

from __future__ import annotations

import dataclasses
import os
import queue
import secrets
import sys
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol, cast
from uuid import UUID, uuid4

from asgs.errors import AsgsError, ErrorCode
from asgs.mcp.config import ExactRoot
from asgs.project import ProjectContext
from asgs.visualization.git_snapshot import GitRunner, _run_git
from asgs.workspaces import WorkspaceCatalog

_DEFAULT_MAX_READ_SIZE = 8 * 1024 * 1024  # 单次读上限(经验值,spec §8.6)
_DEFAULT_IDLE_TIMEOUT = 600.0  # 线程空闲销毁(§7-4 裁决:10 分钟)
_DEFAULT_HANDLE_TIMEOUT = 300.0  # 句柄空闲撤销(§7-4 裁决:5 分钟)
_DEFAULT_QUEUE_WAIT_TIMEOUT = 30.0  # 客户端队列等待预算(§7-4 裁决:30 秒)
_DEFAULT_MAX_HANDLES = 64  # 每线程句柄上限(经验值,spec §8.6)
_DEFAULT_SWEEP_INTERVAL = 30.0  # 句柄惰性清扫 tick(与空闲检查同粒度)
_SHUTDOWN_JOIN_TIMEOUT = 30.0

__all__ = [
    "FileGateway",
    "FileGatewayRequest",
    "FileHandle",
    "FileOpenResult",
    "GatewayThread",
    "PathValidator",
]


def _gateway_error(
    code: ErrorCode, message: str, *, worktree_id: UUID, **details: object
) -> AsgsError:
    """Create the stable domain error carrying the routing worktree id."""
    return AsgsError(code, message, details={"worktree_id": str(worktree_id), **details})


@dataclass
class FileGatewayRequest:
    """Internal request envelope (spec section 5.1): the only cross-thread form.

    ``payload`` carries the op arguments, ``result`` the response (a value, or
    an ``AsgsError`` instance on failure), and ``done`` the completion event.
    The envelope is defined in v1 so v1.5 auditing is a pure envelope dump
    with zero DTO changes.  It is deliberately mutable: the gateway thread sets
    ``result`` and ``done`` after processing (the plan's frozen form could not
    carry the response back through the same object).
    """

    worktree_id: UUID
    op: Literal["open", "read", "write", "close"]
    handle_id: str | None
    request_id: str
    payload: dict[str, object] | None = None
    result: object | None = None
    done: threading.Event = field(default_factory=threading.Event)


@dataclass(frozen=True)
class FileOpenResult:
    """Successful ``open`` response: opaque handle token and open-time size."""

    handle_id: str
    size: int


@dataclass(frozen=True)
class FileHandle:
    """One open capability inside the owning gateway thread."""

    handle_id: str  # 不透明 token(secrets.token_urlsafe(16),约 128 bit 熵)
    thread_id: int  # 归属网关线程(路由校验)
    target: Path  # 打开时已解析并校验的绝对路径(固定)
    mode: Literal["read", "write"]
    opened_fd: int  # 操作走 fd(不按路径重开)
    last_used: float  # monotonic;惰性清扫用
    state: Literal["open", "closed", "revoked"]


class PathValidator(Protocol):
    """Validation contract consumed by T1; implemented by T2 ``membership.py``.

    Injected at construction (the ``GitRunner`` precedent).  ``MemberSet`` is
    opaque to this module: T1 never inspects it, T2 defines the dataclass.
    """

    def build_member_set(
        self,
        *,
        worktree_root: Path,
        fixed_root: ProjectContext,
        catalog: WorkspaceCatalog,
    ) -> object: ...

    def validate_and_open(
        self,
        member_set: object,
        worktree_root: Path,
        rel_path: str,
        mode: Literal["read", "write"],
    ) -> tuple[int, Path]: ...


class GatewayThread(threading.Thread):
    """One worktree's gateway thread: member set + FIFO queue + handle table.

    Initialization runs in the constructor (on the requesting thread) and
    fails by raising; the registry maps the failure to
    ``FILE_GATEWAY_INIT_FAILED`` without creating an entry.  The request loop
    processes the FIFO queue serially (one thread per worktree is the
    domain-serial concurrency model); each request is wrapped in try/except so
    a failing request never kills the thread.  An exception escaping the loop
    marks the thread ``dead`` (crash self-healing: the registry removes and
    rebuilds on the next request) and the finally block revokes every handle
    with an explicit ``os.close`` before exiting.
    """

    def __init__(
        self,
        *,
        worktree_id: UUID,
        workspace_root: Path,
        fixed_root: ProjectContext,
        catalog: WorkspaceCatalog,
        validator: PathValidator,
        idle_timeout: float = _DEFAULT_IDLE_TIMEOUT,
        handle_timeout: float = _DEFAULT_HANDLE_TIMEOUT,
        queue_wait_timeout: float = _DEFAULT_QUEUE_WAIT_TIMEOUT,
        max_handles: int = _DEFAULT_MAX_HANDLES,
        sweep_interval: float = _DEFAULT_SWEEP_INTERVAL,
        max_read_size: int = _DEFAULT_MAX_READ_SIZE,
        run_git: GitRunner = _run_git,
        on_exit: Callable[[GatewayThread], None] | None = None,
    ) -> None:
        super().__init__(daemon=True, name=f"asgs-file-gateway-{worktree_id}")
        self.worktree_id = worktree_id
        self.dead = False
        self._workspace_root = Path(workspace_root)
        self._fixed_root = fixed_root
        self._catalog = catalog
        self._validator = validator
        self._idle_timeout = idle_timeout
        self._handle_timeout = handle_timeout
        self._queue_wait_timeout = queue_wait_timeout  # 客户端等待预算(注册表侧使用,签名一致性保留)
        self._max_handles = max_handles
        self._sweep_interval = sweep_interval
        self._max_read_size = max_read_size
        self._run_git = run_git  # git 执行由 validator 内部完成;签名与计划一致保留
        self._on_exit = on_exit
        self._handles: dict[str, FileHandle] = {}
        self._queue: queue.Queue[FileGatewayRequest | None] = queue.Queue()
        # 初始化在构造内完成:成员集快照捕获失败即抛(注册表映射 INIT_FAILED)。
        self._member_set: object = validator.build_member_set(
            worktree_root=self._workspace_root,
            fixed_root=fixed_root,
            catalog=catalog,
        )

    @property
    def handles(self) -> dict[str, FileHandle]:
        """Snapshot of the handle table (open plus revoked records), for tests and diagnostics."""
        return dict(self._handles)

    def enqueue(self, request: FileGatewayRequest) -> None:
        """Append one request to the FIFO queue (registry submit path)."""
        self._queue.put(request)

    def request_stop(self) -> None:
        """Ask the thread to exit after the queue drains (shutdown / destroy path)."""
        self._queue.put(None)

    def run(self) -> None:
        try:
            self._request_loop()
        except BaseException:
            self.dead = True
            sys.stderr.write(
                f"asgs file gateway thread for worktree {self.worktree_id} crashed:\n"
                f"{traceback.format_exc()}\n"
            )
        finally:
            self._finalize()

    def _request_loop(self) -> None:
        idle_since = time.monotonic()
        while True:
            try:
                item = self._queue.get(timeout=min(self._idle_timeout, self._sweep_interval))
            except queue.Empty:
                self._sweep_handles()
                if time.monotonic() - idle_since >= self._idle_timeout:
                    return  # 空闲销毁:队内请求已全部完成
                continue
            if item is None:
                return  # shutdown / destroy 哨兵
            idle_since = time.monotonic()
            self._sweep_handles()
            self._handle_request(item)

    def _handle_request(self, request: FileGatewayRequest) -> None:
        """Run one request; errors map to codes, never kill the thread."""
        try:
            self._execute(request)
        except AsgsError as error:
            request.result = error
        except UnicodeDecodeError as error:
            # 兜底:解码失败统一 FILE_DECODE_ERROR(读 op 内已显式映射)
            request.result = _gateway_error(
                ErrorCode.FILE_DECODE_ERROR,
                "File content is not valid UTF-8.",
                worktree_id=self.worktree_id,
                reason=str(error),
            )
        except OSError as error:
            # fd 操作失败 → FILE_IO_ERROR(errno)+ 句柄标记 closed
            request.result = _gateway_error(
                ErrorCode.FILE_IO_ERROR,
                "File gateway I/O operation failed.",
                worktree_id=self.worktree_id,
                errno=error.errno,
            )
            if request.handle_id is not None:
                self._mark_handle_closed(request.handle_id)
        except Exception as error:
            # 未知异常:不吞也不带崩线程——记录 stderr,请求级错误,线程存活
            sys.stderr.write(
                f"asgs file gateway request {request.request_id} failed:\n"
                f"{traceback.format_exc()}\n"
            )
            request.result = _gateway_error(
                ErrorCode.FILE_IO_ERROR,
                "File gateway request failed with an internal error.",
                worktree_id=self.worktree_id,
                internal=True,
                reason=f"{type(error).__name__}: {error}",
            )
        finally:
            request.done.set()

    def _execute(self, request: FileGatewayRequest) -> None:
        op = request.op
        if op == "open":
            request.result = self._op_open(request)
        elif op == "read":
            request.result = self._op_read(request)
        elif op == "write":
            request.result = self._op_write(request)
        elif op == "close":
            self._op_close(request)
        else:
            raise ValueError(f"unknown file gateway op: {op!r}")

    def _op_open(self, request: FileGatewayRequest) -> FileOpenResult:
        payload = request.payload or {}
        rel_path = cast(str, payload["rel_path"])
        mode = cast(Literal["read", "write"], payload["mode"])
        open_count = sum(1 for handle in self._handles.values() if handle.state == "open")
        if open_count >= self._max_handles:
            raise _gateway_error(
                ErrorCode.FILE_HANDLE_LIMIT,
                "File handle limit reached for this worktree; close a handle first.",
                worktree_id=self.worktree_id,
                max_handles=self._max_handles,
            )
        try:
            fd, resolved = self._validator.validate_and_open(
                self._member_set, self._workspace_root, rel_path, mode
            )
        except AsgsError as error:
            # 校验错误补 worktree_id + rel_path(错误映射表:越界/不存在均带细节)
            details = dict(error.details) if isinstance(error.details, dict) else {}
            details.setdefault("worktree_id", str(self.worktree_id))
            details.setdefault("rel_path", rel_path)
            raise AsgsError(error.code, str(error), details=details) from None
        handle_id = secrets.token_urlsafe(16)
        handle = FileHandle(
            handle_id=handle_id,
            thread_id=self.ident or 0,
            target=resolved,
            mode=mode,
            opened_fd=fd,
            last_used=time.monotonic(),
            state="open",
        )
        self._handles[handle_id] = handle
        return FileOpenResult(handle_id=handle_id, size=os.fstat(fd).st_size)

    def _op_read(self, request: FileGatewayRequest) -> bytes:
        handle = self._require_open_handle(request.handle_id, mode="read")
        limit = cast(int, (request.payload or {})["limit"])
        if limit > self._max_read_size:
            raise _gateway_error(
                ErrorCode.FILE_TOO_LARGE,
                "Single read exceeds the maximum size; split the read into smaller requests.",
                worktree_id=self.worktree_id,
                limit=limit,
                max_read_size=self._max_read_size,
            )
        try:
            data = os.read(handle.opened_fd, limit)
        except OSError as error:
            self._mark_handle_closed(handle.handle_id)
            raise _gateway_error(
                ErrorCode.FILE_IO_ERROR,
                "File gateway read failed.",
                worktree_id=self.worktree_id,
                errno=error.errno,
            ) from None
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            # 稳定可重试:句柄保持 open(spec §3.5)
            raise _gateway_error(
                ErrorCode.FILE_DECODE_ERROR,
                "File content is not valid UTF-8.",
                worktree_id=self.worktree_id,
            ) from None
        self._refresh_handle(handle.handle_id)
        return data

    def _op_write(self, request: FileGatewayRequest) -> int:
        handle = self._require_open_handle(request.handle_id, mode="write")
        content = cast(bytes, (request.payload or {})["content"])
        try:
            written = os.write(handle.opened_fd, content)
        except OSError as error:
            self._mark_handle_closed(handle.handle_id)
            raise _gateway_error(
                ErrorCode.FILE_IO_ERROR,
                "File gateway write failed.",
                worktree_id=self.worktree_id,
                errno=error.errno,
            ) from None
        self._refresh_handle(handle.handle_id)
        return written

    def _op_close(self, request: FileGatewayRequest) -> None:
        handle = self._require_open_handle(request.handle_id, mode=None)
        self._revoke_handle(handle.handle_id, final_state="closed")

    def _require_open_handle(
        self,
        handle_id: str | None,
        *,
        mode: Literal["read", "write"] | None,
    ) -> FileHandle:
        if handle_id is None:
            raise _gateway_error(
                ErrorCode.FILE_HANDLE_INVALID,
                "File handle is required.",
                worktree_id=self.worktree_id,
            )
        handle = self._handles.get(handle_id)
        if handle is None or handle.state != "open":
            raise _gateway_error(
                ErrorCode.FILE_HANDLE_INVALID,
                "File handle is invalid or no longer open; open the file again.",
                worktree_id=self.worktree_id,
                handle_id=handle_id,
            )
        if mode is not None and handle.mode != mode:
            raise _gateway_error(
                ErrorCode.FILE_HANDLE_INVALID,
                "File handle mode does not match the operation; open the file again.",
                worktree_id=self.worktree_id,
                handle_id=handle_id,
                mode=handle.mode,
            )
        return handle

    def _refresh_handle(self, handle_id: str) -> None:
        handle = self._handles.get(handle_id)
        if handle is not None and handle.state == "open":
            self._handles[handle_id] = dataclasses.replace(handle, last_used=time.monotonic())

    def _mark_handle_closed(self, handle_id: str) -> None:
        """FILE_IO_ERROR 后置 closed:关闭 fd 并保留记录(避免 fd 泄漏与重复 close)。"""
        handle = self._handles.get(handle_id)
        if handle is None or handle.state != "open":
            return
        self._revoke_handle(handle_id, final_state="closed")

    def _revoke_handle(self, handle_id: str, *, final_state: Literal["closed", "revoked"]) -> None:
        """撤销唯一实现:state 更新与 os.close(fd) 同一临界区(本线程是句柄表唯一访问者)。"""
        handle = self._handles.get(handle_id)
        if handle is None or handle.state != "open":
            return
        try:
            os.close(handle.opened_fd)
        except OSError:
            pass  # fd 已失效(如外部关闭):撤销语义不变
        self._handles[handle_id] = dataclasses.replace(handle, state=final_state)

    def _sweep_handles(self) -> None:
        """惰性清扫:超过句柄空闲时限的 open 句柄全部撤销(每 tick 与每请求前)。"""
        now = time.monotonic()
        for handle_id, handle in list(self._handles.items()):
            if handle.state == "open" and now - handle.last_used > self._handle_timeout:
                self._revoke_handle(handle_id, final_state="revoked")

    def _finalize(self) -> None:
        """退出路径:未处理请求标记 UNAVAILABLE,全量撤销句柄,通知注册表移除条目。"""
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is not None:
                item.result = _gateway_error(
                    ErrorCode.FILE_GATEWAY_UNAVAILABLE,
                    "File gateway thread exited before processing the request; retry.",
                    worktree_id=self.worktree_id,
                )
                item.done.set()
        for handle_id, handle in list(self._handles.items()):
            if handle.state == "open":
                self._revoke_handle(handle_id, final_state="revoked")
        if self._on_exit is not None:
            self._on_exit(self)


class FileGateway:
    """Process-level registry: ``worktree_id`` -> ``GatewayThread``.

    Lifecycle: threads are created lazily by the first request (spec section
    3.2 triggers A/B both land on ``get``; binding never triggers), destroyed
    after ``idle_timeout`` of queue silence, and rebuilt transparently after a
    crash.  A destroyed thread's first request reports
    ``FILE_GATEWAY_UNAVAILABLE`` (the client retries; the retry triggers the
    lazy rebuild).  Requests wait at most ``queue_wait_timeout`` for the
    thread's result; thread initialization time is not charged against that
    budget (spec section 7-4).
    """

    def __init__(
        self,
        *,
        catalog_path: Path,
        fixed_root: ExactRoot,
        validator: PathValidator,
        run_git: GitRunner = _run_git,
        thread_factory: Callable[..., GatewayThread] = GatewayThread,
        idle_timeout: float = _DEFAULT_IDLE_TIMEOUT,
        handle_timeout: float = _DEFAULT_HANDLE_TIMEOUT,
        queue_wait_timeout: float = _DEFAULT_QUEUE_WAIT_TIMEOUT,
        max_handles: int = _DEFAULT_MAX_HANDLES,
        sweep_interval: float = _DEFAULT_SWEEP_INTERVAL,
        max_read_size: int = _DEFAULT_MAX_READ_SIZE,
    ) -> None:
        self._catalog_path = Path(catalog_path)
        self._fixed_root = fixed_root
        self._validator = validator
        self._run_git = run_git
        self._thread_factory = thread_factory
        self._idle_timeout = idle_timeout
        self._handle_timeout = handle_timeout
        self._queue_wait_timeout = queue_wait_timeout
        self._max_handles = max_handles
        self._sweep_interval = sweep_interval
        self._max_read_size = max_read_size
        self._catalog = WorkspaceCatalog(self._catalog_path)
        self._fixed_context_cache: ProjectContext | None = None
        self._lock = threading.Lock()
        self._threads: dict[UUID, GatewayThread] = {}
        self._destroyed: set[UUID] = set()

    def thread_count(self) -> int:
        """Number of registered gateway threads (zero-start overhead assertion)."""
        with self._lock:
            return len(self._threads)

    def open(
        self, worktree_id: UUID, rel_path: str, mode: Literal["read", "write"]
    ) -> FileOpenResult:
        result = self._submit(worktree_id, "open", None, {"rel_path": rel_path, "mode": mode})
        return cast(FileOpenResult, result)

    def read(self, worktree_id: UUID, handle_id: str, limit: int) -> bytes:
        result = self._submit(worktree_id, "read", handle_id, {"limit": limit})
        return cast(bytes, result)

    def write(self, worktree_id: UUID, handle_id: str, content: bytes) -> int:
        result = self._submit(worktree_id, "write", handle_id, {"content": content})
        return cast(int, result)

    def close(self, worktree_id: UUID, handle_id: str) -> None:
        self._submit(worktree_id, "close", handle_id, None)

    def shutdown(self) -> None:
        """Process exit: stop and join every thread; each revokes and closes all fds."""
        with self._lock:
            threads = list(self._threads.values())
            self._threads.clear()
        for thread in threads:
            thread.request_stop()
        for thread in threads:
            thread.join(timeout=_SHUTDOWN_JOIN_TIMEOUT)

    def _fixed_context(self) -> ProjectContext:
        """Cached fixed-root context (the process's configured root never changes)."""
        cached = self._fixed_context_cache
        if cached is None:
            cached = self._fixed_root.open()
            self._fixed_context_cache = cached
        return cached

    def _submit(
        self,
        worktree_id: UUID,
        op: Literal["open", "read", "write", "close"],
        handle_id: str | None,
        payload: dict[str, object] | None,
    ) -> object:
        request = FileGatewayRequest(
            worktree_id=worktree_id,
            op=op,
            handle_id=handle_id,
            request_id=uuid4().hex,
            payload=payload,
        )
        thread = self._get_or_create(worktree_id)
        self._verify_workspace_present(worktree_id)
        thread.enqueue(request)
        if not request.done.wait(self._queue_wait_timeout):
            if thread.dead or not thread.is_alive():
                # 竞态窗口:线程在请求入队后退出 → UNAVAILABLE(客户端重试触发懒初始化)
                raise _gateway_error(
                    ErrorCode.FILE_GATEWAY_UNAVAILABLE,
                    "File gateway thread is unavailable; retry the request to re-initialize.",
                    worktree_id=worktree_id,
                )
            raise _gateway_error(
                ErrorCode.FILE_GATEWAY_TIMEOUT,
                "File gateway request timed out; retry the request.",
                worktree_id=worktree_id,
            )
        result = request.result
        if isinstance(result, AsgsError):
            raise result
        return result

    def _verify_workspace_present(self, worktree_id: UUID) -> None:
        """Catalog-removal approximation (plan section 8-6): destroy on request-time check failure."""
        try:
            fixed_context = self._fixed_context()
            self._catalog.get(fixed_context.manifest.project_id, worktree_id)
        except AsgsError as error:
            self._destroy_thread(worktree_id)
            raise _gateway_error(
                ErrorCode.FILE_GATEWAY_UNAVAILABLE,
                "File gateway workspace is no longer available; retry the request.",
                worktree_id=worktree_id,
                reason=f"{error.code.value}: {error}",
            ) from None

    def _destroy_thread(self, worktree_id: UUID) -> None:
        """Remove the registry entry and ask the thread to exit (its exit revokes all handles)."""
        with self._lock:
            thread = self._threads.pop(worktree_id, None)
            self._destroyed.discard(worktree_id)
        if thread is not None:
            thread.request_stop()

    def _get_or_create(self, worktree_id: UUID) -> GatewayThread:
        with self._lock:
            thread = self._threads.get(worktree_id)
            if thread is not None:
                if thread.dead:
                    # 崩溃自愈:移除并透明重建,客户端无感
                    del self._threads[worktree_id]
                    return self._create_locked(worktree_id)
                if not thread.is_alive():
                    # 空闲销毁与注册表清理之间的竞态窗口:按销毁处理
                    # (不设 tombstone:on_exit 回调已移除条目并置 tombstone 的情形走缺失分支)
                    del self._threads[worktree_id]
                    raise _gateway_error(
                        ErrorCode.FILE_GATEWAY_UNAVAILABLE,
                        "File gateway thread has been destroyed; retry the request.",
                        worktree_id=worktree_id,
                    )
                return thread
            if worktree_id in self._destroyed:
                # 销毁后首个请求:报告 UNAVAILABLE,重试触发懒初始化重建
                self._destroyed.discard(worktree_id)
                raise _gateway_error(
                    ErrorCode.FILE_GATEWAY_UNAVAILABLE,
                    "File gateway thread has been destroyed; retry the request.",
                    worktree_id=worktree_id,
                )
            return self._create_locked(worktree_id)

    def _create_locked(self, worktree_id: UUID) -> GatewayThread:
        try:
            fixed_context = self._fixed_context()
        except (AsgsError, OSError) as error:
            raise _init_failed(worktree_id, error) from None
        try:
            workspace = self._catalog.get(fixed_context.manifest.project_id, worktree_id)
        except AsgsError as error:
            raise _init_failed(worktree_id, error) from None
        try:
            thread = self._thread_factory(
                worktree_id=worktree_id,
                workspace_root=workspace.root,
                fixed_root=fixed_context,
                catalog=self._catalog,
                validator=self._validator,
                idle_timeout=self._idle_timeout,
                handle_timeout=self._handle_timeout,
                queue_wait_timeout=self._queue_wait_timeout,
                max_handles=self._max_handles,
                sweep_interval=self._sweep_interval,
                max_read_size=self._max_read_size,
                run_git=self._run_git,
                on_exit=self._on_thread_exit,
            )
        except AsgsError as error:
            raise _init_failed(worktree_id, error) from None
        except Exception as error:
            raise _init_failed(worktree_id, error) from None
        thread.start()
        self._threads[worktree_id] = thread
        return thread

    def _on_thread_exit(self, thread: GatewayThread) -> None:
        """Registry entry removal on thread exit; destroyed threads get a one-shot tombstone."""
        with self._lock:
            if self._threads.get(thread.worktree_id) is thread:
                del self._threads[thread.worktree_id]
                if not thread.dead:
                    self._destroyed.add(thread.worktree_id)


def _init_failed(worktree_id: UUID, cause: BaseException) -> AsgsError:
    """Map every initialization failure to FILE_GATEWAY_INIT_FAILED with the cause."""
    return AsgsError(
        ErrorCode.FILE_GATEWAY_INIT_FAILED,
        "File gateway thread initialization failed.",
        details={
            "worktree_id": str(worktree_id),
            "reason": f"{type(cause).__name__}: {cause}",
        },
    )
