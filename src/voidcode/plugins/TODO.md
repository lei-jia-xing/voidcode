# Plugins TODO

## 插件生产化与能力收敛

- [x] **为官方插件建立真实任务的生产化门槛，先覆盖 files、exec、mcp、lsp、subagents、workflows。**
- [x] **让正常截图/图片读取真正可用，贯通工具结果和客户端显示。**
  - `capabilities/images.py` 接入 Pillow 共享栅格检查与 Kitty PNG 转码：`capabilities/files/read_tool.py` 在发布前执行容器完整性校验（`verify=True`）及尺寸/像素/体积护栏（`MAX_RASTER_DIMENSION` / `MAX_RASTER_PIXELS` / `MAX_RASTER_BYTES`），拒绝损坏图像与解压炸弹并避免延迟失败；`tui/artifact_viewer.py` 支持 PNG/JPEG/WebP/GIF（含 EXIF 方向校正）的 Kitty Graphics 预览并保留原字节外部打开。
- [x] **删除没有边界依据的 PREVIEW/MAX，以及同一数据链路的重复截断。**
  - `ast_grep_tool.py` 删除固定 `_MATCH_PREVIEW_LIMIT = 50`，改为按 `TOOL_OUTPUT_BYTES` 留出字节余量动态打包；成功结果保留过滤后 `native_jsonl` artifact URI，零匹配不再产生空 artifact，进程输出超限/超时/取消时返回带 partial artifact 的 typed failure 而不是丢弃结果或伪称完整。`user_shell_plugin` 事件载荷移除第三份冗余 `"output"` 拷贝（保留 `stdout`/`stderr` 与 `record`）。
- [x] **Provide a model-facing persistent Python `eval`, distinct from shell execution.**
  - The bundled tool is `EXECUTE`-governed and never replayed; cell source runs only in a generation-owned process, using the configured sandbox when present and running unconfined otherwise. Nested `tool(name, arguments)` requests re-enter Core with captured/current visibility intersected with the draft allowlist.
  - JSON-safe namespace values persist per session/namespace; volatile values are reported and are not restored after restart. Recovery settles interrupted cells without re-executing their source.
- [x] **让 URI 成为跨工具的资源身份，而不只是一条 `read` 特例。**
  - files 的 `artifact://` reader 仅对 UTF-8 文本/JSON 声明搜索；`grep` 通过 `search_resource` 分页返回原 URI 和 byte offset，结果经 durable codec replay 后仍可交给 `read`。未知 scheme、未支持操作、contract violation 和 handler error 保持不同的可见结果。
- [x] **把现有子 Agent 生命周期做成持续交互、可寻址结果的闭环。**
  - [x] `subagents` 提供可供客户端渲染的实时子任务状态投影（`SubagentStatusView`，含运行/审批/排队/失败状态、最近活动、已用时间 `elapsed_ms` 及 `Alt+A monitor` 入口）。
  - [x] parent→child 的 `send`、当前 run 的 `wait`/`output`、durable completion notice 与 `agent://<child>` 已形成可寻址结果闭环；残留仅剩 child 主动发起的对话协议，当前没有 SDK/Core 契约。
  - [x] 接通基于核心契约的 `accepted-yield` 发布与 `agent://<child>/<json-path>` 读取、`send_parent`（含 `?progress` 与等待环/滞留检查），以及可选并行写 `git worktree` 隔离与父端合并（`capabilities/worktrees`）。
- [x] **提供工作区路径补全查询。**
  - files 能力经 `workspace.path_completion` 回答路径前缀/模糊匹配，支持递归深度、默认/嵌套 `.gitignore` 与根 `.git/info/exclude` 忽略、隐藏项显式请求、确定排序与 64 KiB 结果上限；模糊模式匹配请求目录下的相对路径，便于递归命中嵌套文件；路径始终相对服务端工作区，越界符号链接不返回。插件禁用即 `QueryUnavailable`，客户端不再直接读本地文件系统。
- [x] **统一有限命令、后台任务与长期服务的使用和收尾体验。**
  - [x] `shell_exec` 长耗时超时或收到转向时平滑转入后台并返回 `proc://<id>` 与已有前缀；收敛进程与 subagent 的统一 `wait` 等待、LRU 淘汰后的 `EvictedJob` 墓碑摘要、`notify_pattern` 持续行触发通知及 `VOIDCODE_SESSION_EXEC` 重启孤儿标记（保留进程组归 `Core.close()` 管理，不引入脱离 Core 的 detached 守护进程）。
- [x] **增加模型可调用的结构化问答，而不滥用确认门。**
  - The bundled `ask` tool exposes the existing `AskRequestDraft` / `suspend_for_ask` contract, checks supplied artifact references before parking, and resumes with the typed answer body instead of creating a confirmation gate.
- [x] **保持默认 `read` 简洁，扩展 URI 作为插件 `ResourceReader`。**
  - [x] `capabilities/files/read_tool.py` 保持简洁并新增 `ReadArgs.tail` 尾读，继续委托 `scheme://` 资源与普通文件读取，不向默认 `ReadArgs` 塞入归档/SQLite/文档专用参数。
  - [x] `plugins/review` 现注册只读 `git://` `ResourceReader`（`status`/`diff`/`log`/`show`/`blob`，复用秘钥路径屏蔽与 ref 防护）；`plugins/archive`（`archive://` 防炸弹 zip/tar 读取）与 `plugins/sqlite`（`sqlite://` `mode=ro` + 只读 authorizer）作为独立按需插件提供，共享分页复用 `capabilities/resource_pages.py::render_text_resource_page`。
- [x] **把 LSP 语义重构、安全编辑和诊断连成一次可靠操作（部分完成）。**
  - [x] `lsp` 已迁移至 Core `spawn_query_service_process` 并声明纯 `ToolEffect.READ`，`plan`/只读模式与 `ask`/`write` 模式下均免审批可用（受只读沙箱与 generation 托管约束）。
  - [x] 完善闭环：`lsp_manager.py` 处理 `publishDiagnostics` 通知并支持多文档对账；`LspTool`（`rename`/`codeAction`/`willRenameFiles`）返回含全量 `expectedHash`/`document_state` 的机器可执行 `WorkspaceEdit`；新增 `WRITE` 治理 `lsp_apply` 实现 `planDocumentChanges`、`applyEditsThenRename` 原子回滚与漏改词法复核；经 `plugins/lsp` 的只读 `post_tool` hook 在 `edit`/`write`/`ast_grep_replace`/`lsp_apply` 后同步并经 `DiagnosticsLedger` 去重附注新增诊断（不做静默 `formatOnWrite`）。
  - [x] `EditTool` / `AstGrepReplaceTool` 增强：`range_edit.py` 支持整行区间替换与 `.ipynb` cell 往返编辑、可选 `tree-sitter` 解析退化告警（只告警不自动改写）、多文件 AST staged preflight。
- [x] **继续收敛 `workflows`、`subagents`、`goal`、`todo` 的重复实现与历史包袱。**
  - 四者已完成包化拆分；`[x]` subagents 的 spawn/output/wait outcome 投影收敛到单一 `_outcome_projection`；`[x]` goal 的 open-window 关闭收敛到 `close_open_windows`；`[x]` todo clear 与普通 mutation 共用 `_commit_state` CAS，reminder policy 拒绝另一种状态机的字段。
  - `[x]` `todo.update` 保留稳定 `task_id` 直到 mutation 边界，重复内容不再误选；`todo.clear`/`add`/`update` 移除永远不会触发的 Core retry 声明，保留内部 CAS 重试并补 clear 冲突测试。
  - `[x]` goal creation 共用 `build_goal_state`；workflows cancellation 复用 `_settled_open_nodes`，run/node result paging 共用 `_stored_result_page`。
  - [x] 移除仅供测试 monkeypatch 的 facade cap/limit 导出与写入转发；相关测试直接 patch 所属实现模块，保留公开 helper 与 package constants。

## P0/P1：安全、正确性与能力缺口

- [x] **修复 `compaction` 默认配置下自动压缩失效。**
  - `compaction_observer` 现从 `UsageFact` 接收 `context_window` 并传入 `resolve_compaction_budget`，保证默认配置下能正确算出压缩触发门限。
- [x] **为 `web_fetch` 补齐 SSRF 防护，消除 `web_search` 静默降级。**
  - `_resolve_public_ips` 统一按 `not is_global or is_multicast` 拒绝回环/私有/链路本地/CGNAT/保留/组播/云元数据并解包 IPv4-mapped IPv6，DNS 失败 fail closed；`_PinnedPublicNetworkBackend` 在 `connect_tcp` 阶段单次解析并固定连接已校验 IP 字面量（保持 `Host` 与 TLS SNI 原样，消除 DNS rebinding TOCTOU）；重定向每跳复用同一校验。
  - `_read_bounded_body` 通过 `response.iter_raw()` + 增量有界 `zlib`（`max_length`）为 `gzip`/`deflate`/`identity` 同时约束压缩线流与解压字节内存峰值，并显式拒绝不支持的 `Content-Encoding`；客户端设置 `trust_env=False`；`VOIDCODE_ALLOW_LOCAL_NETWORK_FETCH=1` 仅为危险测试/开发开关。`web_search` 已消除 DeepSeek 静默截断并标注 keyless Jina（`web_search` 响应解压界限仍保留在 `plugins/web/README.md` 备注中）。
- [x] **完善 `files` 的忽略规则。**
  - `GitIgnoreMatcher`（`capabilities/files/gitignore.py`）现按目录惰性加载搜索根 `.git/info/exclude`、根 `.gitignore` 与嵌套 `.gitignore`；每条规则相对其所在目录解释（锚定/浮动/`**`/目录专属/`!` 取反），深层文件覆盖祖先、最后匹配规则获胜，被忽略子树不再扫描。pathspec 拒绝的行按字面量模式应用而非中止搜索；不可读的忽略文件仍是类型化失败。`glob`/`grep`/路径补全与 `find`（经 grep 查询）共用该匹配器；hidden 默认包含、`respect_gitignore` 默认 false 的既有策略不变，全局 excludes 不读取。
  - `write`/`edit` 共用 64 KiB mutation-content 上限（按 UTF-8 字节计：`write.content`、文本模式 `newString` 之和、range 模式 `newText` 之和），覆盖写按流式哈希复核，仅对不超过 64 KiB 的旧文件回传 unified `diff`/`additions`/`deletions`。
- [x] **补齐 `mcp` 分页与资源/提示词发现，迁移进程生命周期管理，消除 `hooks`/`rules` 静默吞错。**
  - `[x]` `ManagedMcpManager._list_tools_pages_owned` 已支持 `nextCursor` 分页和上限防护。
  - `[x]` `ToolHooks.post_tool`（`plugins/hooks/hooks_plugin.py`）在执行失败时记录 warning 日志与 visible failure；`plugins/skills/rules.py` 诊断和读取失败时均显式记录 warning 日志。
  - `[x]` MCP stdio 已迁入 Core generation-owned `live_stdio`，按 `(session, server)` 隔离进程/连接/descriptor，stderr 保存到 private spool，reload/close/cancel 停止 exact process group。
  - `[x]` MCP 已移除 overloaded `mcp` tool：`mcp_discover` 受治理发现后，远端 tools 直接投影为 `mcp__<server>__<tool>`；resources 保留 list/read/templates 明确工具，prompts 走 `/mcp prompts` 与 `/mcp prompt` 命令。
  - `[x]` 全部发现走有界分页，prompt 参数严格校验，text/blob/media 投影与取消/in-flight 边界统一；连接/缓存按 `(session, server)` 隔离，tools/prompts `list_changed` 同步失效缓存，resources/templates 每次重新发现。
  - Core 新增通用 passive `tool_source` 契约与每轮 pinned effective catalog，动态工具携带 target/definition digest，审批恢复拒绝变更后的 binding（见 `plugins/mcp/README.md`）。
- [x] **收敛 Provider 适配器重复实现并补齐现代特性。**
  - [x] 消除 `openai_native.py` 与 `anthropic_native.py` 重复的 `_tool_maps` 及重复 `_MAX_TOOL_NAME_LENGTH` 常量（已收敛至 `_wire_common.py` 的 `tool_name_maps` 与 `_MAX_TOOL_NAME_LENGTH`）。
  - [x] `anthropic_native.py` 现对 `tools[-1]`、`system` 与多轮历史消息前缀（保留最近上轮边界与当前尾块，跳过 `thinking`/`redacted_thinking` 及空 `text` 块，最多 4 处断点）设置 `cache_control`。
- [x] 补齐 `openai_native.py` 的 OpenAI Responses API（推理摘要与状态化推理）：通过显式 `providers.openai.api = "responses"` 路由，保留 Chat Completions 默认行为。
- [x] **Provider 工具 Schema 适配、Compaction 零 LLM 预裁剪与静态 Prompt 契约（借鉴 OMP）。**
  - [x] 新增 `capabilities/providers/native/_schema.py`，按 Google / Moonshot / OpenAI Strict 模式做导出层 Schema 规范化（`$defs` 内联、`nullable`、`additionalProperties: false`、校验提示溢写 `description`），保留 SDK 层 Draft 2020-12 严校验不变。
  - [x] `compaction` 在调用 `model_query` 前增加缓存尾缀保护的过期 `read` 裁剪与机械大输出 `shake`（保护 `artifact` 恢复读取防死循环），并以 `max(wire_tokens, stored_estimate)` 防实时按需缩水延迟触发。
  - [x] 为长提示插件抽离静态 `.md` 模板并在 `capabilities/` 封装结构化 `judgment`（`choice`/`noul`/`score`）查询助手。

## vNext：新一代主对话 `/plan`、子代理角色路由与插件收口

- [x] **重新设计并实现主对话 `/plan`（不考虑旧版兼容，打造完整只读规划与确认闭环）。**
  - **角色模型切换**：进入 `/plan [focus]` 时通过 `resolve_role_model(services, "plan", "slow")` 解析 `[model.roles].plan`，调用 `services.set_overlay(tier="read-only", model=..., reasoning_effort=...)` 切换至只读探索及规划专用模型；`/plan off` 原子退出并恢复默认实现模型；移除旧 `plan.status` 冗余命令。
  - **基于 `local://plans/` 的多计划工作流与缓存友好注入**：用 Core 管理的会话隔离目录 `local://` 替代专用 `plan_draft` 工具——每次 `/plan [focus]` 自动分配独立 `local://plans/<NN>-<slug>.md`（配合 `/plan list` 与 `/plan use` 浏览与切换，多份备选或历史计划互不覆盖），在 `/plan` 覆盖层下仅放行 `supports_local_uris=True` 工具（`write`/`edit`/`range_edit`）对 `local://` 免审批读写（工作区写入与非本地写工具仍被拦截/隐藏）；经 `PLAN` statusline 与 `draft` Live 视图展示规划模型与摘要；`plan_context` 以 `cache_scope="dynamic"` 动态尾部提示注入上下文；补齐 `/plan approve`（与 Markdown 审核按钮）一键退出只读 overlay、切回默认模型并将定稿计划交接到下一轮执行上下文（完成后由 `RUN_FINISHED` 自动消费）。`web_fetch` 同步收敛到 `local://web/`，退役旧 `web://` 只读 reader。
- [x] **接通 `subagents` 按配置角色路由模型并扩展工具进度上报。**
  - 放开 `profiles/registry.py` 仅允许 `model == "inherit"` 的限制，在 `child.py` 调用 `spawn_child(..., model=...)`（并在 `workflows/nodes.py` 复用）支持各子代理角色路由至 `[model.roles]`（侦察 `smol`、规划 `plan`/`slow`、评审 `judge`/`slow`）或显式 `<provider>/<model>`。
  - 将 `emit_tool_progress` 从 `shell_exec` 扩展到 `eval`、`workflows`、`subagents`（`Core` 后台/前台执行同步透传 `progress_callback`）。
- [x] **补齐内置插件契约与遗留死代码/边界缺口。**
  - `[x]` 为持状态的 `eval` 与 `mcp` 补齐 `prepare_deactivate`（满足 `AGENTS.md` 规范）。
  - `[x]` 将 `archive`（`archive://`）与 `sqlite`（`sqlite://`）通过默认禁用的可选官方插件列表（`OPTIONAL_BUNDLED_PLUGIN_IDS`）接入 `bootstrap.py`（支持在 `voidcode.toml` 直接开启，不影响 `zero-plugins`）。
  - `[x]` 为 `compaction` 持久化并公开 `PrePruneSummary`、`cumulative` 节省统计与分片占用明细（`CompactionState` v3、`context_compacted`、`compaction.context` 视图、`context.stats` 查询及 `/context` 面板）。
  - `[x]` 为 `web_search` 补齐流式响应增量解压内存上限（`_bounded_decode.read_bounded_http_bytes`），并清理未在生产启用的死代码（`capabilities/judgment.py`、`apply_edits_then_rename`、`runtime_file_rule_contexts`）。
  - `[x]` 已拆分超千行插件与共享能力文件：`capabilities/providers/native/_schema.py`（→ `_schema_common.py` / `_schema_providers.py` / `_schema_strict.py`）、`subagents/tools.py`（→ `task_tool.py` / `task_batch_tool.py` / `wait_tool.py`）、`capabilities/files/read_tool.py`（→ `_read_paging.py` / `_read_io.py`）、`lsp/lsp_tool.py`（→ `rendering.py` / `apply_tool.py`）。
- [x] **外部集成增强（按产品主轴优先级安排）。**
  - `[x]` `mcp`：为 `remote-http` 增加引用环境变量的 `bearer_token_env` / `headers` (`${ENV_VAR}`) 鉴权（密钥不进持久化状态/事件/digest）；通过 `ElicitationBridge` 与泛化 `CompositionDraft` 将 `elicitation/create` 映射到 Core `ask` 挂起契约（unattended/nested/`ask` 禁用时自动 decline）。
  - `[x]` `hooks`：新增 `pre_tool_rules` / `post_tool_rules`，支持按工具 glob、工作区相对路径 glob（含 `**`）与参数 glob 规则组配置精细 matcher。

- [x] **`plugins/mcp`: Decouple `request_timeout_seconds` from interactive `elicitation` wait time.**
  - `ElicitationBridge.has_pending_elicitation()` and `_call_tool_with_paused_budget()` pass `read_timeout_seconds=math.inf` into MCP SDK `call_tool(...)` and pause `request_timeout_seconds` decay while a human `ask` approval (`elicitation/create`) is pending.
- [x] **Phase 2 extension: Workspace file snapshot undo plugin (`snapshots`) for `/rewind`.**
  - `src/voidcode/plugins/snapshots/` captures bounded CAS pre-images (`pre_tool_effects=(ToolEffect.WRITE,)` so read-only tool concurrency stays unblocked), tracks child sessions and external `EXECUTE` side-effect boundaries, preserves lineage across forks and `disk_baselines` across chained undos, and exposes `/snapshots`, `snapshots.preview`, and confirmation-gated `snapshots.restore` (plus CLI `--restore-files`/`--include-conflicts`).
- [x] **Isolated `subagents` worktree `/rewind` ledger & complete `lsp_apply` / `ast_grep_replace` snapshot capture.**
  - `WorktreeMergeResult.created_files` and `subagents` (`task`/`task_batch`/`wait`) emit exact `Change(operation="create"|"update")` on merged isolated child worktrees so `snapshots` auto-deletes child-created files on rewind while Core flags uncaptured `workspace_merge` updates; `subagents` implements `inspect_fork_effects` / `settle_fork_effects` to clean non-conflict pruned/cancelled worktrees after fork commit and preserve/report `conflict` worktrees (`worktree_conflict_preserved`).
  - `snapshots/models.py` adds `file://` URI decoding (`urlsplit`/`url2pathname`), `uri`/`oldUri`/`newUri` fields, nested `targets`/`workspace_edit`/`documentChanges`/`textDocument`/`expected_hashes`, and mapping keys inside `changes`/`expected_hashes` for complete pre-image capture across `lsp_apply` and `ast_grep_replace`.
- [x] **Split large workflow node module (`plugins/workflows/nodes.py`).**
  - Split [`plugins/workflows/nodes.py`](./workflows/nodes.py) (875 -> 362 lines) into [`_node_planning.py`](./workflows/_node_planning.py) (292 lines) and [`_node_completion.py`](./workflows/_node_completion.py) (269 lines) with preserved re-exports.
- [x] **完善 `workflows` 因果 `/rewind` 闭环与 `/btw` 只读效果语义（Roadmap 方向 1 & 4）。**
  - `[x]` 更新 [`prepare_workflows_fork`](./workflows/lifecycle.py) 结合 `SessionForkContext.forked_children` / `pruned_children` 重绑 `session_id`、清除陈旧 `action_id` 并更新活跃/已裁剪节点，验证 `workflows` 在 `cancel_active=True` `/rewind` 下的端到端恢复（`eval` 暂保持现有 `prepare_eval_fork` 单元测试覆盖）。
  - `[x]` 将 [`btw_plugin.py`](./btw/btw_plugin.py) 声明的 `ToolEffect.NETWORK` 细化为 `frozenset({ToolEffect.READ, ToolEffect.NETWORK})`（`web_fetch.py` 保留第三方 `MarkdownConverter` 方法覆写注解）。
- [x] **按需延迟重型依赖导入与集成测试插件范围收窄（Roadmap 方向 2）。**
  - `[x]` 共享 loopback 配置只启用 provider 和被测插件。Todo、Goal、BTW、Cron、User Shell 及结构化子会话测试显式启用各自需要的内置插件。
  - `[x]` MCP 在启用且配置了服务时加载协议 SDK，LSP 在构建请求或初始化服务时加载 `lsprotocol`。首次启动的 `catalog` 测试覆盖两个插件的注册与延迟导入。
  - `[x]` 继续收窄 Compaction、Hooks、LSP、Plan、Skills、Subagents、Workflows 重启、SDK facts 和 Wakeup 集成测试的插件范围。
