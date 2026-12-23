# Plugins TODO

> 已完成的插件生产化、Batch A–E 能力收敛、`/plan`、MCP/LSP/Web/Files/Snapshots/SSH 等历史条目已归档至 [`docs/CHANGELOG.md`](../../../docs/CHANGELOG.md)。

## Batch I（已完成）

浏览器进程超时、截图存储、`sym://` 搜索和插件依赖诊断见 [`docs/CHANGELOG.md`](../../../docs/CHANGELOG.md#batches-fj-evals-vertical-plugins-process-transport--core-slimming)。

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

## Batch N · 契约统一与人体工学收紧

> 总览与跨层收口见 [`docs/CHANGELOG.md`](../../../docs/CHANGELOG.md#batch-n-system-tightening-contract-unification--option-b-rewind)。无向后兼容包袱，直接收敛旧格式与重复实现。

### 状态、配置与观察者统一

- [x] **状态管理与 CAS 重试统一（`StateSchema` Pydantic 化暂缓）**：[`snapshots`](snapshots/snapshots_plugin.py) 与 [`todo`](todo/mutations.py) 已统一复用 [`capabilities/plugin_state.py`](../capabilities/plugin_state.py) 的 CAS helper；将全部插件手写 `StateSchema` 字典迁移为 Pydantic 单源涉及跨插件schema 重构且无当前 bug，暂缓。
- [x] **配置解析统一为 `parse_plugin_config`**：`mcp/__init__.py`、`lsp/lsp_types.py`、`todo/reminders.py`、`hooks/hook_config.py` 与 `skills/config.py` 均已复用 `parse_plugin_config`。
- [x] **核查 `skills` 默认 `enabled=False`（保留为显式安全开关）**：[`SkillsConfig.enabled`](skills/config.py) 默认 `False` 系工作区技能显式 opt-in 边界（`plugins/skills/README.md` 与 50+ 单测共同约束，避免静默注入未授权仓库的 `.voidcode/skills` 指令），不改为默认开启。
- [x] **观察者与游标核查（保留必要语义）**：[`loop_guard`](loop_guard/__init__.py) 通过 `before_turn` 返回 `TurnGuardDecision`（非被动观察者）；[`compaction`](compaction/compaction_plugin.py) 的 `cursor_sequence` 用于阻止重复 `usage`/`run_finished` 反复触发同一前缀投影，均保留；两者停滞报错均已补齐。
- [x] **补齐缺失的插件 `README.md`**：`archive`、`loop_guard`、`sqlite`、`ssh`。

### 上下文缓存与工具首包瘦身

- [x] **拆分 [`SkillsContextProvider`](skills/context.py#L29-L65) 静态/动态段**：`Plugin.context` 支持返回 `ContextContribution | Sequence[ContextContribution] | None`；skills catalog 与 rulebook 移入 `cache_scope="static"`，`file_rules` 与诊断保留 `cache_scope="dynamic"`（共享 `MAX_SKILL_CONTEXT_BYTES` 预算）；[`lsp/__init__.py`](lsp/__init__.py#L95) 已改为提示使用 `lsp` 工具。
- [x] **跨 Provider `cache_scope="dynamic"` 核查**：Anthropic/Google 映射至 `user`、OpenAI Responses 映射至 `developer`，均匹配各自原生 API 角色约束且不破坏前缀缓存（保留现状）。
- [x] **扩充 `deferred=True` 工具首包瘦身**：已将 `ast_grep`、`ast_grep_replace`、`lsp`、`lsp_apply`、`find`、`web_search`、`web_fetch`、`mcp_list_resources`、`mcp_read_resource`、`mcp_list_resource_templates` 标记为 `deferred=True`（与 `range_edit`/`browser`/`ssh` 一致，按需通过 `read("tool://<name>")` 加载完整 schema）；首包工具 schema 由 `41,061` 降至 `29,748` 字符（全量 `43,185`，**累计省去 `13,437` 字符 / `31.1%`**）。默认插件集瘦身与 `goal`/`todo`/`plan` 边界合并保留待明确需求驱动。
- [x] **修正 `info://session` 与工具描述遗漏**：[`info.py`](../capabilities/files/info.py#L212-L215) 跳过符号链接；补齐 [`read_tool.py`](../capabilities/files/read_tool.py#L113-L116) 描述中的插件 URI schemes；区分重复图标（`grep` `⌕` / `ast_grep` `◈` / `ast_grep_replace` `◆` / `web_search` `⊕` / `web_fetch` `↓`）。

### 工具契约与 Agent 人体工学

- [x] **统一搜索默认行为**：`glob`/`grep`/`ast_grep` 已统一为 `respect_gitignore=True, include_hidden=False`，与 `find`/`repo_map`/`@path` 一致；URI 分支改用 `model_fields_set` 拒绝显式文件系统过滤参数。
- [x] **收敛 `task.timeout_seconds` 与解耦 `wait(process_ids=...)`**：[`task`](subagents/task_tool.py) 原无后缀毫秒 `timeout` 已重命名为 `timeout_seconds`（秒，与 `wait`/`shell_exec`/`background_process`/`ssh_exec` 一致）；[`wait`](subagents/wait_tool.py) 在提供 `process_ids` 时默认只等进程，显式 `include_children=true` 时才合并等待子会话。其余大范围参数重命名与 `background_process` strict-mode 扁平结构保留现状。
- [x] **改善文件编辑体验**：
  - [x] `ast_grep_replace`（单/多文件）与 `lsp_apply` 均已复用 [`summarize_diff`](../capabilities/files/paths.py) 输出 `diff`/`additions`/`deletions`（`files[]`），与 `edit`/`range_edit` 对齐并接入 TUI 多文件 diff card。
  - [x] 为 `edit` 失败补充近似匹配/缩进提示与多处匹配行号（[`edit_tool.py`](../capabilities/files/edit_tool.py#L91-L152)）。
  - [x] [`coverage.py`](../core/coverage.py#L278) 裁剪顺序改为最后淘汰 `diagnostics` 以优先保住 `retry_guidance`；`body_omitted` 的去留已移至 Batch P 契约级重构（见 [`src/voidcode/TODO.md`](../TODO.md)）。
- [x] **改善 `shell_exec` 与 `.voidcode/agents`**：
  - [x] `shell_exec` 非零退出时已附加有界 `stdout`/`stderr` 尾部摘要（[`shell_exec.py`](../capabilities/exec/shell_exec.py#L530-L540)）；`cwd`/`env`/`stdin` 扩展按需再议。
  - [x] 子 Agent 自定义配置增加 `.voidcode/agents` 发现（[`registry.py`](subagents/profiles/registry.py)，覆盖 `.claude/agents`）；按仓库严格校验约定，未知 frontmatter 键继续显式报错拒绝加载。
- [x] **收口工具小瑕疵**：已补齐 [`ask/tool.py`](ask/tool.py) 全部参数 `Field(description=...)`；已为 [`/compact`](compaction/compaction_plugin.py) 增加可选 `focus` 参数；`ast_grep_replace` 的 `include_hidden`/`respect_gitignore` 实际传入 `_ignore_flags`（非空转），保留 `apply: Literal[True]` 防误改。
- [x] **清理 `subagents` / `find` / `ast_grep` 兼容路径**：已删除 `awaiting_approval` 兼容字段与 `find_tool.py`/`ast_grep_tool.py`/`subagents/tools.py` 三个纯转发门面。（`hooks` 的 `pre_tool`/`post_tool` 为现有配置面，删改前需先确认是否淘汰扁平配置。）

## Batch Q · 可靠性与现代 Agent 基础能力

> 源于源码可靠性体检与 OMP/Codex/Claude Code/Pi 对比调研（跨层核心修复与 TUI 缺陷见 [`src/voidcode/TODO.md`](../TODO.md#batch-q--可靠性实锤缺陷现代-agent-基础能力与-tui-实测扫尾) 与 [`src/voidcode/tui/TODO.md`](../tui/TODO.md#batch-q--tmux-实测-tuiux-缺陷修复)）。

- [x] **`compaction`：溢出恢复捕获 `ValueError` 回退 `keep_recent=0`**：[`compaction_plugin.py`](compaction/compaction_plugin.py#L428-L444) 已逐候选捕获 `ValueError` 继续尝试 `keep_recent=0`（全部失败或回退 noop 时仍显式抛出 `last_error`），已补回归测试。
- [x] **`compaction`：压缩前 useless-result elision（零 LLM）**：[`pruning.py`](compaction/pruning.py) 已新增 `elide_useless_tool_results(...)` 并接入 `prepare_summary_inputs` / `PrePruneSummary`（基于 `glob`/`grep`/`ast_grep`/`find`/`wait` 真实输出文案剔除空搜索与无变更轮询，严格保护 `ToolFailure`、`artifact://`/`skill://`/`local://`、`ReadObservation`、警告/截断输出与 cache-warm tail）；idle compaction 仍留待按需评估（注意配置/reload 后重设定时器，OMP `#10242`/`#10244`）。
- [x] **`mcp`：运行时重连与首连 HTTP 429 退避**：[`_http.py`](mcp/_http.py) 仅对初始 `initialize` POST 遇 HTTP `429` 做有界 `Retry-After` 退避（最多 3 次 / 30s 上限 / 支持 `abort_signal` / 每次 `aclose()`）；[`_runtime.py`](mcp/_runtime.py)、[`_session.py`](mcp/_session.py)、[`_dispatch.py`](mcp/_dispatch.py) 已为 `tools/list`、`resources/list`、`resources/templates/list`、`resources/read`、`prompts/list`、`prompts/get` 接入单次断连重连及崩溃 stdio 服务重拉起，并在重连/退出时显式清理旧 transport/bridge 引用防泄漏；`tools/call` 严守 `replay_policy="never"` 不自动重放。
- [x] **`lsp`：评估单 owner 线程队头阻塞与重启清旧诊断**：已确认单 owner 线程跨服务器/跨会话串行是有意权衡（见 [`plugins/lsp/README.md`](lsp/README.md)），并修复 [`lsp_manager.py`](lsp/lsp_manager.py) `reconcile_changes` 在超时/协议错误时立即退役卡死服务器（避免对后续每个文件重复等待 30s；用户取消时不杀健康进程）；[`diagnostics_ledger.py`](lsp/diagnostics_ledger.py) 改为按上报服务器 `process_id` 分组（`DiagnosticsBySource`），进程重启后旧诊断不再抑制新进程输出。
- [x] **`snapshots` / `/rewind`：独立“仅恢复代码保留对话”模式已具备并澄清文档**：`snapshots.restore` 已支持不回卷对话独立恢复文件（见 `/snapshots`、`/diff` 与 `voidcode rpc invoke`），已更新 [`snapshots_plugin.py`](snapshots/snapshots_plugin.py) 与 [`snapshots/README.md`](snapshots/README.md) 说明（`/rewind` 浮层本身暂仅提供 rewind+restore/force/rewind-only 按钮）。
- [x] **`subagents`：精简 `/subagents monitor` 帮助行参数噪音**：[`monitor.py`](subagents/monitor.py) 已改用简洁描述与空 `hint`，`/help` 输出 `/subagents monitor — Inspect running subagents and their recent activity.`（全部 8 个 schema 字段保持不变）。
