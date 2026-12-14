# VoidCode TODO

## 让 Agent 自己发现、组合和复用能力

给一个空白会话一项任务和一个入口 `info://`。Agent 应当能找到可用能力，读懂契约，直接把一个工具返回的 URI 交给下一个工具。需要扩展时，选择符合任务的最小实现。

### URI 约定

| 入口 | 用途 |
| --- | --- |
| `info://` | 可搜索的手册首页，链接到主题和当前可用的资源目录 |
| `info://plugin` | 写插件。给出最小可运行示例、批准与加载、验证和停用方法 |
| `info://services` | 从 SDK 协议生成插件服务说明 |
| `info://resources`、`info://commands`、`info://config` | 从当前准入结果生成资源能力、命令和脱敏配置 |
| `tool://` | 列出或搜索当前可见工具 |
| `tool://<name>` | 读取一个工具的完整参数、效果和所属插件。通过 `tool://eval` 了解会话内组合与状态寿命 |

- [x] 手册用 `info://`，工具清单和 eval 说明用 `tool://`。没有旧入口、别名或重定向，已提交的事件原样保留。
- [x] 首页、单页、枚举和搜索共用[主题表](capabilities/files/info.py)。页面渲染由 files 提供，SDK 只定义通用资源契约。
- [x] `ResourceReader` 只填一次 scheme，通过已注册的处理函数推导枚举和搜索能力。只支持读取的 reader 同样出现在 `info://resources`。
- [x] `glob`、`grep`、`read` 使用同一套 SDK 资源服务。`glob` 只筛选一页候选 URI。即使这一页没有匹配项，也要继续使用返回的 `next_offset`。
- [x] reader 使用只读租约，实时状态用 `proc://`、`agent://` 等地址。需要以后核对的内容引用不可变的 `artifact://<sha256>`。每次访问都按调用方检查可见范围。

### SDK 和 Core 的边界

- [x] 一次原生工具批次固定一份工具目录。模型、SDK 和 URI 共用可见绑定。完整说明进入模型上下文才记录绑定摘要，换同名目标或参数后需要重新读取。
- [x] 读、列、搜共用调用方的目录、可见范围和取消信号，reader 只拿到只读子租约。命令、钩子、视图和脱敏配置随准入结果生成。
- [x] `CompositionDraft` 只保留 `action`、`payload` 和 `tool_allowlist`。eval 和 MCP 各自解释载荷，Core 负责挂起、恢复和结束工作线程。
- [x] 离线和在线 `show` 共用一致快照。展示与速率计算归 `projections/`，主回合与插件模型查询共用预算判断。会话列表、归档与回退共用 SDK 的 `SessionRow`。
- [x] 重复失败按工具名和完整参数判断，忽略调用 ID 和排列顺序。工具不可用用 `ToolDiagnostics` 标记。Core 只报告事实和执行停止条件。
- [x] Core 跟踪待回复的子会话，只提示会话 ID。具体回复和取消方法由 `subagents` 提供。
- [x] 配置由插件工厂解析，状态声明负责校验。写入、启动、热重载、离线升级和回退遵循同一份契约。版本不同就拒绝，停用后保留历史。
- [x] `reload` 和 `adopt` 共用版本切换事务。仍可恢复的会话随工作区切换，只有离线升级可以接管失去进程的运行。
- [x] 命令和原生工具共用 [reload](core/engine/reload.py)。插件没有单独的重载队列。当前批次完成后继续同一轮，崩溃后由用户显式 `resume`。[进程测试](../../tests/integration/test_core_activation.py)覆盖提交前后两种中断。

### 还需要验证的边界

- [x] 启动恢复时，后台任务对账和待处理工具检查分别读取事件。已由 `SqliteStore.deferred_tool_events` 共用一次启动快照扫描，并保留实际派发前的锁内复查（`test_run_coordinator_domain.py`）。
- [x] 检查租约结束时的状态、事件、预算、唤醒和观测能否一次冻结。已收口为 `FrozenStaged` 与 `driver_lease`，消除多处按位置拆装（`test_plugin_stop_commit.py`）。
- [x] 当 `tool://` reader 已准入但调用方看不到任何资源读取工具时，延迟工具仍可能只显示桩。已通过 `ToolDefinition.reads_resources` 泛化判定并保证受限子会话拿到完整契约，Core 无具体工具名硬编码（`test_deferred_tools.py`）。
- [x] 用重启和回退用例验证子会话问题与回复的关联。已按已提交事件计算 `SqliteStore.unanswered_child_questions`，移除进程内上限缓存并修复分叉检查点（`test_delegation.py`）。
- [x] 用实际失败记录评估近似参数重试和引导建议。已核对 `gpt-6-luna` 真实日志中 `edit` 变异参数连错 5 次（`seq=85, 89, 92, 95, 275`）未触发精确去重的根因：来自顶层 union 展平后 `strict: False` 与非空字段约束失配；通过简化 `edit` 为扁平 5 字段、拆分 `range_edit`（`deferred=True`）、扁平严格化 `todo`/`background_process` 及提供 `ToolDefinition.manual`（`tool://<name>`）从源头收敛，不向 `_loop_guard` 引入复杂模糊策略。

### 复用方式

| 需求 | 存放位置与生命周期 |
| --- | --- |
| 当前任务里重复计算 | `eval` 的普通 Python 函数，随会话内的工作进程消失。只恢复可序列化数据，不重放定义单元 |
| 新会话也要知道何时、如何处理 | 工作区技能 `skill://<name>`，包含适用条件、脚本或步骤、输入输出样例和验证方法 |
| 需要独立参数、权限或供其他工具调用 | 已准入插件通过 `Plugin.tool_source` 返回 `ToolContribution`，或直接声明工具。修改插件代码走现有批准和整代 `reload` |

三种用途独立选择。一个只调用一次但需要独立授权的操作也应当是工具。一个反复用来整理当前输入的函数可以一直留在 `eval`。不引入 User Function 注册表、按调用次数晋升或向每轮提示注入函数源码。嵌套调用仍受原始范围、当前权限和显式允许列表共同约束。

### Dogfood 验收

- [x] **目录一致性**。[动态工具用例](../../tests/integration/test_dynamic_tools.py)覆盖模型、SDK 单查和列表、URI 读取和搜索、所属插件、同批次修改、只读与子会话隔离。
- [x] **跨工具传递**。[长日志回归](../../tests/unit/core/test_resource_readers.py)通过 `grep` 命中的 URI 和字节位置直接读取 `artifact://`。覆盖 UTF-8、跨块分页、截断、取消和禁用 reader。
- [x] **手册自举**。[回环测试](../../tests/unit/core/test_self_bootstrap.py)从发给模型的 `info://plugin` 正文取出示例，写入工作区、`reload`，再用 `glob` 找出新工具、读取说明并调用。
- [x] **跨会话复用**。真实模型 `openai/gpt-6-luna` 在隔离工作区按失败原因分组（`logs/run1.jsonl`）并保存工作区技能 `skill://group-jsonl-failures`；换用 `logs/run2.jsonl` 启动空白会话仅给任务与 `info://`，模型自主读取并复用该技能算出准确统计，未重复造工具。
- [x] **插件生命周期**。保留[确定性回归](../../tests/unit/core/test_self_bootstrap.py)。已用真实模型 `openai/gpt-6-luna` 在 `approval_mode="ask"`（8 次审批）下自主完成新增（`greeter-v1`）、升级（`greeter-v2`）、语法错误 reload 拒绝并保留旧版 `greeter-v2`、以及 `enabled = false` + reload 停用（确认目录与 `tool://greeter` 同步消失）；后续补充 `ToolDefinition.manual`、扁平化 `edit`/`todo`/`background_process` 与静态插件上下文后，live 冒烟 7/7 一次通过。

### Neovim/Emacs 组合体验与插件反馈收敛（允许 Breaking Change）

> 原则：不做生硬模仿（不强塞 Vim 模态编辑到普通输入，不做全屏分屏 IDE，不引入破坏治理的 `vim.g`/`exec_lua` 后门）；聚焦正交可组合原语，优先减代码、清特判。

- [x] **插件反馈四通道（SDK + Core，零硬编码耦合）**：
  - `StateServices.emit_notice(message, *, level, ephemeral=False, detail_uri=None)`（`vim.notify` / Emacs `message` 语义）：落地 `EventType.PLUGIN_NOTICE` 与历史渲染，支持插件回调发出临时/持久语义通知（`plan` 与 `compaction` 已接入）。
  - 事件驱动视图刷新与缓存：`PluginViewDescriptor.parsed_data` 构造期一次解析缓存；Core 视图表按 `owner.name` 命名空间化；前台组合进度归属到真实 `origin_invocation_id`；`invoke_command` 接入 `emit_tool_progress` 与 `command_completed.invocation_id`。
  - 结构化工具进度与声明式工具卡片：新增 `ToolProgress`（`phase`/`current`/`total`/`tone`/`label`）及 `ToolSuccess`/`ToolFailure.display: UiViewData | None`（codec 严验 + 16 KiB 上界）；`shell_exec` 与 `eval` 改为自声明 `sdk.ui` 卡片，已彻底删除 TUI `_tool_render.py` 中的字段猜测与 `_content_part_text` 重复。
- [x] **人机统一自省面（Emacs `C-h` / Neovim `:inspect`）**：新增 `ActiveOverlayEntry` + `list_overlays()`，将 `list_providers`/`list_views`/`list_queries`/`list_observers`/`list_hooks`/`list_overlays`/`session_read_only`/`session_info` 透出到 `ResourceReaderServices`，落地 `info://runtime` 与 `info://session`；Hook 匹配升级为 `fnmatch` glob 模式（如 `"mcp_*"`、`"*edit*"`）并清理 `_catalog.py` 匿名 5-tuple 与 NUL 键；同步修复零配置 `/reload` 崩溃与 `[tui]` 热重载。

### 主流 Agent 体验收敛：CLI 瘦身、TUI 斜杠裁剪与 OMP 扩展能力（允许 Breaking Change）

- [x] **CLI 命令行大瘦身（清除堆砌选项与平铺 RPC 原语，统一命令树）**：
  - 精简根命令裸启动选项：移除已由 `voidcode.toml [tui]` 和 `/theme` 覆盖的一次性外观 flag（`--theme`、`--style`、`--no-border`、`--footer`、`--show-session`），仅保留连接与会话附着选项，并统一 `--session` / `--new-session` 命名。
  - 收敛 29 个平铺顶层命令为清晰树状入口：顶层保留 `voidcode`（TUI）、`run`、`resume`、`serve`、`auth <login|logout|check>`、`session <list|new|show|archive|unarchive|rewind|usage|trace|prune|prune-plan>`、`state <usage|compact|gc|adopt>`、`rpc <catalog|invoke|confirm|views|drain|answer-ask|cancel-ask|approval-policies>`，移除 CLI `--interaction` 透传，并同步更新全部单测与集成测试。
- [x] **TUI Slash Command 裁剪（只留日常真正高频有用的入口，交互全进浮层与 `Alt+P`）**：
  - 从 TUI 移除离线运维控制 `/state-gc`（收归 CLI `voidcode state gc`）及死代码 `show_state_gc_plan`/`inspect_state_gc`。
  - 将已有浮层按钮或高度重复的插件子命令与诊断面板收敛为 `entry=None`（保留浮层交互、`Alt+P` 命令面板与 canonical ID 调用）：`todo.{add,clear,edit}`（主入口 `/todo`，浮层补齐 `Clear todos` 按钮）、`goal.{set,edit}`（主入口 `/goal`）、`skills.show`（主入口 `/skills`）、`loop.{list,delete}`（`/loop list` 合并入 `/loop`）、`providers` / `providers.models`（统一走 `/model`）、`snapshots`（`/rewind` 已集成预览恢复）；`TuiControl.slash_visible=False` 将 `hotkeys` / `permissions` / `views` 留在 `Alt+P` 命令面板而不再占用 `/` 一级补全。
- [x] **新增可选官方 `ssh` 插件（基于 OMP 调研，显式白名单 + `ssh://` + `ssh_exec`）**：
  - 接入 [`OPTIONAL_BUNDLED_PLUGIN_IDS`](bootstrap.py)（默认禁用，按需在 `voidcode.toml` `[plugins.ssh]` 启用），通过 `[plugins.ssh.config.hosts.<alias>]` 显式声明主机/端口/用户/认证密钥路径、`default_cwd` 与 `read_only` 白名单（拒绝未配置主机与 `-` 开头参数注入）。
  - 基于 OpenSSH `BatchMode=yes` + `ControlMaster=auto`（不做 `sshfs` 挂载，并挂载 `Plugin.close` 清理实例私有 ControlMaster socket）：提供只读 `ssh://` [`ResourceReader`](sdk/resources.py)（远端 `sed` 按行分页支持超大日志、相对 `default_cwd` URI 往返一致、接通 `read`/`glob`/`grep`）与受 `EXECUTE`+`NETWORK` 审批门控的 `ssh_exec` 工具（UTF-8 字节安全裁剪 + 超限落盘 `artifact://`、`read_only` 拒绝、支持 `CONFIRMED_CANCELLED_STOP` 取消与超时收敛）。
- [x] **`handoff` 会话交接工作流（轻量化迁移长会话到干净新会话）**：
  - 在 `compaction` 插件中新增 `/handoff [goal]`（[`handoff.py`](plugins/compaction/handoff.py)），通过公开 SDK 契约汇总当前目标、近期对话上下文、修改/读取文件事实及 `local://plans/*.md` 计划摘录，支持模型提炼与无模型结构化输出，并给出严格 UTF-8 限幅的 Markdown 交接提示。
  - 在 SDK [`ViewAction`](sdk/_ui_nodes.py) 新增通用客户端组合动作类型 `ViewActionKind = Literal["command", "new_session", "seed_draft"]`，TUI（[`overlay_actions.py`](tui/overlay_actions.py)、[`_pump_session.py`](tui/_pump_session.py)）零耦合支持一键创建新会话并载入草稿 / 立即首轮发送 / 回填当前输入框。

### 插件作者视角的 SDK 改进项（保持零实现依赖，来自 `ssh` 插件实战沉淀）

- [x] **`ResourceEnumRequest` 过滤下推（`pattern: str | None = None`）**：[`ResourceEnumRequest`](sdk/resources.py) 新增 `pattern: str | None = None`，[`ResourceReader`](sdk/resources.py)/[`ResourceSchemeCaps`](sdk/resources.py) 新增 `pattern_filter: bool = False` 能力声明，[`glob_tool.py`](capabilities/files/glob_tool.py) 下推 `pattern`，`enumeration_page(..., apply_pattern=True)` 统一匹配语义（`ssh://`/`git://`/`skill://` 已接入，其中 `ssh://` 对纯后缀模式如 `*.log` 进一步下推至远端 `find -name`）。
- [x] **具体化 `AbortSignal` 与阻塞/回调取消原语**：[`sdk/provider.py`](sdk/provider.py) 新增基于 `threading.Event` 的具体线程安全 [`AbortSignal`](sdk/provider.py) 类（含 `wait(timeout)` / `on_cancel(cb)`）以及通用 `wait_for_abort` / `subscribe_abort`；Core [`Cancellation`](core/cancellation.py) 与 `_EventAbortSignal` 补齐 `wait()`；`ssh` 传输层已改用 `subscribe_abort` + `proc.wait`，消除忙轮询并实现毫秒级中断。
- [x] **UTF-8 字节边界裁剪与 `TextOutput` 自动落盘辅助**：[`_tool_outputs.py`](sdk/_tool_outputs.py) 新增 `clip_utf8_bytes(text, max_bytes)`，[`sdk/tools.py`](sdk/tools.py) 新增 `bounded_text_output(...)`（按 UTF-8 字节安全裁剪 + 超限自动 `spill_artifact` + 填充 `OutputBounds`）；`ssh_exec` 已直接复用。
- [x] **SDK 原生 `ResourcePage` 文本分页构造器（含远端预切片窗口模式）**：已将 `raise_if_cancelled`、`enumeration_page`（支持 `total_count=None` 与 `apply_pattern=True`）、`search_page`（支持 `force_truncated`）、`format_resource_text`、`render_text_resource_page` 与预切片窗口版 `render_text_window_page` 上提至 [`sdk/resources.py`](sdk/resources.py)，`capabilities/resource_pages.py` 保留兼容性重导出；`ssh`/`archive`/`sqlite`/`review`/`skills`/`subagents`/`files`/`exec` 已直接消费 SDK 原语。
- [x] **减少插件配置与工具声明样板**：
  - [`sdk/plugin.py`](sdk/plugin.py) 新增 `parse_plugin_config(raw, plugin_id, model_cls)`（`ssh`/`snapshots`/`compaction` 已接入）。
  - [`PydanticTool`](sdk/tools.py) 在 `__init_subclass__` 中自动从 `args_model`/`args_adapter` 派生 `ToolDefinition.input_schema`，已清理 29 个内置工具的重复手写 `input_schema=...model_json_schema()`。
- [x] **插件测试替身与受控 runtime 目录评估**：
  - 已在 [`sdk/testing.py`](sdk/testing.py) 提供零实现依赖的内存测试替身（`MemoryArtifactStore`、`MemoryResourceReaderServices`、`make_tool_context`、`make_resource_caller`），`test_ssh_plugin.py` 已采用且不再需要为纯 reader 单测启动 `Core` + SQLite。
  - 评估结论：插件级 `0700` runtime 目录与宿主只读子进程 helper 暂不提前平台化（目前仅 `ssh` 用 ControlMaster 临时目录，`lsp`/`mcp` 各自管理进程生命周期且宿主网络/密钥通道与断网 workspace 沙箱边界必须明确隔离；待出现第二个跨重启共享 socket 的插件时再引入）。

### 性能止血、核心 Bug 修复与工程基建（Batch A）

- [x] **修复 SDK 循环导入 Bug**：[`sdk/_ui_nodes.py`](sdk/_ui_nodes.py) 改为从 `.json_values` 导入 `decode_payload`，彻底消除冷进程先导入 `voidcode.sdk.provider` / `voidcode.sdk.tools` 时的 `ImportError`，并由 `test_sdk_submodules_import_standalone_without_circular_import` 独立子进程锁定。
- [x] **冷启动提速（实测 `open_core` 冷启动从 ~3.92s 降至 0.99s，热 schema 缓存 ~0.39s）**：
  - [`dispatch.py`](capabilities/providers/dispatch.py) 懒加载 `OpenAIChatCompletionsProvider`，`RegisteredProvider.model_limits()` 直接查询静态目录而不触发 SDK 实例化。
  - 新增 [`sdk/_schema_cache.py`](sdk/_schema_cache.py) 按规范 JSON 缓存 Draft 2020-12 `check_schema` 校验结果，消除启动/重载/测试中的重复元 schema 遍历。
  - [`tui/__init__.py`](tui/__init__.py) 与 [`bootstrap.py`](bootstrap.py) 懒导入 `CoreRpcClient`，[`images.py`](capabilities/images.py) 懒加载 `PIL`，[`web_fetch.py`](plugins/web/web_fetch.py) 懒加载 `markdownify`，[`sdk/_ui_nodes.py`](sdk/_ui_nodes.py)/[`sdk/views.py`](sdk/views.py) 共享懒编译的 `UiViewData` `TypeAdapter`，[`model_catalog.py`](capabilities/providers/native/model_catalog.py) 按 provider 懒校验静态目录。
- [x] **文件工具与热路径修补**：
  - [`grep_tool.py`](capabilities/files/grep_tool.py) 目录搜索遇超长行（>64 KiB minified 文件）时跳过并计数（`skipped_long_lines`），显式单文件目标仍返回 `line_too_long` 诊断；[`paths.py`](capabilities/files/paths.py) `DEFAULT_IGNORE_PATTERNS` 补齐 `.pytest_cache`/`.ruff_cache`/`.mypy_cache`/`.hypothesis`/`.codegraph`/`.next`/`htmlcov`（注：[`_read_io.py`](capabilities/files/_read_io.py) 截断读显式省略 `content_hash` 系既有防误编辑契约，予以保留）。
  - [`glob_tool.py`](capabilities/files/glob_tool.py) 修复同 `mtime` 最小堆淘汰顺序反转（保留字典序靠前路径）并按静态路径前缀缩小遍历根。
  - [`compaction_plugin.py`](plugins/compaction/compaction_plugin.py) `compaction_observer` 增加快速前置门控：远低于触发阈值或已处理事件时直接跳过 `_read_window` 全量事件流解码。
  - [`store.py`](core/storage/store.py) 启用 `PRAGMA synchronous = NORMAL`（配合 WAL），[`schema.sql`](core/storage/schema.sql) 补齐 `sessions_parent_idx` 与 `action_confirmations_session_status_idx`；TUI [`runtime.py`](tui/runtime.py) 将 spinner 刷新率降至 ~12 FPS 并增量推进 [`MarkdownStreamCache`](tui/tui_state.py) 稳定前缀；[`pyproject.toml`](../../pyproject.toml) 排除 wheel 中的 `**/TODO.md`。

### 评测基准与 Prompt-Cache 稳定性体系（Batch B，借鉴 OMP `metaharness` / `edit-bench` / `bench:compaction`）

- [x] **冷启动 & 热路径微基准（[`scripts/bench_perf.py`](../../scripts/bench_perf.py) + `mise` `bench:perf` / `bench:evals-offline`）**：固化 `import cli`、`open_core`（冷/热 + 零重 SDK 校验）、`glob`/`grep`、500 事件 SQLite 写入+回放与 40 块 TUI Markdown 流式渲染采集，支持 `--json`/`--output`/`--baseline` 对比。
- [x] **Prompt-Cache 前缀稳定性回归测试（[`test_prompt_cache_stability.py`](../../tests/unit/core/test_prompt_cache_stability.py)）**：离线锁定静态系统前缀跨多轮/失败 `skill://` 查询/`/rewind` 派生分支字节完全一致、Anthropic `cache_control` 静态/动态块切分不污染，以及重启前后工具目录序列化确定性。
- [x] **核心外轻量评测账本与确定性 Edit / Compaction 基准（[`evals/`](../../evals/)）**：
  - [`evals/ledger.py`](../../evals/ledger.py)：轻量 SQLite `experiments → runs → traces` 账本 + Markdown 汇总表。
  - [`evals/edit_bench.py`](../../evals/edit_bench.py)：确定性 Python + TS 变异夹具（6 类常见失败场景，固定 `--seed`，支持离线 `edit`/`range_edit` oracle 对比与真实 `--live --model` `open_core` 评测）。
  - [`evals/compaction_bench.py`](../../evals/compaction_bench.py)：基于真实 `core.run` + `core.rewind_session` 同前缀分叉横向对比 `full_ceiling`、`preprune_shake` 与 `/handoff` 结构化蒸馏对 5 类植入事实（含 `local://plans/`）的召回率与压缩比。

### 生产治理、容错与会话体验加固（Batch C）

- [x] **Provider 重试可见性与 `context_limit` 自动恢复**：新增 `EventType.PROVIDER_RETRY` 控制事件，[`core/retry.py`](core/retry.py) / [`_turn_provider.py`](core/engine/_turn_provider.py) 透出重试状态至 TUI 状态栏与 `/trace` span（`retry_count` / `retry_backoff_ms`）；SDK 新增通用 [`Plugin.context_overflow`](sdk/plugin.py)（[`ContextOverflowContext`](sdk/hooks.py)）钩子，[`compaction`](plugins/compaction/compaction_plugin.py) 接入后遇到 `context_limit` 可自动触发紧急压缩并重试一次（每逻辑回合严格上限 1 次，无插件时保持零隐式兜底）。
- [x] **OAuth 会话中自动刷新**：将跨进程加锁凭据存储下沉至 [`file_store.py`](capabilities/providers/native/file_store.py)（[`auth_store.py`](auth_store.py) 薄重导出），[`oauth_flows.py`](capabilities/providers/native/oauth_flows.py) 增加 `force`/`stale_access` 防并发双花检测，[`dispatch.py`](capabilities/providers/dispatch.py) 新增 [`OAuthSessionRefresher`](capabilities/providers/dispatch.py) 在临近过期前主动刷新及遇 401（`missing_auth`，流式仅限首字节前）时刷新重建适配器并严格脱敏，[`bootstrap.py`](bootstrap.py) 仅在 live admission 注入 `oauth_refresh` 元数据（绝不写入记录快照）。
- [x] **审批策略与 Loop Guard 加固**：收紧 [`governance.py`](core/engine/governance.py) [`matches_approval_policy_pattern`](core/engine/governance.py) 匹配边界（命令按 token 前缀匹配并拒绝 shell 链接/重定向/替换元字符，路径按规范化段边界匹配并拒绝 `..` 越界，彻底禁止扫描任意参数值）；[`ResumeSpec`](sdk/_client_run_models.py) 与 TUI [`InteractiveApproval`](tui/view_overlays.py) 新增 `[p]` 安全前缀范围授权（`cmd:` / `path:`）；[`_loop_guard.py`](core/engine/_loop_guard.py) 按失败调用签名追踪连续失败（同批混有无关成功 `read` 时不再归零，同时保留先前失败调用转成功时的真进展重置）。
- [x] **SQLite FTS5 跨会话全文搜索与 `/rewind` 可选死胡同摘要**：[`schema.sql`](core/storage/schema.sql) 升级至 v12 新增零外置依赖 `session_search_fts`（FTS5 `unicode61`，随事件写入/分叉同步、随 `prune` 清理），提供 [`SqliteStore.search_sessions`](core/storage/session_queries.py)、WS RPC `session.search`、离线 CLI `voidcode session search <query>` 与 TUI `/session search <query>`（`/session ?<query>`）；[`rewind_session`](core/engine/session_rewind.py) 支持 `carry_summary=True` / `branch_summary`（CLI `--carry-summary`、TUI `/rewind [turn|last] --summary`），以 `cache_scope="dynamic"` 系统消息将放弃分支的试错/失败摘要带入派生分支而不破坏静态提示缓存前缀。

### 代码品味与后续收敛

- [x] 已拆分 `src/voidcode/_config_toml.py`（从 `config.py` 拆出 TOML 序列化与外科更新并统一 `NON_REMAPPABLE_EDITOR_KEYS`）、`src/voidcode/plugins/plan/_storage.py`（从 `plan_plugin.py` 拆出状态与 `local://plans/` 存储），以及 `src/voidcode/tui/palette_editor.py`（从 `session_actions.py` 拆出 `/views`/`/palette`/`$EDITOR`）。
- [x] 已拆分 `src/voidcode/core/engine/turn_execution.py`（1344 → 699 行），抽离停机与审批决策 [`_turn_outcomes.py`](core/engine/_turn_outcomes.py)（406 行）与回合派发/流式聚合同 [`_turn_provider.py`](core/engine/_turn_provider.py)（476 行），并彻底拆除 [`CoreTuiApp`](tui/terminal_app.py) 的 7-Mixin 多重继承，改为 7 个显式组合协作者（`registry.py` 经核对几乎全为纯声明式 `PROVIDER_TABLE`，不按行数硬拆）。
- [x] 已收紧边界 `Any` 泄漏：`src/voidcode/config.py`、[`_client_protocol.py`](sdk/_client_protocol.py)、[`client.py`](tui/client.py)（`show`/`complete_paths`/pending futures/streams）与 [`local_client.py`](tui/local_client.py)（`show`/`complete_paths`）已收敛为 `object`/`Mapping[str, object]` 与强类型协议，并在 `client.py` 显式校验 `list_sessions`/`drain` 响应形状。

### Core 极简化瘦身（Batch D）

> 目标：让 [`core/`](core/) 回归最小可信执行内核（追加式事件流 + 单会话受控回合 + 插件运行时/租约/热重载 + 不可绕过的硬边界），把策略启发式、离线维护与传输中间件尽量移出 Core。

#### 低风险优先抽离（立即执行）

- [x] **把 `ToolCallLoopGuard` 移出 Core 成为内置插件 `plugins/loop_guard`**：在 [`InvocationFinishedFact`](sdk/hooks.py) 补充由既有事件派生的中性字段（`arguments_digest`/`batch_sequence`/`interrupted`，零 DB schema 变更）；在 SDK/Core 新增通用回合前门控 [`Plugin.before_turn`](sdk/plugin.py)（返回 [`TurnAbort`](sdk/hooks.py) | `ContextContribution` | `None`）；删除 `core/engine/_loop_guard.py`，新建可配置、可禁用的内置插件 [`plugins/loop_guard`](plugins/loop_guard/__init__.py)（`warn_after`/`stop_after`），零插件 Core 保持零内置循环检测兜底。
- [x] **把离线维护 / GC / 分支清理迁至 [`src/voidcode/maintenance/`](maintenance/__init__.py)**：将 `core/state_usage.py`、`core/state_gc.py`、`core/_spool_gc.py`、`core/_file_references.py`、`core/storage/prune_plan.py`、`core/storage/pruning.py`、`core/storage/_references.py` 及 `prune_state_branch`/`compact_state_database` 迁出 `core/`，同步移除 `Core.session_prune_plan`/`Core.state_gc_plan` 包装（外层 CLI / RPC / `LocalCoreClient` 直接调用 `voidcode.maintenance`），并补充 Core 依赖方向守卫测试（[`test_core_direction.py`](../../tests/unit/core/test_core_direction.py) 禁止 `core/` 导入外层、插件或共享能力）。
- [x] **把 `/rewind` 死胡同摘要启发式迁至 [`src/voidcode/projections/rewind.py`](projections/rewind.py)**：将 `summarize_abandoned_branch` 迁出 `core/engine/_rewind.py`，[`Core.rewind_session`](core/engine/__init__.py) 仅接受纯数据 `branch_summary: str | None`，外层 CLI / RPC / `LocalCoreClient` 在 `carry_summary=True` 时通过 `prepare_branch_summary` 生成摘要并传入。
- [x] **把 Provider 传输层重试迁至 [`src/voidcode/capabilities/providers/retry.py`](capabilities/providers/retry.py) 并消除流式重试重复**：在 [`ProviderTurnRequest`](sdk/provider.py) 新增 [`ProviderRetryNotice`](sdk/provider.py) 与 `on_retry` 回调；将 `core/retry.py` 与 `_turn_provider.py` 重复的流式首字节前重试循环统一收口至 `capabilities/providers/retry.py` 并由 `RegisteredProvider` 包装（另提供 `RetryingTurnProvider` 供独立适配器复用）；删除 `core/retry.py`，Core 仅单次派发并将 `on_retry` 转发为 `EventType.PROVIDER_RETRY` 观测事件。
- [x] **审批前缀匹配与建议去重抽离出 Core**：将 `governance.py` 与 `tui/view_overlays.py` 重复的 `shlex`/路径段归一化与 `cmd:`/`path:` 规则逻辑统一收口至 [`sdk/_approval_patterns.py`](sdk/_approval_patterns.py)，Core 零耦合 shell/路径词法解析、代码净减少。

#### 需进一步取舍/讨论的结构项（Tier 2，避免“为搬层造胶水”）

> 原则：不为“好看”把强耦合系统搬出 Core 而新增多层胶水协议；只有真能简化整体架构或确认可降级产品语义时才动。

- [x] **整体删除 `cron` + `wakeups` 与 `workflows` + 插件侧 `background_actions`**：
  - 删除 `plugins/cron/` 与 Core `wakeups` 表、`core/engine/wakeups.py`、`core/storage/wakeups.py`、`core/services/_wakeups.py`、`EventType.WAKEUP_FIRED`、`WakeupFiredFact`、`core.tick()`、`PruneBlockerKind.WAKEUP` 及 `croniter` 依赖。
  - 删除 `plugins/workflows/`、`examples/workflows/`、SDK `Plugin.background_action` / `BackgroundContext` / `BackgroundActionStatus` / `ScheduledWorkServices`、`core/services/_background.py`、`ToolContext.background_action_id`、`Core.wait_background_actions` / `Core.cancel_background_action` 及 CLI `--wait-background`/`--wait-timeout`，仅保留底层工作循环继续服务 `foreground_composition`（`eval` 与 `mcp` elicitation），SQLite schema 升至 v13。
- [ ] **暂不动（强拆只会增加胶水/破坏原子不变量）**：`processes/` + `sandbox.py`（9 处租约/rewind/read-only 刚性不变量）、`delegation/`（`root_budgets` + `session_child_bindings` + 级联 `/rewind` 事务保护，Pi 调研对比已印证不可被外置临时进程替代）、`foreground_composition`、`interactive_ask`、`coverage.py`、`history_renderer.py`。

### 体验打磨、工具简化与专业 CLI 收口（Batch E）

- [x] **非交互子进程环境与 `exec` 输出清洗**：[`output_clean.py`](capabilities/exec/output_clean.py) 为 `shell_exec` / `background_process` 统一注入非交互环境（`GIT_TERMINAL_PROMPT=0`、`PAGER=cat`、`NO_COLOR=1` 等）并剥离 ANSI 转义序列、进度 `\r` 覆盖行与过量空行。
- [x] **工作区 `.voidcode/commands/*.md` 提示模板**（`skills`）：[`prompt_templates.py`](plugins/skills/prompt_templates.py) 注册 `commands` / `commands.run` / `commands.enqueue`，支持工作区团队复用 prompt 模板。
- [x] **消除 `edit`/`write`/`read` 强制 `expectedHash` 隐耦合**：移除 `edit`/`write`/`ast_grep_replace` 的模型必填 `expectedHash` 与 `read(hash_only=true)` 旁路，保留内部读后写竞态检测与变更 `content_hash` 输出，`range_edit` 保留可选 `expectedHash` 乐观锁。
- [x] **声明式专业 CLI 与 `evals/` 修复**：
  - [`_cli_schema.py`](_cli_schema.py) 建立单源 CLI 声明树驱动 `_cli_parser.py` 与 `_cli_completions.py`（`bash`/`zsh`/`fish`）；[`_cli_render.py`](_cli_render.py) 提供 TTY 自适应人体友好渲染 / 管道默认 JSON（`--text` / `--json` / `-q` / `-C`）；`run` 新增 `-c`/`-i`/管道省略 `-`/实时进度，`session` 新增 `latest`/前缀解析与离线 `export`，`auth` 新增 `status`/`list`，新增离线 `voidcode doctor`（[`_cli_doctor.py`](_cli_doctor.py)）与裸客户端 `--new-session`。
  - 修复 [`evals/edit_bench.py`](../../evals/edit_bench.py)（改用 `core.reports.usage`/`trace` 及真实 `open_core` oracle 插件驱动）与 [`evals/compaction_bench.py`](../../evals/compaction_bench.py) 静态类型，并纳入 `mise` `lint`/`typecheck`。
- [x] **文档与 `TODO.md` 同步清理**：清理 [`docs/command-ux.md`](../../docs/command-ux.md) 中已移除的 `/workflow`/`/loop` 条目与旧 CLI 用法，同步 [`docs/architecture.md`](../../docs/architecture.md) 与当前 CLI 表面。
- [x] **TUI `view_type` / `UiNode` 双轨渲染收敛**：将 [`view_renderers.py`](tui/view_renderers.py)（`render_kv_rows` / `render_grid_table` + `fit_table_column_widths`）与 [`ui_layout.py`](tui/ui_layout.py) 合并共用单套 Rich Table / 左对齐 Markdown 渲染通道，抽离共享 `view_as_ui_data(...)` 消除 [`palette_editor.py`](tui/palette_editor.py) 重复视图转换分支。

## 暂缓事项

> 基线：oh-my-pi（can1357/oh-my-pi）。已有等价实现不重复造：eval 工具桥、task worktree+类型化 yield、shell 自动后台、roles 基础路由、WS RPC/CLI/TUI 入口。无触发条件不重启被否决项。

### 等待实际使用证据

- **TTSR 流规则**：需改 core 流式管线（中断/注入/重试语义），与 provider turn 风险面叠加。触发：出现可复现的规则注入场景且现有 `_loop_guard` + hooks 规则不足以覆盖。
- **Hashline 编辑**：read/grep/edit 三面改造，OMP 收益为自报且第三方复现结论不一。触发：离线回放测评证明行级锚点显著优于现行精确匹配 `edit`。
- **DAP 调试器**：新协议客户端 + 适配器矩阵，与编码主循环无关、成本高。触发：真实调试（断点/单步）成为高频诉求。
- **自动跨会话记忆**。先验证显式保存、可检查的工作区技能。若仍有需要自动保留的上下文，再评审脱敏、注入和缓存成本。
- **LSP format-on-write**：独立 formatter 插件曾被主动删除（见 CHANGELOG），无新证据不回滚；`willRenameFiles` 自动接线同理，仅在真实误改案例出现后再议。
- **ACP / stdio NDJSON RPC**：WS RPC + `SessionClient` 已覆盖程序化接入，现无编辑器集成诉求。触发：出现确定的编辑器宿主需求。

### 其他候选

- **开放事件订阅**。若跨插件协作确实需要现有类型化事实和查询无法表达的通知，再评审 owner 命名空间订阅。
- **Provider 请求观察钩**。出现可复现的请求诊断需求时，先评估只读的请求头和响应状态。改写请求另行评审。
- **工具 guidelines 字段**。仅在真实使用证明工具说明和按需加载仍不足时评审，避免扩大每轮固定提示。
- **斜杠补全扩展到第二参数位**：现有 enum/布尔补全仅首参。触发：出现真实的双 enum 自然文本斜杠命令（表单面未覆盖时）。
- **插件手册聚合**。等外部插件确实需要加入 `info://` 首页时再评估。已有资源可直接链接其 URI。
- **插件配置发现**。若插件作者反复询问配置键，由插件提供指向自身手册的 URI。复用工厂的配置定义生成示例，避免另维护一套校验规则，禁止回显凭据。
- **手册模糊搜索**。当页面数增长到现有 `grep` 难以定位主题时再评估。
- **provider fallback chain**（OMP）：per-role 有序故障转移列表 + 同 provider 多凭证轮换，切换须落审计事件；先记录真实 429/配额撞墙次数。触发：撞墙记录成立（弱成立，不先行）。
- **观察项（落在既有契约内、真实诉求出现时顺手做）**：`conflict://`/`pr://`/`issue://` 只读 `ResourceReader`、无头 Playwright `browser` 可选插件（非自研内核/桌面控制）、advisor 式只读回合审查（仅 turn 末、notes 非中断注入）、`OverlayState` Minor Mode 扩展（按实际第二个限制级模式出现时再动）、剩余 5 个含本质动态对象字段的非 strict 工具 schema（`ask`/`lsp`/`lsp_apply`/`task`/`task_batch`，仅在出现真实填参失败时再动）、会话书签/置顶（需动存储 schema，优先级最低）。LSP `typeDefinition`/`declaration` 操作已落地（与 `goToDefinition` 同形态的只读位置操作）。

### 已排除的方案

- **OMP 重终端/旁路能力（`xd://`、`resolve`、模型可调 `checkpoint`、`computer`、`tts`/`omp-voice`、`generate_image`、`collab-web`、`sshfs` 挂载）**：`xd://` 破坏强类型工具治理边界；`resolve`/`checkpoint` 与 VoidCode 审批门/`snapshots`/`/rewind` 重复；桌面鼠键控制/语音/协同网页超出最小精悍编码 Agent 定位；远程访问仅用纯 OpenSSH 通道，不做 `sshfs` FUSE 挂载。
- **OMP 特殊运行时/噱头方案（SnapCompact 像素位图压缩、QuickJS/WASM Codemode、8 万行 Rust N-API 重写）**：SnapCompact 依赖视觉计费套利且有代码/哈希 OCR 误读与缓存失效风险（仅借鉴其 `bench:compaction` 评测方法）；VoidCode 已有受管 Python `eval` 桥，不维护第二套 JS/WASM 运行时；先消除 Python 急切导入与全表扫描即可压低冷启动与热路径延迟，不引入跨语言编译维护面。

- **Engine mixin**。继续使用职责单一的 manager 和窄 Host 协议。`CoreLifecycle` 只保留状态、锁与会话原语。
- **单插件热替换 / 无事务重源**：与不可变快照+整代原子切换模型冲突；Neovim 重源叠加是反面教材。触发：整代切换成本被实证为自举频率瓶颈且事务替代方案成熟。
- **无沙箱自由代码执行**（`exec_lua` 式后门）：自举代码必须过准入与批准门。触发：无（治理模型是产品根基）。
- **项目信任门第二套体系**（Pi `trust.json`）：工作区准入+记录配置已覆盖加载面。触发：插件分发出现多来源信任分级需求。
- **包管理/lockfile UI**（vim.pack/lazy 式）：插件发现三路径（捆绑/.voidcode 发现/显式 path）已够。触发：出现真实分发/版本锁定诉求。
- **全局可变 option 文化**（Neovim `vim.g` 穿透）：配置仍走类型化准入面。触发：无。
- **多态虚拟 URI 写入（非 `local://` 方案如 `edit notes://` 等）**：会与 `ResourceReader` 的纯只读检查契约冲突。已收敛落地方案：统一由 Core `local_store` 管理会话隔离的真实磁盘目录 `state_dir/local/<session_id>`（`local://`），让 `files` 工具直接编辑 `local://plans/<NN>-<slug>.md`（替代 `plan_draft`，同会话多份计划并存）与 `web_fetch` 输出（`local://web/`，替代 `web://`）。其它只读 URI（`info://`/`tool://`/`artifact://` 等）继续保持纯只读契约。触发：无。
