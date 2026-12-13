# TUI TODO

## 目标

TUI 是服务端事件流之上的内联终端客户端：不持有业务真相，不维护客户端命令表，所见即持久事件的投影。

- **用户友好优先**：TUI 是后续产品体验的核心重点——slash command 保持简练收敛，不无脑堆叠子命令和长参数，复杂交互优先交给直观的定制交互式浮层/向导承担。
- **看得见**：任何时刻都能看出 Agent 在做什么、在等什么、已花多少——运行、工具、子 Agent、排队追问、审批、上下文与用量。
- **控得住**：任何时刻都能中断、决策、追问，草稿永不丢失。
- **失败留痕与报错清晰**：错误、拒绝与配置/环境失败原因必须直白可见地写进滚动历史（不截断关键原因、不一闪而过或掩盖在状态行）；不可用就明说，不静默降级。
- **找得回**：会话可辨认、输入历史跨重启可用，二者都来自持久事件而非客户端缓存。
- **终端可靠**：resize、滚动历史、多行输入、浮层、图片下光标与布局始终正确；模型/插件文本中的控制字符永不到达终端。
- **不越界**：工作区访问走插件与查询契约，嵌入/远程差异由客户端能力声明表达，不靠 `isinstance` 判断。
- **可维护**：小模块、强类型、渲染为可单测的纯函数。

非目标：全屏 alt-screen 应用；客户端命令表或点号斜杠别名；fork/undo/回退；客户端自行缓存的审批策略。

## P0：可见性与失败留痕

- [x] **让后台子 Agent 状态可见，沿现有 monitor 进入跟进与结果。**
  - 通过通用 `PluginViewDescriptor(live=True, live_action=...)` 契约在输入框上方实时投影活跃子任务（每行显示标签、状态 `running`/`approval`/`queued`/`failed`/`interrupted`、最近活动、已用时间），并提示 `Alt+A monitor` 入口进入现有 monitor 交互（无活跃/等待/排队子任务时自动收起，TUI 与 `subagents` 插件零硬编码耦合）。
  - 依赖：`plugins/TODO.md` 子 Agent 状态投影（已完成）。
- [x] **运行失败原因进入 transcript。**
  - `content_rows` 与 `CoreApp` 现复用持久 `TranscriptRun` 的 `error` / `reason` / `stop_cause`，与实时 `run_notice_rows` 保持一致，不再只显示泛化的 `Error: Run failed` / `Interrupted`。
- [x] **排队追问可见、可撤回。**
  - composer 上方实时显示服务端排队的追问列表，支持 `Alt+Up` 在认领前按 `expected_revision` 原子撤回并还原回输入框编辑（服务端事件留痕，无客户端假队列）。
- [x] **运行状态带时间与并行明细。**
  - 边框状态在运行及并行工具期间显示已用时间并列出并行工具名（最多 3 个及 `+N`）。
  - 上下文占用接近窗口时页脚变色提醒（`>=80%` warning 黄色，`>=95%` error 亮红）。

## P1：交互完整性

- [x] **审批门支持会话级放行与带理由拒绝。**
  - TUI `InteractiveApproval` 现提供 `[a]` allow once, `[s]` allow for session, `[d]` deny, `[r]` deny with reason（带理由拒绝文字输入），并调用带 `grant_session_policy` 和 `reason` 的 `client.resume`。
- [x] **接通模型交互式问答（`ask`）浮层。**
  - `InteractiveAsk` 浮层完整支持表单文本输入与多选项切换（Space/x 切换，Enter 提交，Esc 取消），`stream_handlers.py` 与 `terminal_app.py` 完整接通 `core.ask_requested`、`pending_ask` 以及 `answer_ask` / `cancel_ask` 客户端方法。
- [x] **支持在 Composer 中附加/粘贴图片（`ImageAttachment`）。**
  - `Alt+I` opens a path prompt for local images without touching the draft/caret; extension and magic bytes must match (PNG/JPEG/GIF/WebP), one image ≤2 MiB, total ≤2 MiB, at most 4, with violations shown in the transcript.
  - `Alt+V` asynchronously reads the system clipboard: only image targets declared by `wl-paste`/`xclip` or one `text/uri-list` local image URI are read; ordinary text is never treated as a file path; unavailable clipboard reports `Clipboard image unavailable`. `Alt+R` removes the last pending image; pending items show name, type, size and the removal key.
  - 待发图片随 `RunSpec.images` 进入空闲运行与排队追问（core 已用 artifact 引用溢出/回填）；发送失败/升级拒绝会在草稿为空时恢复图片。`Alt+Up` 撤回已排队追问只能恢复文本，`image_count > 0` 时明确提示图片不能在 composer 中重新编辑。
- [x] **修复流式思考输出丢失与落盘思考 trace 折叠。**
  - `_live_stream_rows` 现将 `_stream_reasoning` 内容实时展示为 `Thinking… (N chars)`；落盘后 `render_thinking` 默认以 `Thought (N chars) · <preview>` 紧凑单行折叠展示，避免输出刷屏。
- [x] **会话列表可辨认。**
  - `_present_sessions` 现展示格式为 `{session_id[:8]} · turn {turn} · {summary or status}`，支持从首条用户消息持久投影会话主题。
- [x] **输入历史跨重启可用。**
  - TUI 启动与会话切换时从持久事件流加载历史输入至 composer，实现跨会话重启持久还原（已确认不需要 `Ctrl+R` 搜索交互）。
- [x] **`@path` 补全走工作区查询契约。**
  - files 插件注册 `workspace.path_completion`（前缀/模糊、递归深度、忽略规则、确定排序、结果与字节上限、frozen 请求/结果）；插件禁用即 `QueryUnavailable`，TUI 不再读本地文件系统。
  - TUI 经 `workspace.complete_paths` 异步请求（本地与 RPC 同一契约），显式 `**` 段（`@src/**`、`@src/**/frag`、`@**/frag`）将递归深度设为 6，无标记仍为深度 1；前缀命中优先，只有前缀为空时才执行一次按请求目录下相对路径的模糊匹配。同一时刻仅一个在途请求 + 最新待发前缀；只有 serial、会话/代次、草稿与光标都匹配的回复才更新弹窗，旧回复/取消/切会话均丢弃，草稿与光标不被回复修改。不可用/契约失败在 transcript 明示一次。
  - 远程补全路径始终相对服务端工作区；`@` 编辑语义保持不变。

## P2：终端鲁棒性

- [x] **以真实终端验证 resize、滚动历史和光标重锚定。**
  - `tests/integration/test_tui_resize.py` 在真实 PTY（`tests/fixtures/tui_pty.py`）中覆盖流式输出、多行草稿/光标、审批浮层、图片路径/徽标及长滚动历史下的宽高变化：提交行各出现一次且顺序不变、底部页脚保持锚定、草稿与光标按新宽度重绘后仍落在原逻辑位置。
  - 同步修复 `render_frame`：以 `terminal.content_width` 布局。无法确认 autowrap 状态的终端会预留末列，此前按物理宽度排版会截掉页脚最后一个字符。
- [x] **修复客户端参数透传、`session.ack` 容错、Diff 展示与 `NO_COLOR` 判定。**
  - `CoreRpcClient.run`/`CoreLocalClient.run` 现转发 `RunSpec.interaction`（`resume` 原本已转发）；`session.ack` 仅忽略 `ConnectionClosed` 连接关闭竞态，其他发送失败继续上抛。
  - `_detect_color_system` 以变量存在与否判定 `NO_COLOR`，空串同样禁用颜色；Diff 卡片与 `DiffViewData` 预览显示有界双列旧/新行号，`write` 覆盖 diff（旧文件 ≤64 KiB）与 `edit` 共用同一形状分发渲染。

## P2：结构与类型收敛

- [x] **拆分 `CoreTuiApp`（约 2200 行、约 50 个状态字段）。**
  - `active_overlay`、`pending_approval`、`queued_confirmations`、`_suspended_live` 合并为一个类型明确的 overlay 栈，消除互相同步的分支。
  - 斜杠/路径补全（`_completion_candidates`、`_sync_slash_completion`、`_pending_path_*`）收拢为独立补全控制器。
  - `_render_composer` 的 live 区布局抽为纯函数并单测。
- [x] **消除 `Any` 与宽松 dict。**
  - `_handle_composer_key`/`_outcome` 改用 `Key`/`ComposerOutcome`；`_live_input` 与 `_suspended_live` 改为冻结 `LiveInput`/`_SuspendedLive`（event pump 按字段读取）。
  - `views.py` 与 `artifact_viewer.py` 的 `handle_key` 现返回封闭的结果类型（`OverlayCancelled`、`OverlayActionSelected`、`ConfirmationDecided`、`ApprovalDecided`、`AskAnswered`、`AskCancelled`、`ArtifactPageRequested`、`ArtifactOpenRequested`）；`InteractiveForm.values` 为有界 JSON `FormValue` 快照，`InteractiveAsk.values` 为 `AskValue`。
- [x] **以客户端能力声明替代 `isinstance(CoreLocalClient)`。**
  - `SessionClient` 现暴露冻结的 `ClientCapabilities`（`ClientCapability.EMBEDDED`/`MODEL_SWITCH`/`THINKING_SWITCH`）：本地客户端声明三项，RPC 客户端声明空集。
  - `footer_context` local `~` shortening and `/model`·`/effort` switches dispatch by declared capability; undeclared switches retain the visible refusal.
- [x] **删除重复与魔法数字。**
  - 删除 `terminal_app.py` 的重复 `_BUILTIN_BANNER`；页脚提示与退出判定共用 `rendering.py` 的 `QUIT_ARM_SECONDS`。
  - `views.py` 统一 `OVERLAY_MAX_ROWS`（22）与 `_PAGE_SCROLL_ROWS`（8），live 回退周期 `_LIVE_REFRESH_FALLBACK_SECONDS`（60s）取代两处重复字面量。

## 跨模块

- [x] **修复浮层交互、升级态计数、切会话历史与模型切换回滚细节。**
  - `InteractiveApproval.reason_mode` 同时支持 `esc`/`escape` 退出原因输入；`AskMultiSelect` 同时支持 `x` 与 `space` 切换；`RESERVED_SHORTCUTS` 补齐 `ctrl+a`/`ctrl+e`/`ctrl+u`/`ctrl+k`。
  - `_invoke_async` 在 `upgrade_pending` 拒绝时同样回收 `_commands_in_flight`；`_switch_session` 按会话保留/恢复 composer 输入历史；`switch_model` 在 `core.reload` 失败时原子回滚（或清理新建）`voidcode.toml` 并清空状态行；`_handle_followup_withdrawn` 在已有草稿时不丢弃撤回文本（改为记入 transcript）；移除 `terminal_app.py` 7 个冗余死常量。
- [x] **补齐非 PNG 内嵌解码与信号/显示参数收口（已确认不需要 `Ctrl+R` 历史搜索）。**
  - [x] 基于 `pillow` 与 `capabilities/images.py` 扩展 `artifact_viewer.py` 对 PNG/JPEG/WebP/GIF（含 EXIF 方向）的 Kitty Graphics 预览渲染与原字节打开。
  - [x] SIGWINCH 只标记脏状态，尺寸由 UI 线程在布局前采样，避免信号中断帧布局造成混合几何；补确定性测试与 handler 恢复断言。
  - [x] `show_session` 恢复文档承诺：full footer 显示当前会话前 8 位，compact/off 不显示，窄宽度优先丢弃 session，切会话即时更新。

## 后续重点：用户友好性与定制交互式 TUI

- [x] **强化全链路报错可见性与可读性。**
  - 连接断开/恢复、reconcile health 失败、排队追问、live view/catalog 刷新、模型配置读取、终端输入与剪贴板/附件失败均可见；关键原因使用控制字符安全的 multiline rows 进入滚动历史，status 仅作短摘要且窄宽度换行不丢尾部。
  - live view 刷新失败清空过期状态并按 outage 去重；畸变 session event 在 UI 边界隔离，记录 sequence/type/exception class 后继续；慢剪贴板回复带 session/generation，切会话后丢弃。
  - TUI 启动前的 config/core/connect 失败仍走明确 stderr 边界：此时没有可用 session transcript，不伪造持久事件。
- [x] **精简 Slash Commands，减少命令堆叠。**
  - [x] 本地交互去掉 `/tui` 前缀；`/session` 合并列表和切换，`/model` 专用于选模型，只读目录放在 `/providers models`。
  - [x] `/goal` 回车打开统一面板，Tab 展开子命令和用法，两条路径复用表单；TUI 命令发现只走内联补全，CLI/RPC ID 不变。
  - [x] 审计剩余插件斜杠命令，合并重复或低频入口：已将 `goal.{pause,resume,clear}`、`workflow.{pause,resume,cancel}`、`plan.status` 及 `core.{run,resume}` 交互态收敛为 `entry=None`，并在 `InputCatalog`/`CompletionController` 中基于 `argument_schema`（`enum`/`const`/`boolean`）与本地状态（`/effort`、`/theme`）补充参数级补全。
- [x] **建设定制交互式 TUI 面板与向导。**
  - [x] 会话浏览切换：`/session` 可按会话摘要或 ID 筛选后切换。
  - [x] 模型选择：`/model` 浏览配置 Provider 的内置模型目录；自定义模型仍可直接输入 ID。
  - [x] 插件与权限状态面板：`/permissions` 通过声明式 UI（`InteractiveUiOverlay`）按 owner 汇总展示已接纳能力与效应，并提供会话审批策略规则（`ApprovalPolicyRule`）列表与 `Revoke` 一键撤销交互。
  - [x] 快捷键速查 `/hotkeys` 交互面板：通过 `build_hotkeys_view` 构建声明式面板，展示编辑器按键、客户端动作、`[tui.keys]` 覆盖及插件快捷键/冲突。

## 主题、多样式与声明式 UI SDK

- [x] **Neovim 风格多主题与高亮组引擎（`themes.py` / `styles.py`）。**
  - 支持 `native`（默认 ANSI-16 零探测）、`void`、`tokyonight`、`catppuccin-mocha`、`catppuccin-latte`、`gruvbox`、`nord`、`mono` 8 套内置主题，支持 `$palette` 引用、`link` 链接解析（含环检测）、`base` 继承、`[tui.highlights]` 局部覆盖、`[tui.themes.<name>]` 工作区主题及 `$XDG_CONFIG_HOME/voidcode/themes/*.toml`。
  - 新增 `/theme [name]` 本地命令：不带参数打开带实时预览卡片（`InteractiveThemePicker`）的交互式选择器（上下实时切换预览、`Enter` 保存、`Esc` 还原）；带参数直接切换并持久化 `voidcode.toml`。
- [x] **多 Chrome 样式预设、声明式状态栏与自定义键位（`chrome.py` / `statusline.py`）。**
  - 提供 `classic` / `boxed` / `minimal` / `zen` / `rail` / `dense` 6 套预设（控制输入框轮廓、gutter、弹窗边框、`[tui.statusline]` 片段与字形），支持 `--theme` / `--style` CLI 参数与 `[tui.keys]` 重映射/解绑。
- [x] **有界声明式 UI SDK（`sdk/ui.py` / `tui/ui_layout.py`）。**
  - 新增 `view_type="ui"`（`UiViewData` + 17 种严格校验的节点原语与流式构建器，含深度与节点数上限、`WhenNode` 响应式分支、`KeyHintNode` 动态键位、OpenAPI schema 导出及 `InteractiveUiOverlay` / `live_view_rows` / `placement="statusline"` 渲染路径）。

## 代码异味（待重构）

- [x] **`CoreTuiApp` 7-Mixin 双向紧耦合。** 已抽离显式 `TuiState`/`WorkingState` 与单一职责控制器（`StreamController`、`SessionController`）；`terminal_app.py` 委托状态读写与生命周期重置至控制器并保留向后兼容属性代理。
- [x] **渲染层反向读取 App 私有状态。** `rendering.py` 的 `footer_context` / `border_status` / `render_frame` / `_render_composer` 已改为读取 App 产出的冻结快照（`StatuslineSnapshot` / `BorderStatusSnapshot` / `FrameSnapshot` / `ComposerSnapshot`），消除 `rendering.py` 内所有 `app._*` 私有字段访问；`formatting.py` / `command_actions.py` 与 `InteractiveAsk.render_rows` 已收敛为静态 `HealthModel | None` 与 `AskMultiSelect` 窄化访问，消除 `getattr` 反射。
- [x] **收敛浮层边框与列表/滚动导航样板。** `view_overlays.py` 抽出共享 `frame_overlay_panel`、`scroll_offset_for_key` 与 `move_list_index`，供 `view_forms.py`、`ui_layout.py` 与 `theme_picker.py` 复用。
- [x] **流式渲染节流、排版增强与去工具名硬编码（借鉴 OMP）。**
  - [x] 已通过 `tui_state.py` 中的 `MarkdownStreamCache`（`MARKDOWN_STREAM_THROTTLE_SECONDS = 0.1` + 增量 fence 缓存 + `speculatively_close_markdown` 未闭代码块/链接/表格行投机闭合）与 `StreamController` 将 `_live_stream_rows` Markdown 解析与 30fps spinner 解耦；补齐 `view_renderers.py` 词级 diff 强调、`fit_table_column_widths` 列优先级缩表与 `statusline.py` 弹性缩窄。
  - [x] 已在 `sdk/tools.py` 新增 `ApprovalPreviewSpec` / `ApprovalDiffPreview` / `extract_diff_preview`，在 `EditTool` / `WriteTool` 声明预览契约，由 `Core` 随 `APPROVAL_REQUESTED` 下发并在 `InteractiveApproval._structured_preview` 与 `gates.py` 消费，消除对 `"edit"` 工具名的硬编码猜测。
- [x] **统一快捷键修饰键序规范化。** `keys.py:_esc_pair`、`composer.py`、`formatting.py:normalize_chord` / `RESERVED_SHORTCUTS` 与 `config.py:_NON_REMAPPABLE_EDITOR_KEYS` 统一采用 `shift+ctrl+alt+super+<key>` 规范序，消除 Kitty 与 ESC+Shift 终端协议及 `[tui.keys]` 保留校验不一致。
- [x] **事件负载未边界解码与通道/轮询重复。** `stream_handlers.py` 全量事件负载已在读取边界解码为类型化冻结数据类，`stream_actions.py:_record_model_turn` / `_settle_stream` 不再接收原始 dict；`operations.py` 已抽出共享 `_fetch_input_view` 合并 `command_input`/`live_input` 主体；`runtime.py` 使用 `_live_input_gate` 与 `_scheduled_deadlines` 收敛 deadline 轮询；`local_client.py` 与 `overlay_actions.py` 同步抽出 `_call` / `_submit_gate_resolution` 收敛重复调用包装。

## vNext：可观测浮层、主对话 `/plan` 联动与终端日用打磨

- [x] **接入新版主对话 `/plan` 视觉指示与确认交接交互。**
  - 在 `statusline` / Live 视图清晰呈现 `PLAN` 标识及当前活跃规划模型名（通过通用 `PluginViewDescriptor` 消费，不硬编码插件名）；命令完成后自动刷新 Live 视图并流畅呈现 `/plan` Markdown 草案预览与“Approve & Execute / Exit Plan Mode”一键动作。
- [x] **无框现代默认桌面体验（`classic` 升级）、透明终端安全与极简工具输出。**
  - 默认 `classic` 预设直接替换为无框现代样式（`border="rail"`、`panel_box="borderless"`、`▎ ❯` 强调栏输入、`PanelNode` 无框分节标题线与两列对齐命令补全菜单），`boxed` / `dense` 保留传统方框样式。
  - 新增 `[tui].surfaces = "transparent" | "outputs" | "tinted"`（默认 `"transparent"`，不向 Kitty 等透明终端写入背景色块；`"outputs"` 仅对 Diff 与代码块提供柔和对比底色，`"tinted"` 对状态栏、浮层、用户消息、代码块与 Diff 行统一着底）；`edit` 调用头与 `▎ Diff:` 变更卡采用独立配色、变更统计徽标与左栏线条区分。
  - 工具调用采用通用紧凑 `key=value` 参数行；`read` 成功态显式置空人类视图（`presentation=""`）仅保留调用摘要（失败仍完整报错，完整内容仍供模型及 `Ctrl+O` 访问），`glob`/`grep`/`edit`/`write` 输出同步收敛为极简摘要与 Diff 卡，Markdown `H1` 改为左对齐排版。
- [x] **状态栏费用与速率指示、只读 `/trace` 观测面板：**
  - `[x]` `/context`：通过 `/context`（`command.input` 只读 `UiViewData` 浮层）消费 `compaction` 持久化与实时统计暴露的 `RequestWindow` 分片占用（含静/动态系统前缀与 Top 工具占用）、Prompt Cache 指标、`PrePruneSummary` / `shake` 裁剪节省与在线可回收预估。
  - `[x]` 状态栏 Cost / `tok/s` 整合（替代独立 `/cost` 命令）：`statusline` 的 `usage` 段在已知模型单价时内联呈现累计费用（如 `16.8k · $0.042`，混合未知单价时加 `~` 前缀，未定价会话维持 `X.Xk total` 不虚构 `$0.00`）；同步开放可配置 `cost` / `speed` 状态段（`speed` 按真实 Decode `tok/s` 呈现，TTFT 缺失时退回 E2E 口径，无有效耗时返回隐藏）。
  - `[x]` `/trace`：新增本地 `/trace` 触发只读 `InteractiveUiOverlay` 浮层，异步拉取 `session.trace`（含子会话树）呈现 Run → Turn → Tool/Child 层次树、`elapsed_ms`、TTFT、真实 `tok/s`、Token 与 Cost 合计及 `TruncationMetrics` 截断重读恢复率。
- [x] **输出复用与多工具实时进度。**
  - 新增 `/copy`（含可配置客户动作 `copy.picker`）从持久 `transcript` 提取代码块、结构化 Diff 与助手回复并带实时高亮预览写入 OSC 52 剪贴板；新增 `/export [md|jsonl] [path]` 无覆写导出会话记录。
  - `layout_live_region` 支持多工具并发时按有输出的工具公平分配实时尾部显示行；`Ctrl+O` 升级为可 `Tab`/`Shift+Tab` 切换当次会话全部工具 Artifact 的历史浏览器（契合 commit-once inline scrollback，不破坏终端滚屏不变式）。
- [x] **补齐跨平台剪贴板图片兜底。**
  - 为 `clipboard_image.py` 补充 Windows PowerShell（`ContainsImage` PNG + 单文件 DropList）与 macOS `osascript` PNG 读取兜底（保留“纯文本不误作路径”边界）。
- [x] **`/rewind [turn|last]` 对话衍生分叉回退与输入预填。**
  - Core 在保持原会话 `session_events` 严格 append-only 不可变（不改 Schema v7 与触发器）前提下提供 `rewind_points` / `rewind_session`（`fork_session_prefix` 复制有效前缀及匹配的 `observer_receipts` / `window_projections` 并写入 `core.session_rewound` 溯源事件）；TUI 提供 `/rewind [turn|last]` 交互选择器与直达跳转，切换至派生会话并自动预填原 prompt 与图片附件；启用 `snapshots` 时在分叉前弹出文件撤销预览与外部命令警告供确认执行。
- [x] **长会话尾部窗口重放与用量水合。**
  - `SessionFollower` 默认以 `DEFAULT_HEAD_TAIL_LIMIT = 200` 发起初始订阅，`SqliteStore` 经由 `tail_window`、`recent_user_prompts`、`latest_model_turn_before` 仅重放尾部事件，并通过 `HeadFrame.hydration`（`HeadHydration`）水合被省略前缀的 `SessionUsageReport`（累计 Token/Cost）、最新上下文 Token / Decode `tok/s`、Composer 输入历史与“已省略早期事件”滚动区提示；`after_sequence > 0` 断线重连与切换回会话保持无损事件与完整累计用量，RPC 端同步推进 `SubscriptionWindow` 避免流控窗口卡死。
- [x] **日常微调排版节奏与工作区文件快照撤销联动。**
  - `shell_exec`/`eval` 改为紧凑结构化状态徽标（exit/ns、耗时、stdout/stderr 尺寸、失败栈与 `Artifacts: Ctrl+O` 线索），`WorkingState.last_committed_kind` 保持连续单行 `read` 紧邻分组并与多行卡间隔 1 行。
  - 按需接入 `snapshots` 官方插件：TUI `/rewind` 通过能力发现联动 `snapshots.preview`/`snapshots.restore` 完成分叉前文件Undo确认与冲突保护。
- [x] **因果级联 Subagent 回退与统一副作用确认预览。**
  - 新增 `session.rewind_plan`（Transport/RPC、`CoreRpcClient`/`CoreLocalClient` 及 CLI `--plan` / `--no-cancel-active`），在 `/rewind` 提交前统一预览级联分叉的子会话、`pruned_children`、自动中止的活动子代理/进程、受影响的插件状态转换、`execute`/`network` 不可逆外部副作用边界与传入 `child_cuts` 后的工作区 `snapshots` 撤销清单；确认回退后在对话流提交简洁结构化回滚摘要行。
- [x] **`/session` 衍生分叉树状展示与来源溯源标识。**
  - [`_order_session_tree`](./session_actions.py) 与 `_present_sessions` 消费 `SessionRow.forked_from_session_id` / `forked_through_sequence`，在保留原始相对排序的前提下按父分叉深度缩进（`└ <id> (from <src>@seq<T>)`）并精准高亮重排后的 `[current]` 节点。
- [x] **拆薄接近千行的渲染与事件泵模块。**
  - `[x]` 已将 [`view_renderers.py`](./view_renderers.py)（941 → 246 行）拆分为 [`_diff_render.py`](./_diff_render.py)（306 行）与 [`_tool_render.py`](./_tool_render.py)（424 行），并将 [`event_pump.py`](./event_pump.py)（895 → 301 行）拆分为 [`_pump_runtime.py`](./_pump_runtime.py)（380 行）与 [`_pump_session.py`](./_pump_session.py)（366 行），完整保留既有公共与测试内部导出。

## vNext：插件反馈通道、统一 Picker、`$EDITOR` 与 7-Mixin 彻底收口（允许 Breaking Change）

- [x] **接通插件四层反馈（消除静默丢弃、空转轮询与形状猜测）。**
  - 消费 Core 下发的 `core.plugin_notice` 与 `core.hook_invoked`：`ephemeral=True` 显示在 footer/echo 行，`ephemeral=False` 按语义色写入 transcript 并附带 `detail_uri`；`plugin.*` 推进游标并触发去抖合并视图刷新（纯 `statusline` 视图空闲 0 Hz 零轮询）。
  - 消费声明式工具卡片 `ToolResult.display` 与结构化 `ToolProgress`（进度条/阶段状态/命令进度），已删除 [`_tool_render.py`](./_tool_render.py) 对 `shell_exec`/`eval` 的 payload 猜形状特判与 `_content_part_text` 重复，`TablePart` 改为真表格渲染。
  - 升级 [`statusline.py`](./statusline.py) 与 [`rendering.py`](./rendering.py)：按插件声明的 `ComponentStyle`/`NoticeViewData.level` 着色，删除 `TableViewData` 字符串猜色启发式，`live_view.open`（默认 `Alt+L`）可直接触发活跃 live strip 的 `live_action`；同步修复 `/hotkeys` 死键 `Ctrl+L` 与未命中 `[tui.keys]` 告警、`/permissions` 无命令插件展示、只读 `Markdown`/`Ui` 浮层、`refresh_after_ms` 透传、`InteractiveUiOverlay` 实时 spinner 与 `j/k/g/G` 滚动，以及 `/reload` 后 `[tui]` 热重载。
- [x] **共享模糊匹配、可预览 Picker、`/views` 检查器与全局 Palette（`Alt+P` / `/palette`）。**
  - 新增 [`picker.py`](./picker.py)（Unicode 多词模糊评分 + `InteractivePalette`）与 [`palette_editor.py`](./palette_editor.py)（`/views`、`/palette`、`/edit`），统一 `InteractiveChoices`、`InteractiveThemePicker`、`InteractiveCopyPicker` 的模糊过滤，为 `ChoiceOption` 增加 `detail`/`preview` 实时预览窗格（`/plan list` 已接入），并将 `"tui.*"` 魔法字符串收敛为 `TuiOverlayAction`。
- [x] **外部 `$EDITOR` 无缝联动（`Ctrl+G` / `/edit`）。**
  - `TerminalSessionControl.suspend_for_child()` 安全挂起与恢复终端原始/私有模式，支持使用 `$VISUAL`/`$EDITOR` 编辑当前 composer 草稿或工作区文件并自动回填。
- [x] **彻底拆除 [`CoreTuiApp`](./terminal_app.py) 7-Mixin 多重继承遗产。**
  - 已去掉 `ArtifactActions`/`CommandActions`/`InputActions`/`OverlayActions`/`RuntimeActions`/`SessionActions`/`StreamActions` 七重继承，改为显式组合 [`ArtifactCoordinator`](./artifact_actions.py)、[`CommandCoordinator`](./command_actions.py)、[`InputRouter`](./input_actions.py)、[`OverlayCoordinator`](./overlay_actions.py)、[`RuntimeDriver`](./runtime.py)、[`SessionCoordinator`](./session_actions.py) 与 [`StreamCoordinator`](./stream_actions.py)，并统一 [`terminal_app.py`](./terminal_app.py) 主题解析路径；基于 `local://`/`artifact://`/`skill://` 的惰性异步预览留待实际多列表场景触发时再接。

## vNext：TUI Slash Command 精简与跨会话交接

- [x] **移除 `/state-gc` 与插件冗余平铺子命令**：
  - 已删除 TUI 中的 `/state-gc`（收归 CLI `voidcode state gc`）及对应死代码。
  - 已将 `todo.{add,clear,edit}`（浮层补齐 `Clear todos` 按钮）、`goal.{set,edit}`、`skills.show`、`loop.{list,delete}`（合并入 `/loop`）、`providers` / `providers.models`、`snapshots`、`workflow.{run,status}`（收口至统一 `/workflow`）收敛为 `entry=None`；`TuiControl.slash_visible=False` 将 `hotkeys` / `permissions` / `views` 保留在 `Alt+P` 命令面板与直接执行，不再占用 `/` 一级补全。
- [x] **通用 `ViewActionKind` 客户端动作（支持 `/handoff` 一键建新会话）**：
  - TUI 零耦合支持 SDK `ViewAction(kind="new_session" | "seed_draft")`，任意插件浮层均可一键创建新会话并载入草稿 / 立即首轮发送或回填当前 composer。
