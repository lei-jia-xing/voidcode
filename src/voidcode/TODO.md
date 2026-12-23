# VoidCode TODO

> 已完成的 Batch A–N（含方案 B `/rewind`、O(1) 请求窗口、契约统一与可选垂直插件）均已归档至 [`docs/CHANGELOG.md`](../../docs/CHANGELOG.md)。插件与 TUI 明细见 [`plugins/TODO.md`](plugins/TODO.md) 与 [`tui/TODO.md`](tui/TODO.md)。

## 架构保留边界（暂不动）

- **Core 暂不拆出的强耦合不变量**包括 `processes/` 的租约与只读约束、`delegation/` 的 `root_budgets` 与旧子会话跨分支只读隔离（已完成方案 B 收缩，schema v14），以及 `foreground_composition`、`interactive_ask`、`coverage.py`、`history_renderer.py`。

## Batch O · 文档对账、边界收口与测试/维护性整理

### O0 · 文档与契约漂移

- [x] **同步 [`README.md`](../../README.md) 的命令与快捷键表**：合并 `snapshots` 行（`/diff`、`snapshots.diff`），补齐 `/thinking [on|off|toggle]`、`Ctrl+T`（`thinking.toggle`）、`/session` 子命令与 `/export [md|markdown|jsonl] [path]`，说明 `/thinking` 与 `/effort` 的区别。
- [x] **同步 [`docs/testing.md`](../../docs/testing.md)**：补充 `mise run test:unit` / `mise run test:integration` 分层任务与当前全量基线（`~92s`，`-n 8 --dist loadgroup`）。
- [x] **同步 [`docs/command-ux.md`](../../docs/command-ux.md)**：补齐 `Ctrl+T`、`/session prune-plan [id]` 与多参数补全路径说明。
- [x] **归档已完成的 Batch F–N 至 [`docs/CHANGELOG.md`](../../docs/CHANGELOG.md)** 并同步 [`plugins/TODO.md`](plugins/TODO.md) / [`tui/TODO.md`](tui/TODO.md) 链接；最新工具延迟计数为 12 个延迟工具（含 `get_goal`/`create_goal`），wire schema `43,454 -> 33,330` 字符（`-23.3%`）。

### O1 · 真实行为与边界核查

- [x] **修复非 composition 与嵌套场景 `cancel_session()` 对 parked approval / ask 的终止事件**（`856e457`）：[`_lifecycle_cancel.py`](core/engine/_lifecycle_cancel.py) 扩展为覆盖普通 parked ask/approval，并在 [`core/execution.py`](core/execution.py) 提取 `parked_ask_request_id()` 修复 3 处误读顶层 `request_id` 的缺陷（`ASK_REQUESTED` 实际嵌套在 `request.request_id`），同时修复 `interrupt_batch` 清空游标后二次提交误传 `ask_answer_guard` 触发 `AskAnswerConflict` 的问题。
- [x] **收窄 3 处偏宽的 `except Exception: pass` 静默吞错边界**（`856e457`）：[`transport/http.py`](transport/http.py)（`/api/health`）、[`_cli_commands.py`](_cli_commands.py)（`_open_browser` 打印手动打开提示）、[`tui/entrypoint.py`](tui/entrypoint.py)（信号取消）。其余 3 处（`context_projection.py`、`governance.py`、`processes/_capture.py`）维持显式尽力而为观测边界。
- [x] **及时回收 [`core/plugins/_catalog.py`](core/plugins/_catalog.py) 缓存中的旧 digest**（`856e457`）：新 digest 入缓存时立即回收同 `(root, plugin_id)` 且 `refcount == 0` 的旧条目。
- [x] **修复 [`resource_read_cancel_plugin`](../../tests/fixtures/resource_read_cancel_plugin/__init__.py) 导入期绑定 `sys.modules` 事件**（`856e457`）：延迟至 `create_plugin()` 读取门控模块。
- [x] **核查 [`plugins/browser/__init__.py`](plugins/browser/__init__.py#L162) 的 `timeout + 5` 宽限缓冲（保留）**：[`worker.py`](plugins/browser/worker.py#L127) 本身按 `asyncio.timeout(config.timeout_seconds)` 计时，宿主侧 `+5s` 用于让 worker 正常返回超时 `Failure` 而非提前强杀并报未知副作用。

### O2 · 插件与 TUI 明确候选增强

- [x] **插件斜杠命令 `{` JSON 字段名补全**：在 [`input_catalog.py`](tui/input_catalog.py) 与 [`completion.py`](tui/completion.py) 按 `argument_schema.properties` 补全顶层未填字段名（必填优先、展示 required/type/description，接受时插入 `"key": `，跳过值位置与嵌套结构，无虚假 `key=value` 语法）。
- [x] **`todo` 插件补充 `edit` 操作**：在 [`operations.py`](plugins/todo/operations.py)、[`tool.py`](plugins/todo/tool.py)、[`rendering.py`](plugins/todo/rendering.py) 新增 `op="edit"`（`content` 字段改写任务文案或重命名 phase，保留 `id`/`status`/`blocker`，重命名渲染不再误报 `[removed]`）。
- [ ] **核查 `goal` 延迟工具描述精简收益**：`get_goal`/`create_goal` 设为 `deferred=True` 后因 stub 保留描述合计仅省 `194` 字符，待结合 `evals` 评估。
- [ ] **按使用频率评估 `theme.picker` / `copy.picker` 默认快捷键**（当前留给 `[tui.keys]` 与 `/palette`）。

### O3 · 测试卫生、重复夹具与渐进维护

- [x] **收敛重复 PTY 夹具 `_TerminalProcess` 与 `_free_port()`**：[`tests/fixtures/network.py`](../../tests/fixtures/network.py) 收敛 `test_tui_monitor.py`、`test_core_transport.py`、`test_core_governance.py` 三处 `_free_port()`；[`tests/fixtures/tui_pty.py`](../../tests/fixtures/tui_pty.py) 扩展 `palette`/`server`/`token`/`type_and_move_left` 后移除 `test_tui_monitor.py` 与 `test_tui_command_browsers.py` 两份重复 `_TerminalProcess`。
- [x] **给 [`test_tui_monitor.py`](../../tests/integration/test_tui_monitor.py) 的两个 `live_server` 用例加 `xdist_group("live_monitor")`**，并在 [`mise.toml`](../../mise.toml) 的 `test`/`test:integration`/`test:coverage` 开启 `--dist loadgroup`。
- [x] **核查 5 处第三方 SDK 边界 `cast(...)`**（[`_anthropic_wire.py`](capabilities/providers/native/_anthropic_wire.py#L177) L177/L220、[`openai_native.py`](capabilities/providers/native/openai_native.py#L108) L108/L110/L119）：均为 `AnthropicAPIKeyOmit` sentinel 或 `**payload` 对 SDK 重载签名的不可消除边界，保留现状。
- [ ] **按需优化剩余 top 长尾测试（`92.01s` 全量跑批中最高 `11.46s`）**：`test_artifact_tui_surface.py` setup（`11.46s`/`11.42s`）、`test_tui_resize.py`（`9.07–9.81s`）、`test_mcp_elicitation.py`（`7.77s`）、`test_core_rpc.py::test_subscription_replays_in_bounded_pages_and_resumes_from_applied_cursor`（`6.08s`）。
- [ ] **触达时渐进拆分超长函数/模块（不做无 bug 大重写）**：超 300 行函数 [`commit_staged`](core/storage/commits.py#L121)、[`_project_session_roots`](projections/trace.py#L247)、[`wait_children`](core/delegation/_wait.py#L84)；超 850 行模块 [`_cli_commands.py`](_cli_commands.py)、[`providers/registry.py`](capabilities/providers/registry.py)、[`sdk/resources.py`](sdk/resources.py)、[`core/engine/__init__.py`](core/engine/__init__.py)、[`core/engine/governance.py`](core/engine/governance.py)。

## Batch P · 契约级重构候选（2026-12-23 工具面调研）

> 源于 OMP / SOTA ACI 调研与 `75c4ef8` 实测审计。Phase 1–2（内联 diff/excerpt、`shell_exec` 双流、首轮 wire schema `28,257 -> 19,225` chars）已合入 `ba0bc38`；Phase 3–4 推进中。下列契约级重构可突破旧边界，待 A/B 数据与确认后逐项执行：

- [ ] **重构 `coverage.py` 的 `body_omitted` + `projection_note` 契约**（[`core/coverage.py`](core/coverage.py#L270-L275)）：在 SDK 输出契约中显式区分“给模型看的文本投影”与“给 UI/事件存的结构化 `body`”，取消每次同时返回 `TextOutput` + `body` 时静默剥离 `body` 并附带 ~120 chars `"body_omitted": true, "projection_note": ...` 噪音的做法。（旧 [`plugins/TODO.md`](plugins/TODO.md#L50) 因历史测试依赖而暂留，重构时同步迁移断言。）
- [ ] **扩展 SDK `ApprovalPreviewSpec` 为通用 `preview_approval` 钩子**（[`sdk/tools.py`](sdk/tools.py)）：当前只能表达扁平 `(path_key, before_key, after_key)`，导致 `range_edit`、`ast_grep_replace` 与未来 `apply_patch`/`tag_edit` 审批弹窗无法渲染真实 diff。改为可选 `preview_approval(arguments, workspace) -> ApprovalDiffPreview | None`，零核心硬编码。
- [ ] **为 `ChangeObservation` 增加变更后 `content_hash: str | None = None`**（[`sdk/tools.py`](sdk/tools.py)）：让 `write`/`edit`/`range_edit`/`ast_grep_replace` 写入后直接记录最新 hash，`services.read_facts()` 可据此实现 100% 精确的会话内 `stale-read` 追踪（消除 `read -> edit -> write` 链路的保守盲区）。
- [ ] **解耦 MCP 的 `ToolEffect.WRITE` 与 `ToolEffect.NETWORK`**（[`plugins/mcp/_tool_base.py`](plugins/mcp/_tool_base.py#L31)）：当前 `mcp_discover`、`mcp_list_resources`、`mcp_list_resource_templates`、`mcp_read_resource` 一刀切全标 `{WRITE, NETWORK}`，导致 `/plan` 或 `read_only` 下连资源列表都被拒绝。重构为协议级发现/列表/读取走 `{READ, NETWORK}`（或基于 MCP `readOnlyHint` + 策略），任意远端 `tools/call` 仍保持保守策略（同步更新 [`plugins/mcp/README.md`](plugins/mcp/README.md#L13) 与 `test_mcp_tool_governance_is_unchanged_for_resource_operations`）。
- [ ] **理顺 `deferred=True` 语义并支持批量加载 `tool://`**（[`core/engine/governance.py`](core/engine/governance.py#L412-L431)）：当前只在 prompt 侧发存根并提示 “read before calling”，但核心仍放行猜中参数的直接调用；且逐个 `read("tool://<name>")` 每加载一个工具要白花 1 整轮往返。重构方向：支持一次读取多个 `tool://` 手册（如 `tool://a,b`）或显式批量激活工具 schema，并诚实对齐 prompt 文案与运行时语义。
- [ ] **小尾项收口**：`doctor` 缺失 `VOIDCODE_SANDBOX_HELPER` 时避免摘要行与缩进提示行重复打印同一句修复说明；[`docs/contracts/client-transport.md`](../../docs/contracts/client-transport.md) 同步说明 `limit_reached` 退出码现为 `1`（中断/信号仍为 `130`）；在有 Wayland display 的桌面环境复跑 `tests/unit/tui/test_native_kitty_cursor.py`。

## 暂缓事项

> 基线：oh-my-pi（can1357/oh-my-pi）。已有等价实现不重复造；无实际使用/评测证据不重启被否决项。

### 等待实际使用证据

- **TTSR 流规则**：需改 core 流式管线（中断/注入/重试语义），与 provider turn 风险面叠加。触发：出现可复现的规则注入场景且现有 `loop_guard` + hooks 规则不足以覆盖。
- **Hashline 编辑**：read/grep/edit 三面改造。触发：[`evals/edit_bench.py`](../../evals/edit_bench.py) 真实跑批证明行级锚点显著优于现行精确匹配 `edit` + `range_edit`。
- **DAP 调试器**：新协议客户端 + 适配器矩阵，与编码主循环无关、成本高。触发：真实调试（断点/单步）成为高频诉求。
- **自动跨会话记忆**：先验证显式保存、可检查的工作区技能 `skill://`；若仍有需要再评审脱敏、注入与缓存成本。
- **LSP format-on-write / `willRenameFiles` 自动接线**：无新真实误改案例不回滚/不自动改写。
- **ACP / stdio NDJSON RPC**：WS RPC + `SessionClient` 已覆盖程序化接入，等明确编辑器宿主需求再议。
- **Provider fallback chain**：per-role 故障转移 + 多凭证轮换（需落审计事件）。触发：真实 429/配额撞墙记录成立。
- **其他观察项**：advisor 式只读回合审查、`OverlayState` Minor Mode 扩展、剩余 5 个动态 schema 工具（`ask`/`lsp`/`lsp_apply`/`task`/`task_batch`）、会话书签/置顶、插件测试与脚手架检查、跨 schema 版本逃生导出导入。`container://` 仅在 `/plan` 只读模式下频繁需要免 `EXECUTE` 查容器日志时再议（常规场景直接用 `shell_exec` + `artifact://`）。

### 已排除的方案

- **OMP 重终端/旁路能力**（`xd://`、`resolve`、模型可调 `checkpoint`、`computer`、`tts`/`omp-voice`、`generate_image`、`collab-web`、`sshfs` 挂载）。
- **OMP 特殊运行时/噱头方案**（SnapCompact 像素位图压缩、QuickJS/WASM Codemode、Rust N-API 重写）。
- **Engine mixin / 单插件无事务热替换 / 无沙箱 `exec_lua` 后门 / `trust.json` 第二套信任门 / 包管理 lockfile UI / `vim.g` 全局可变选项 / 多态虚拟 URI 写入**（写入统一走会话隔离的真实磁盘目录 `local://`）。
