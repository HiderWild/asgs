# ASGS

`asgs` is the repository-native Agent State Governance System. YAML records and
Git are its sources of truth; the project does not replace them with an SQL
store.

## Install the Plan 1 CLI

From this checkout:

```powershell
uv tool install --editable .
asgs --version
```

The expected version for this checkpoint is `asgs 0.2.0`.

## Project manifest

Put `.asgs.yaml` at the Git project root. Paths stored in the manifest are
repository-relative:

```yaml
schema: asgs-project/v1
project_id: 3f4d88c0-9b8f-4d3c-a36e-02e5a90ba517
project_name: example
state_root: .agent-state
engine_version: 0.2.0
registry_revision: 1
```

The state root must contain the registry and records accepted by the Plan 1
schemas. Commands discover `.asgs.yaml` upward from the current directory, or
you can pass `--project-root PATH` before the command.

## Read commands

Attach the current checkout to the machine-local workspace catalog:

```powershell
asgs workspace attach --json
```

Read status, query cards, inspect lineage, search record text, and audit legacy
adoption:

```powershell
asgs status --json
asgs query --type task --where status:eq:active --select id --select summary --json
asgs node task.example --json
asgs explore "Example" --limit 10 --json
asgs audit adoption --json
asgs audit adoption --json --output ..\reports\asgs-adoption.json
```

JSON is UTF-8, LF-terminated, and deterministic for the same loaded snapshot.
A domain error is emitted as a JSON object and exits with code `2`, for example:

```json
{"details":{"record_id":"missing.record"},"error":"RECORD_NOT_FOUND","message":"ASGS record not found.","ok":false}
```

## MCP server

Install the locked dependencies and start the MCP server from the checkout to
serve:

```powershell
uv sync
uv run asgs-mcp --project-root . --actor local-agent --transport stdio
```

The process serves exactly one project root. Treat `--project-root`, the
workspace catalog, `--actor`, the Git checkout identity, and `--transport` as
process-fixed; restart the server to change any of them. If
`--workspace-catalog PATH` is omitted, ASGS uses the platform-specific user
state directory and a `workspaces.yaml` file. An explicit catalog path must be
outside the project root.

`--pwd PATH` (or the `ASGS_PWD` environment variable) declares the working
directory the process binds to: the path must belong to the configured
repository (its absolute common git dir must match), and the bound worktree
then defaults the cross-worktree addressing of `asgs_worktree_query` whenever
no explicit `worktree_id` is given. Without a binding, `asgs_worktree_query`
requires an explicit enumerated worktree id.

`--agent-type TYPE` (or the `ASGS_AGENT_TYPE` environment variable) declares
the process agent type (`explorer`, `planner`, or `executor`; default
`explorer`). The declaration is connection metadata recorded in the target
worktree's local audit log and never gates permissions; call
`asgs_agent_declare` to change it mid-process.

Call `asgs_workspace_attach` before any create, update, delete, or recovery
operation. Record deletion is destructive. Supplying a stable `request_id` to
a create, update, or delete call makes an exact retry idempotent. Write and
recovery tools return results only; they never expose internal transaction
plans.

Standard output is reserved exclusively for MCP protocol frames; diagnostics
are written to standard error. Stdio rejects `--host` and `--port`.

### Local Streamable HTTP

Run the local Streamable HTTP transport with an explicit loopback host and
port:

```powershell
uv run asgs-mcp --project-root . --actor local-agent --transport http --host 127.0.0.1 --port 8123
```

HTTP accepts only the literal loopback hosts `127.0.0.1` and `::1`; it always
requires an explicit port. It has no authentication, TLS, or remote binding,
and ASGS keeps no business state cache: only the MCP SDK's protocol session
persists across requests.

### Disposable MCP demo

Run the complete local protocol demonstration:

```powershell
uv run python scripts/run_mcp_demo.py
```

The demo copies the non-Git fixture under one dedicated temporary parent,
initializes Git and an explicit workspace catalog inside that parent, then
exercises attach/read/create/replay/query through the real MCP console entry
point. It deletes only that parent in `finally`, leaving the source fixture and
default user state unchanged.

## 只读项目工作台

日常调试、人工验收和正式运行都使用同一个后台实例入口：

```powershell
uv run asgs-workspace start --project-root .
uv run asgs-workspace status
uv run asgs-workspace stop
```

`start` 会先按既有 attach/catalog 语义注册项目，再在后台启动彼此独立的可视化
API 和静态 UI 服务；两个服务就绪后命令立即返回，不会占用终端。再次执行 `start`
会替换当前状态文件记录的旧实例；未知端口占用者不会被终止，而是让启动明确失败。
`status` 只读取当前实例状态，`stop` 也只停止该状态文件记录的 ASGS 子进程。

实例状态、生命周期锁和 API/UI 日志都位于平台用户状态目录的 ASGS
`visualization` 区域；`status` 输出中的 `api_log` 和 `ui_log` 是排查启动问题的
日志位置。`scripts/run_visualization_demo.py` 仅保留为自动化 fixture/验收包装器，
并复用同一正式入口，不是日常交互运行方式。

工作台保持前后端分离：UI 由独立端口托管，只通过 loopback 上的只读 HTTP JSON API
消费 `/api/v2` 资源，既不直接读取 Registry，也不提供创建、编辑、删除或拖拽重排。
它提供概览、项目结构、计划、TODO、任务和测试用例六个页面；项目结构以模块树和
业务流画布共同表达，测试用例展示声明式资产而不是运行结果。

V2 的项目内容只从 Git `HEAD` 的已提交快照读取。未提交、暂存或脏工作区中的
`.asgs.yaml` 与 `.agent-state` 变更不会出现在页面或 API 响应中；这条只读边界也
意味着不同请求不会承诺跨仓库或跨工作树的同一原子快照。工作区目录的架构定位/目标规模是 10–50 个仓库；当前只实现每个工作树独立探测和单仓库失败隔离。尚未完成 10–50 个仓库的压力/负载资格验证，因此不承诺吞吐量或并发 SLA。

CodeGraph 不是当前工作台页面能力，也不把模块映射为源码路径、包、类或 CodeGraph
节点。后续的 R1–R3 如需使用它，只能把它作为底层定位支撑；本 README 不将这些
未来能力记为已经交付的工作台功能。

本仓库是默认 dogfood 项目，但本说明不把工作区文件当作提交证据：根状态是否已进入
Git `HEAD`、正式根实例能否启动、真实浏览器桌面/375px 验收以及发布提交，均须在
各自的验收步骤中单独证明。

## 开机自启动服务

仓库根目录提供 `start.ps1`（PowerShell）与 `start.sh`（Bash）包装脚本，等价套壳
原生 `asgs-workspace` 子命令并把参数、标准输出与退出码原样透传：

```powershell
start.ps1                     # 后台启动工作台（同 asgs-workspace start）
start.ps1 --install-service   # 安装登录自启动服务
start.ps1 --uninstall-service # 卸载服务
start.ps1 --status            # 查看实例与服务状态
```

`asgs-workspace` 也可以把当前仓库注册为登录后自动运行的服务，并在后台、无窗口、
不绑定任何终端的情况下提供同一个只读工作台：

```powershell
uv run asgs-workspace install-service --project-root .
uv run asgs-workspace uninstall-service --project-root .
```

`install-service` 会先按既有 attach/catalog 语义注册项目、确认静态 UI 资产可用，再
按平台注册自启动项并立即启动，等待 API 与 UI 就绪后返回。`uninstall-service` 停止
当前实例、停止并删除自启动注册、清理实例与服务状态，不删除源代码、依赖或任何
构建产物。`status` 输出中的 `service` 块会报告服务是否已安装及其平台类型。

平台行为：

- Windows 使用当前用户登录时触发的计划任务（`schtasks /Create /SC ONLOGON`），任务
  名稳定关联仓库 `project_id`。任务入口使用 `pythonw.exe`，从进程创建层面就无控制台
  宿主，API/UI 子进程也使用无窗口标志启动，因此不会弹出 CMD、PowerShell 或 Console
  Host 窗口。停止用 `schtasks /End`（任务位于作业对象中，会连同子进程一起终止）。
- Linux 优先使用 systemd 用户服务（`~/.config/systemd/user/`），`Type=simple`、
  `WorkingDirectory` 为仓库根、`Restart=on-failure`，由 systemd 直接监督真实进程，
  不重复后台化。日志交给 journald 或写入平台用户状态目录。
- macOS 使用用户级 LaunchAgent（`~/Library/LaunchAgents/`），`RunAtLoad` 在用户会话
  启动时自动运行，由 launchd 直接监督，`StandardOutPath`/`StandardErrorPath` 落盘，
  不调用 Terminal.app。

`service-run` 是专用于服务管理器的内部模式，不属于面向用户的 `--foreground` 或普通
`--background` 模式。它非交互、无窗口、不绑定终端，把自身输出写入
`logs/service-run.log`，启动 API/UI 子进程后保持存活，让计划任务、systemd 或
launchd 能够查询、停止和重启真实实例；任一子进程退出时它以非零状态退出，以便服务
管理器重启。服务自启动只在你显式执行 `install-service` 时才会留下注册项；不要通过
`--foreground` 或任何隐藏常驻终端来承载自启动服务。

Web UI 始终以构建产物方式运行：前端是无 Vite/无 HMR 的静态 SPA，由 `ui_server` 以
只读静态资源方式直接提供，服务模式下不会打开浏览器、不会运行开发服务器。端口固定
为 `BACKEND_PORT` 9125 与 `WEB_UI_PORT` 8125，可用环境变量 `ASGS_BACKEND_PORT` /
`ASGS_WEB_UI_PORT` 覆盖。

## Plan 1 boundary

`status`, `query`, `node`, `explore`, and `audit adoption` do not mutate the
project's registry, records, runtime, transactions, or generated views.
`workspace attach` is the explicit identity write: it creates or reads the
workspace marker in Git administrative data and updates a `platformdirs`
machine-local catalog outside the repository. `audit adoption --output` writes
only the selected report path and rejects output under the five core state
directories.

The MCP boundary adds explicit attached-workspace record transactions and
local Streamable HTTP transport. Migration execution is outside this
checkpoint.
