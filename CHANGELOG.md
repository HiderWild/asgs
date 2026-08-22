# 更新日志

本文件记录 ASGS 面向用户的发行变化。版本以 `pyproject.toml` 的发行包版本为准，
`engine_version`、Registry revision 与 `/api/vN` 的 wire major 不互相替代。

## [0.2.0] - 2026-08-01

### 新增与调整

- 提供 `asgs-workspace` 正式后台实例入口：它使用固定的 platform 用户状态目录、
  生命周期锁和日志目录启动独立的 API/UI 服务；新的 `start` 会替换状态文件中已记录
  的旧实例，不会终止未知端口占用者。
- V2 可视化资源以 Git `HEAD` 的已提交快照为唯一项目内容来源，并在响应 `meta` 中
  传播 `asgs_version`。工作区目录及实时 Git 可用性仍与 committed snapshot 分层，
  不宣称跨请求或跨工作树具有原子一致性。
- 只读工作台提供概览、项目结构、计划、TODO、任务和测试用例六个页面；项目结构以
  模块树与业务流画布呈现，测试用例展示声明式输入、预期输出、必备属性与失败条件。
- 根项目与示例 Registry 补充版本治理、模块层级、业务流和测试用例记录，以便同一
  V2 投影路径承载 dogfood 与隔离示例。

### 版本治理

- 发行包、V2 API、可见 UI 版本和根 manifest 的运行时兼容版本统一为 `0.2.0`。
- `engine_version` 仍表示项目声明的兼容版本，`registry_revision` 仍是项目内 Registry
  修订，二者均不等同于发行版本或 `/api/v2` 的 wire major。

### 已知边界

- UI 只消费只读 HTTP JSON API；它不直接读取状态文件，也没有写入、删除或拖拽入口。
- V2 忽略未提交、暂存和脏工作区中的 ASGS 变更，只显示 Git `HEAD` 的内容。
- 根 dogfood 状态是否已经进入 `HEAD`、根正式实例与真实浏览器验收、以及本次发布提交，
  必须由各自的 Git 与运行验收单独证明；本日志不把它们写成已完成事实。
