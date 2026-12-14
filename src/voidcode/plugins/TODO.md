# Plugins TODO

> 已完成的插件生产化、Batch A–E 能力收敛、`/plan`、MCP/LSP/Web/Files/Snapshots/SSH 等历史条目已归档至 [`docs/CHANGELOG.md`](../../../docs/CHANGELOG.md)。

## 当前待办（Batch F / G）

- [x] **`subagents` + `capabilities/worktrees.py`：`conflict://` 只读 `ResourceReader` 闭环**：
  - 枚举冲突保留的 isolated worktree，支持读取冲突摘要与文件差异/冲突段，并在合并冲突回执中附带 `conflict://<worktree_id>` URI。
- [x] **`subagents`：子 Agent 等待状态分化（`ask` vs `approval`）与交互跳转**：
  - `SubagentStatusView`、`wait`、`agent://` 与 `subagents.monitor` 消费 `DescendantNode`/`ChildOutcome` 的 `waiting_kind`、`pending_request_id` 与 `pending_title`，并在 `monitor` 详情提供一键切换子会话解决的 `ViewAction(kind="switch_session")`。
- [x] **文档补全（Batch F）**：
  - 检查并在 [`docs/README.md`](../../../docs/README.md) 与 [`docs/architecture.md`](../../../docs/architecture.md) 补齐 `eval`/`loop_guard`/`ssh`/`archive`/`sqlite` 插件条目。
