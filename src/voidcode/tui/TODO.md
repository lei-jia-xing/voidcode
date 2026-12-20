# TUI TODO

> 已完成的 P0–P2 可见性、交互、终端鲁棒性、主题/Chrome/声明式 UI SDK、`/plan`、`/trace`、`/rewind`、7-Mixin 拆分与 Slash Command 裁剪条目已归档至 [`docs/CHANGELOG.md`](../../../docs/CHANGELOG.md)。

## 架构目标（保留不变量）

- TUI 是服务端事件流之上的内联终端客户端：不持有业务真相，不维护客户端命令表，所见即持久事件的投影。
- 非目标：全屏 alt-screen 应用；客户端命令表或点号斜杠别名；客户端自行缓存的审批策略。

## 当前待办（Batch G）

- [x] **支持通用 `ViewAction(kind="switch_session")` 动作**（[`tui/overlay_actions.py`](overlay_actions.py)）：
  - 任意插件浮层（如 `subagents.monitor`）可通过 `ViewAction(kind="switch_session", arguments={"session_id": ...})` 安全切换当前客户端附着的会话，自动加载对应会话的 `pending_ask` / `pending_approval` 进行交互解决。
- [x] **支持 `@local://` / `@artifact://` / `@skill://` 补全与惰性异步详情预览**（[`tui/completion.py`](completion.py)、[`core/engine/_resources.py`](../core/engine/_resources.py)、[`transport/rpc.py`](../transport/rpc.py)）：
  - 输入 `@local:` / `@artifact:` / `@skill:` 展开为 `scheme://`，支持前缀与子序列模糊筛选；`artifact://` 按最新引用倒序、严格限定当前会话且跳过二进制摘要预览；高亮候选项时异步懒加载并缓存单行详情预览，切换候选/关闭弹窗自动作废旧请求。
