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

## Batch N · 真实缺陷与交互收紧

> 总览与跨层收口见 [`docs/CHANGELOG.md`](../../../docs/CHANGELOG.md#batch-n-system-tightening-contract-unification--option-b-rewind)。

### 立刻修复的缺陷与误导提示

- [x] **移除死提示 `/show`**：[`_tool_render.py`](_tool_render.py#L108) 参数截断时不再提示不存在的 `/show {"events":true}`。
- [x] **修正 `/rewind` 报错中的中止快捷键**：[`session_actions.py`](session_actions.py#L423)（及 `:497`、`:626`）改为提示 `Esc`；并在 [`controllers.py`](controllers.py#L251) `/hotkeys` 中补齐 `Esc` 取消 run 或关闭浮层。
- [x] **修复 CLI epilog 失效示例与 `docs/command-ux.md` 漂移**：[`_cli_schema.py`](../_cli_schema.py#L570) 改为 `goal.set`，统一 `--expected-revision` metavar 为 `ID`（`-s` 别名已同时覆盖根入口与 `run`；根入口附着最新/新建会话，`run` 默认新建会话以保持脚本隔离），同步修正 `docs/command-ux.md` 中 `entry=None` 的子命令与 `goal/commands.py` 路径。
- [x] **修复 `/export md` 丢弃 `read` 输出与转义漏洞，并对齐用法字符串**：[`output_reuse.py`](output_reuse.py#L162-L163) 在 `presentation=""` 时回退 `output.text`，新增动态反引号围栏 `_markdown_fence` 并转义 `</details>`；`parse_export_args` 已支持 `.jsonl`/`.md`/`.markdown` 扩展名推断，[`input_catalog.py`](input_catalog.py#L40) 与 [`docs/command-ux.md`](../../../docs/command-ux.md#L64) 已对齐为 `[md|markdown|jsonl] [path]`，[`command_actions.py`](command_actions.py#L231) 补全 `markdown`/`jsonl`。

### 补全、命令与导航体验

- [x] **合并 `@path` 与 `@<scheme>://` 补全通道**：[`completion.py`](completion.py) 已收敛为单一 `_CompletionRound` 与 `CompletionController.apply()`（裸 `@` 分类面板与更多 `scheme://` 保留为可选增强）。
- [x] **补全可见性与一致性**：
  - [x] **文档同步（`/palette`/`/edit`/快捷键）**：`docs/command-ux.md` 已补齐 `/palette`、`/edit`、`/views` 与 `Alt+P`/`Ctrl+G`/`Alt+L`/`Alt+Up`；`/permissions`、`/hotkeys`、`/views` 均已在文档说明。
  - [x] `/effort` 无参改为交互 picker（本地具备 `THINKING_SWITCH` 且声明 `reasoning_levels` 时打开，复用 `TuiOverlayAction.SELECT_EFFORT`）。
  - [x] 补齐 `/session search` usage、空查询明确报错与 `local_argument_choices["session"]` 补全（[`input_catalog.py`](input_catalog.py)、[`command_actions.py`](command_actions.py)）；破坏性 `session prune` 保留 CLI-only，TUI 保持只读 `prune-plan`。
  - [x] 裸 `@` 补全追加 `local://`、`artifact://`、`skill://` 资源分组入口（[`completion.py`](completion.py)）；`/skills` 支持 `query`/`page`/`page_size` 搜索与分页（[`skills/commands.py`](../plugins/skills/commands.py)）。
  - [x] `/palette` 徽章核查：[`palette_editor.py`](palette_editor.py#L104-L140) 已展示所有可绑定动作（`theme.picker`/`copy.picker`/`composer.edit` 与插件命令）的有效快捷键；`/plan list` 沿用 [`input_catalog.py`](input_catalog.py#L136-L144) 最长前缀匹配语义，不加启发式特判。
  - [x] **补齐多参数补全**（[`input_catalog.py`](input_catalog.py#L198)、[`completion.py`](completion.py#L192)、[`operations.py`](operations.py#L94)）：`/session archive|unarchive|prune-plan <id>` 异步补全根会话 ID（自动按归档状态过滤），`/export md|markdown|jsonl <path>` 与 `/edit <path>` 复用 `workspace.path_completion`。（`theme.picker`/`copy.picker` 默认快捷键仍保留给 `[tui.keys]` 与 `/palette`。）
- [x] **降低结果噪音与多文件 Diff Card**：
  - [x] 精简 [`_tool_render.py`](_tool_render.py#L319-L320) 固定文案为 `"Artifacts: Ctrl+O"`。
  - [x] 状态栏默认常驻 `ctx%` 与可选 `cache%`（[`model_usage.py`](../projections/model_usage.py) → [`HeadHydration`](../sdk/_client_frames.py) → [`statusline.py`](statusline.py)）；标签由 `thm:`/`ui:` 改为 `theme:`/`style:`；`classic+native+transparent` 复用同一 `_format_context_text`（保留无底色视觉约定）。
  - [x] 修复 [`InteractiveApproval`](view_overlays.py#L572-L583) diff 预览不再隐藏非 diff 参数（仅省略被预览覆盖的 `path`/`oldString`/`newString`/`edits` 与等同于 `preview.after` 的 `content`）。
  - [x] [`_diff_render.py`](_diff_render.py) 已支持单文件与多文件 `files[]` diff card（接通 `range_edit` 与多文件 `ast_grep_replace`）。
  - [x] 队列提示文案为 `"· next turn · Alt+Up edit"`（Core 已支持在工具批次安全边界 mid-turn steer；无后续工具批次或带显式 `max_steps` 时仍在当前 run 结束后执行）。
  - [x] **一键 `/diff` 视图**：通过插件命令 [`snapshots.diff`](../plugins/snapshots/snapshots_plugin.py)（`SlashEntry(("diff",))`）提供，无客户端命令表耦合（`alt+d` 保留给 composer `delete-word-forward`）。
  - [x] **支持 reasoning 展开切换与历史浏览**（[`tui_state.py`](tui_state.py#L217)、[`rendering.py`](rendering.py#L309)、[`session_actions.py`](session_actions.py#L260)）：`Ctrl+T`（`thinking.toggle`）与 `/thinking on|off|toggle` 切换未来回合内联展开，`/thinking` 打开可滚动浮层浏览当前会话全部历史思考块（不破坏 inline append-only scrollback）。

### 浮层、审批与表单修复

- [x] **修复 `InteractiveApproval`（分页/换行/去重复 JSON/防误触/字素退格）**（[`view_overlays.py`](view_overlays.py)）：`pageUp`/`pageDown`/`space` 按 `body_budget` 翻页、仅省略被 diff 预览覆盖的参数、`[s]` 整会话授权增加二次确认（`[s/Enter] confirm · [Esc] cancel`）、`reason_input` 改用 `grapheme_spans` 退格并加 `«` 溢出滚动指示。
- [x] **修复 `InteractiveAsk` 与 `InteractiveForm` 长表单滚动**（[`view_forms.py`](view_forms.py)）：`InteractiveAsk` 防护空 `options` 并完整渲染上下文/媒体/标签；`InteractiveForm` 按 `max_rows` 跟随焦点纵向滚动并预留 `↑`/`↓` 溢出指示行。
- [x] **修复 `InteractiveMarkdown` 与自动表单**（[`view_overlays.py`](view_overlays.py#L184-L204)、[`command_actions.py`](command_actions.py#L469-L522)）：`actions` 为空时不再预留动作行/提示并转发 `max_rows`；自动表单支持 `anyOf`/nullable 与 `enum`，遇到仍无法表单化的必填 schema 时明确报错而非静默空 `{}` 调用。

## Batch Q · `tmux` 实测 TUI/UX 缺陷修复

> 源于 `tmux 3.8a` + `openrouter/openai/gpt-6-luna` 两轮端到端实测（复现了 `90×26` / `52×20` / `44×18` 宽屏与窄屏、CJK 折行、审批门、`/model`、`/palette`、`/help`、`/context`、`/todo`、`!shell`）。

### P1 · 明显误导或破坏日常交互的问题

- [x] **消除启动首帧 `no model` 闪现**：`statusline.py` 在 `snap.upgrade is None` 时暂隐 `model` 段并保留单行高度（已 hydrate 且确无模型时仍显示 `no model`），`runtime.py` 将 `app.state.upgrade` 纳入 `_immediate_render_key()`。
- [x] **修复 `/model` 加载态自相矛盾**：`InteractiveModelPicker` 新增 `is_loading`（`populate()` 清零），加载期仅渲染 `Loading model catalog…` 与 `Esc cancel`（且屏蔽无效过滤键入）。
- [x] **收敛 `/model <id>` 切换确认并提示未知模型**：`ModelSwitchDoneEvent` 与 `suppressed_reload_revision` 去重为单一短 rev 提示（`[Model switched: <model> (rev <8位>)]` / `[Effort set: ...]`)；本地 catalog 可用且不含目标模型时追加 `(not in local catalog)`（不阻断自定义模型）。
- [x] **修正草稿非空时 `Ctrl+C` 语义与退出提示滞留**：非空草稿首次 `Ctrl+C` 仅清草稿、不置 `quit_armed_at`；空草稿再按才提示退出，且在 `resize_pending()`、非 `ctrl+c` 按键及超时后自动清除，并去除与活跃取消提示的重复底行。
- [x] **修复 `52×20` 中等窄屏状态栏左侧裁切**：`shorten_workspace_tail` 优先保留完整 `…/<tail>` 或 `basename`（空间不足直接舍弃 workspace 保住模型名），实测 `52×20` 显示 `…/ws · openrouter/openai/gpt-6-luna`。
- [x] **`!command` shell 转义保留命令回显**：`dispatch_prefix_command()` 在调用前输出 dimmed 回显行（如 `! echo hello-from-shell`）。
- [x] **`/context` 首轮派发前补齐本地 catalog 窗口大小**：`context_stats.py` 无 dispatch 记录时读取 `services.config_summary().model` + `catalog_model_limits`（未知模型仍诚实保持 `unknown` / `Auto unsized`）；实测 `openrouter/openai/gpt-6-luna` 显示 `1,050,000 window · 922,000 effective input limit` 与 `[Auto gate 892.5k]`。

### P2 · 降噪、排版与常用习惯

- [x] **收紧 `Artifacts: Ctrl+O` 与 `read` 摘要展示**：`_tool_render.py` 仅在截断/部分/显式 artifact ref 或 `ref.bytes > TOOL_OUTPUT_BYTES` 时提示 `Artifacts: Ctrl+O`（1 行 `glob` 不再误提示）；`read` 静默回执按 `coverage`/`body` 渲染 `2 lines` 等行数摘要。
- [x] **消除 `edit` 卡片头部与 diff 的双重重复**：`_tool_render.py` 省略成对 `oldString`/`newString` 与 diff 型 `edits` 列表（实测 `✎ edit  path=app.py`；保留非 diff 参数；`write` 的 `content` 因 `rendering.py` 未传 `has_diff` 暂保持兼容现有单测）。
- [x] **清理审批界面 UUID 噪声与重复提示**：`InteractiveApproval` 移除 `request: <32位UUID>` 行；`overlay_actions.py` 不再重复写 `Tool approval required: <tool>` 到状态栏；常规模式新增 `y`（allow once）/ `n`（deny）别名（不影响 `reason_mode` 与整会话二次确认）。
- [x] **修复 `/palette` 硬截断与晦涩徽章**：`picker.py` 改用 `[ui]` / `[cmd]` / `[view]` 徽章；预览行改为按显示宽度与词边界截断并补 `…`（实测 `|unarchive [id]…`）。
- [x] **改善 `/help` 折行排版与常用命令入口**：
  - `format_help_rows(text, width)` 为 `help` 输出与 `TUI Controls:` 补充悬挂缩进。
  - `/subagents monitor` 精简为简洁描述与空 `hint`（保留全部 8 个 schema 字段）；`/context …`、`/snapshots …` 因 catalog 仅含 `has_input=True` 暂保留。
  - 新增 TUI 控制命令 `/usage`，复用已 hydrate 指标展示模型、token、ctx%、cache%、cost 与 speed（指向 `/trace`）。
- [x] **补 `tmux` TUI 回归脚本**：已沉淀为独立离线脚本 [`scripts/tmux_tui_smoke.py`](../../../scripts/tmux_tui_smoke.py)（内置 loopback OpenAI 兼容服务、隔离 `HOME`/`XDG_*` 与独立 `tmux -S` socket），一键复验启动、`/model`、`/palette`、`/help`、`/context`、`!shell`（含 `user_shell` 回显与输出）、多行 `Ctrl+J`、草稿 `Ctrl+C`、`52×20`/`44×18` resize 与 CJK 折行、审批门（无 raw `request:` UUID、避开 `0.3s` arrival guard 后 `y` allow-once 落盘）与流中 `Esc` 中断；已在 `tmux 3.8a` 连续实测 3/3 通过（~5–7s/轮）。
