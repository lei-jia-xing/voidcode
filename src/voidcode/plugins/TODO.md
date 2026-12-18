# Plugins TODO

> 已完成的插件生产化、Batch A–E 能力收敛、`/plan`、MCP/LSP/Web/Files/Snapshots/SSH 等历史条目已归档至 [`docs/CHANGELOG.md`](../../../docs/CHANGELOG.md)。

## Batch I（已完成）

浏览器进程超时、截图存储、`sym://` 搜索和插件依赖诊断见[主 TODO 的 Batch I](../TODO.md#batch-i进程通信与插件可用性)。

## Batch F / G（已完成）

- [x] **`subagents` + `capabilities/worktrees.py`：`conflict://` 只读 `ResourceReader` 闭环**：
  - 枚举冲突保留的 isolated worktree，支持读取冲突摘要与文件差异/冲突段，并在合并冲突回执中附带 `conflict://<worktree_id>` URI。
- [x] **`subagents`：子 Agent 等待状态分化（`ask` vs `approval`）与交互跳转**：
  - `SubagentStatusView`、`wait`、`agent://` 与 `subagents.monitor` 消费 `DescendantNode`/`ChildOutcome` 的 `waiting_kind`、`pending_request_id` 与 `pending_title`，并在 `monitor` 详情提供一键切换子会话解决的 `ViewAction(kind="switch_session")`。
- [x] **文档补全（Batch F）**：
  - 检查并在 [`docs/README.md`](../../../docs/README.md) 与 [`docs/architecture.md`](../../../docs/architecture.md) 补齐 `eval`/`loop_guard`/`ssh`/`archive`/`sqlite` 插件条目。

## Batch H：垂直能力插件（按需启用）

- [x] **[`forge`](forge/README.md)（`pr://` / `issue://` / `ci://` 只读 `ResourceReader`）**：接入 `OPTIONAL_BUNDLED_PLUGIN_IDS`，只读分页/搜索 PR、Issue 与失败 CI 日志。
- [x] **[`browser`](browser/README.md)（无头 Playwright 可选插件）**：托管浏览器服务进程，提供 `browser` 工具（含 `AttachmentOutput` 截图）与 `console://`/`netlog://` 只读日志流。
- [x] **[`repo_map`](repo_map/README.md)（`sym://` 只读符号索引）**：基于现有 `tree-sitter`（`syntax` extra）提供无 LSP 下的跨语言符号与结构导航。
