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

## Batch N · 契约统一与人体工学收紧

> 总览与跨层收口见 [`../TODO.md`](../TODO.md#batch-n-系统收紧契约统一与体验修复)。无向后兼容包袱，直接收敛旧格式与重复实现。

### 状态、配置与观察者统一

- [ ] **状态管理与 `StateSchema` 单源化**：让 `skills`、`plan`、`snapshots`、`eval`、`mcp` 统一走扩展后的 [`capabilities/plugin_state.py`](../capabilities/plugin_state.py)（支持 `scope="workspace"` 与统一 CAS 重试）；用严格 Pydantic `BaseModel` 统一生成 `StateSchema`、解码与序列化，替换手写 Draft 2020-12 字典与 `from_payload`/`to_payload`/`from_dict`/`to_dict`/`parse_state` 四种命名分裂（同步消除 `todo/__init__.py:59-71` `maxLength` 字节/码点错配）。
- [ ] **配置解析统一为 `parse_plugin_config`**：迁移手动克隆实现的 `mcp/__init__.py:60-61`、`lsp/lsp_types.py:84-85` 与手写解析的 `todo/reminders.py:144-171`、`hooks/hooks_plugin.py:53-180`（`skills/config.py` 已迁移）。
- [ ] **消除 `skills` 双重 `enabled` 开关**：[`bootstrap.py`](../bootstrap.py#L69) 已默认启用 `skills` 插件，但 [`SkillsConfig.enabled`](skills/config.py#L39) 默认仍为 `False`；改为插件启用即发现技能（如需单独开关规则请用语义清晰的独立字段）。
- [ ] **收尾观察者去游标**：[`loop_guard`](loop_guard/__init__.py#L145-L215) 已补齐 `next_sequence <= prev_cursor` 停滞显式报错，待评估迁移为推送 `observer`；[`handoff.py`](compaction/handoff.py#L152-L156) 已补齐游标停滞显式报错（对齐 `context_stats.py`），待评估移除 [`compaction`](compaction/compaction_plugin.py#L116) 的 `cursor_sequence`。
- [x] **补齐缺失的插件 `README.md`**：`archive`、`loop_guard`、`sqlite`、`ssh`。

### 上下文缓存与工具首包瘦身

- [x] **拆分 [`SkillsContextProvider`](skills/context.py#L29-L65) 静态/动态段**：`Plugin.context` 支持返回 `ContextContribution | Sequence[ContextContribution] | None`；skills catalog 与 rulebook 移入 `cache_scope="static"`，`file_rules` 与诊断保留 `cache_scope="dynamic"`（共享 `MAX_SKILL_CONTEXT_BYTES` 预算）；[`lsp/__init__.py`](lsp/__init__.py#L95) 已改为提示使用 `lsp` 工具。
- [ ] **统一不同 Provider 间的 `cache_scope="dynamic"` 语义**：排查 Anthropic/Google 转为 `user` 消息（且在 Anthropic 合并进上一条用户轮）与 OpenAI Responses 转为 `developer` 消息的差异；排查 `goal/context.py:140` 与 `background_tool.py:767` 的裸 `role="user"` 注入。
- [ ] **扩充 `deferred=True` 并精简默认插件集**：评估将低频/专业工具（`ast_grep`、`ast_grep_replace`、`lsp`、`lsp_apply`、`web_search`、`web_fetch`、`find`、`background_process`、`get_goal`/`create_goal`/`update_goal`、`mcp_*_resource*`）标为延迟加载，以及将 `find`（1,446L + 两条专用 `workspace.find_*` 查询）、`goal`（合并 3 工具为 1）等评估移入 `OPTIONAL_BUNDLED_PLUGIN_IDS` 或收敛边界；统一 `goal`/`todo`/`plan`（合计 4,972L）分工。
- [x] **修正 `info://session` 与工具描述遗漏**：[`info.py`](../capabilities/files/info.py#L212-L215) 跳过符号链接；补齐 [`read_tool.py`](../capabilities/files/read_tool.py#L113-L116) 描述中的插件 URI schemes；区分重复图标（`grep` `⌕` / `ast_grep` `◈` / `ast_grep_replace` `◆` / `web_search` `⊕` / `web_fetch` `↓`）。

### 工具契约与 Agent 人体工学

- [x] **统一搜索默认行为**：`glob`/`grep`/`ast_grep` 已统一为 `respect_gitignore=True, include_hidden=False`，与 `find`/`repo_map`/`@path` 一致；URI 分支改用 `model_fields_set` 拒绝显式文件系统过滤参数。
- [ ] **统一分页参数语义**：消除 `offset` 在 `read`/`grep`/`glob`/`transcript://` 中的四义过载；简化 `read` 的 5 个互斥分页旋钮并在截断页补齐总行数/原因。
- [ ] **统一参数命名与超时单位**：收口 `edit`/`range_edit`/`lsp` 的 camelCase 与其余工具（含同插件 `lsp_apply`）的 snake_case 混用；统一 `task.timeout`/`ask.timeout_ms`（毫秒）与 `shell_exec`/`background_process`/`ssh_exec`/`wait`（秒）的超时单位；统一 `goal` 输出字段与 `session` 用语（勿混称 `"thread"`）。
- [ ] **改善文件编辑体验**：
  - 统一 `range_edit`、`ast_grep_replace`、`lsp_apply` 的 diff payload（与 `edit` 正文内联精简 diff）。
  - [x] 为 `edit` 失败补充近似匹配/缩进提示与多处匹配行号（[`edit_tool.py`](../capabilities/files/edit_tool.py#L91-L152)）。
  - 保留 `body_omitted`（多项测试契约依赖），[`coverage.py`](../core/coverage.py#L278) 裁剪顺序改为最后淘汰 `diagnostics` 以优先保住 `retry_guidance`。
  - 评估放宽 `write`/`edit`/`range_edit` 的 64 KiB 硬上限；澄清 `read`/`glob`/`grep` 工作区外读取不对称与 `range_edit` `local://` 文档及 `utf-16` 1-based 默认陷阱。
- [ ] **改善 `shell_exec`、`background_process`、`wait` 与 `task`**：
  - `shell_exec` 非零退出时已附加有界 `stdout`/`stderr` 尾部摘要（[`shell_exec.py`](../capabilities/exec/shell_exec.py#L530-L540)）；待评估 `cwd`/`env`/`stdin`、`auto_background` 结果类型统一与 `wait(process_ids=...)` 条件提示。
  - 将 `background_process` 13 字段扁平 schema 与 `task` 16 字段扁平 schema 改为清晰的可辨识结构/动作参数；为 `task_batch` 补齐 `cancel`/`send`/`timeout`；解耦 `wait(process_ids=[...])` 对子会话的隐式阻塞（增加 `process_only` 或独立入口）。
  - 子 Agent 自定义配置增加 `.voidcode/agents` 发现（对齐 `.voidcode/skills`），对未知 frontmatter 键（如 Claude Code 的 `tools:`）改为告警而非直接拒绝加载。
- [ ] **收口其余工具小瑕疵**：补齐 `ask` 工具字段 `description`、`manual` 与 `@expected_failures`；移除 `ast_grep_replace` 仪式性的 `apply: Literal[True]` 与空转的 `include_hidden`/`respect_gitignore` 参数并将 `targets` 简化为 `list[str]`；补齐 `lsp` 工具描述与结构化 `ToolDiagnosticError`；补齐 `todo` 的 `edit`/`move`/`rename` 并对齐 manual 与 schema；为 `/compact` 增加 focus/preserve 可选参数；修复 `lsp/rendering.py` 的 `file://` 双重 unquote。
- [x] **清理 `subagents` / `find` / `ast_grep` 兼容路径**：已删除 `awaiting_approval` 兼容字段与 `find_tool.py`/`ast_grep_tool.py`/`subagents/tools.py` 三个纯转发门面。（`hooks` 的 `pre_tool`/`post_tool` 为现有配置面，删改前需先确认是否淘汰扁平配置。）
