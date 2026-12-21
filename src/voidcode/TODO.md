# VoidCode TODO

> 已完成的 Batch A–E 与早期自举/体验收敛历史已归档至 [`docs/CHANGELOG.md`](../../docs/CHANGELOG.md)。

## Batch F：文档同步与残留清理

- [x] **归档已完成 `TODO.md` 历史并精简模块追踪文档**（[`src/voidcode/TODO.md`](TODO.md)、[`plugins/TODO.md`](plugins/TODO.md)、[`tui/TODO.md`](tui/TODO.md) → [`docs/CHANGELOG.md`](../../docs/CHANGELOG.md)）。
- [x] **同步失效文档与命令/插件索引**：
  - [x] [`README.md`](../../README.md)：移除失效的 `./src/voidcode/sdk/TODO.md` 链接，同步 Batch E 声明式 CLI 命令树（`run`/`resume`/`serve`/`doctor`/`completions`/`auth`/`session`/`state`/`rpc`）与当前内置/可选插件斜杠命令表。
  - [x] [`AGENTS.md`](../../AGENTS.md)、[`docs/README.md`](../../docs/README.md)、[`docs/architecture.md`](../../docs/architecture.md)、[`docs/contracts/plugin.md`](../../docs/contracts/plugin.md)、[`docs/testing.md`](../../docs/testing.md)：统一 `schema v13` 描述，补齐 `eval`/`loop_guard`/`ssh`/`archive`/`sqlite` 插件索引，清理已删除 `cron`/`wakeups` 的过时描述。

## Batch G：Agent 能力深化与评测闭环

- [x] **扩展 `evals/` 量化评测套组**：
  - [x] 新增 [`evals/discovery_bench.py`](../../evals/discovery_bench.py)：离线 loopback + `--live` 评测空白会话从 `info://` → `tool://` → `skill://` → `eval` 的自主发现、工具交接与准确率/Token 账本记录。
  - [x] 新增 [`evals/delegation_bench.py`](../../evals/delegation_bench.py)：基于真实 `Core` + `subagents` 与隔离 `git worktree` 评测并行 `task_batch` 干净合并与冲突保留路径。
  - [x] 接入 [`evals/__main__.py`](../../evals/__main__.py)（`discovery` / `delegation` / `all`）。
- [x] **Worktree 冲突诊断闭环（`conflict://` 只读 `ResourceReader`）**：
  - [x] 在 [`capabilities/worktrees.py`](capabilities/worktrees.py) 与 `subagents` 新增只读 `conflict://` 资源读取器，支持枚举保留的冲突 worktree、查看摘要与冲突文件差异/标记段，并在 `worktree` 冲突摘要中附上 `conflict://<worktree_id>` URI。
- [x] **子 Agent 等待原因分化与主动 `ask`/审批切换闭环**：
  - [x] 在 Core `delegation` 与 SDK [`DescendantNode`](sdk/services/projections.py) / [`ChildOutcome`](sdk/services/projections.py) 区分 `waiting_kind: Literal["approval", "ask"] | None`、`pending_request_id` 与 `pending_title`（保留 `awaiting_approval` 向后兼容）。
  - [x] 在 SDK [`ViewActionKind`](sdk/_ui_nodes.py) 新增 `"switch_session"` 动作并在 TUI [`overlay_actions.py`](tui/overlay_actions.py) 接通，使 `subagents` live strip、`wait` 与 `Alt+A` monitor 可直接区分 `ask` 与 `approval` 并一键切入子会话回答或审批。

## Batch H：垂直能力插件（按需启用）

三个插件均已注册到 [`OPTIONAL_BUNDLED_PLUGIN_IDS`](bootstrap.py)，默认禁用。

- [x] **[研发协同 `forge`](plugins/forge/README.md)** 支持 GitHub 与 GitLab 的 `pr://`、`issue://` 和 `ci://`。
  - [x] 通过 `gh api` 或 `httpx` 读取讨论、变更和失败任务日志。环境令牌按操作解析，配置只记录变量名。`/plan` 可用 `read`、`grep`、`glob` 分页查询。
- [x] **[无头浏览器 `browser`](plugins/browser/README.md)** 通过 [`browser`](../../pyproject.toml) extra 安装 Playwright。
  - [x] 通过 `spawn_query_service_process` 托管会话内的浏览器上下文。受治理工具支持导航、元素交互、DOM 可访问性快照和 PNG 附件，`console://` 与 `netlog://` 只读。显式开启回环调试后仍拦截云元数据地址。
- [x] **[跨语言符号索引 `repo_map`](plugins/repo_map/README.md)** 通过 [`syntax`](../../pyproject.toml) extra 读取本地 tree-sitter 语法包，无需 LSP。
  - [x] `sym://` 支持按文件或目录读取、枚举和搜索，缺少依赖时返回 `ResourceDependencyUnavailable`。移除 `edit`、`range_edit` 和 `ast_grep_replace` 的自动语法检查。

## Batch I：进程通信与插件可用性

- [x] **[`ServiceProcessTransport.read`](sdk/services/processes.py) 支持可选超时**。[Core 传输层](core/processes/_transport.py)区分超时、取消和 EOF，无超时调用保持原行为。[`browser`](plugins/browser/__init__.py) 在整次请求的剩余时间内读取分块响应，移除关闭传输的 `threading.Timer`。[测试](../../tests/unit/core/test_process_transport.py)覆盖无响应、超时后继续读取和取消。
- [x] **减少浏览器截图重复落盘**。实时服务可用 `persist_stdout=False` 关闭 stdout 持久化，默认开启。[浏览器测试](../../tests/unit/plugins/test_browser.py)验证截图可通过 PNG artifact 读取，stdout 不保存 Base64 副本，stderr 仍可供 `console://` 和 `netlog://` 查询。保留 [LSP](plugins/lsp/protocol.py) 依赖的 stdout 分页读取。
- [x] **改善 [`repo_map`](plugins/repo_map/README.md) 在大仓库的搜索**。`grep` 支持在 `sym://` 下按 `include` 和 `exclude` 筛选工作区相对路径，再应用 `max_files`。[测试](../../tests/unit/plugins/test_repo_map.py)验证第 200 个文件之后的定义、URI 与偏移量回读，以及搜索范围不完整提示。实测按路径缩小范围即可降低开销，暂不维护持久索引。
- [x] **扩展 [`doctor`](_cli_doctor.py) 的插件依赖检查**。`doctor --plugins` 按启用配置离线检查 Playwright、匹配的 Chromium、本地语法包和显式选择的 `gh`。[测试](../../tests/unit/test_doctor.py)覆盖终端与 JSON 修复建议、禁用及自定义插件、只读凭据和 SQLite 状态检查。

## 架构决策（已实施）

- [x] **系统沙箱作为[可选扩展](extensions/sandbox.py)接入**。普通安装只需 Python。[产品层](bootstrap.py)按 `[sandbox]` 配置装配隔离后端，扩展负责平台探测、[原生助手协议](../../native/sandbox-adapter/src/protocol.rs)和变更报告解码。沿用现有[进程入口](core/processes/_launch.py)，等有第二种实际后端时再评估通用 `ExecutionBackend` 接口。
  - 工具通过 SDK 的 `ToolEffect` 声明权限。Core 保留审批、只读限制、进程租约、取消、重载和回退时的生命周期管理。工具声明与[实际观测](../../docs/contracts/facts.md)分别记录。缺少可靠观测时，Shell 造成的文件变化保持未知。
  - [集成测试](../../tests/integration/test_sandbox_backend.py)覆盖一次性命令、后台任务和常驻服务。未配置沙箱时无需助手，已配置但后端不可用时明确拒绝启动。查询进程继续受只读限制，重载前启动的后台任务保留原策略。

## Batch J · Core 精简

本轮允许破坏性变更。直接删除旧接口、别名和兼容分支，同步更新仓库内的调用方、测试和文档，无需为旧版本保留适配层。

- [x] **P0 合并一次性进程的执行逻辑**。普通执行和隔离执行共用 [`run_oneshot`](core/processes/_exec.py) 的进程登记、输出捕获、超时、取消和回收逻辑。扩展负责准备启动参数和解码隔离报告。[同组测试](../../tests/integration/test_sandbox_backend.py)覆盖非零退出、输出截断、超时、取消和进程组回收。
- [x] **P0 只保留事务内的后台动作入队路径**。[工具挂起](core/engine/_tool_suspension.py)、归档和清理计划测试统一走[事务提交](core/storage/commits.py)。[存储测试](../../tests/unit/core/test_storage.py)验证回滚不留待执行动作、重复提交不重复入队，恢复时沿用提交时的根授权、预算和只读限制。
- [x] **P1 精简 [`Core` 的转发方法](core/engine/__init__.py)**。[交互提问](core/engine/interactive_ask.py)和[运行协调器](core/engine/_run_contracts.py)共用[恢复授权校验](core/engine/_resume_settlement.py)与 `captured_child_root_id`。删除重复转发，保留有授权或事务检查的入口。[子会话测试](../../tests/unit/plugins/test_subagents_waiting_gates.py)覆盖提问、恢复和根授权不匹配。
- [x] **P1 统一类型化事实投影**。[`fact_for_event`](core/facts.py) 直接返回 `PluginFact | None`，供[观察者投递](core/fact_delivery.py)和[分页读取](core/plugins/_facts.py)共用。[集成测试](../../tests/integration/test_sdk_facts.py)验证同一事件在实时投递、重放与分页读取时得到相同的事实，切换插件版本后仍以事件记录为准。仅无对应事实的事件返回 `None`，[非法字段](../../tests/unit/core/test_facts.py)在投影时明确报错。

## Batch K · 启动性能与契约检查

- [x] **同机比较两版性能**。[离线基准](../../scripts/bench_perf.py)支持 `--baseline-root`，使用同一解释器和测试数据，按轮次交换执行顺序，保留双方原始样本。[测试指南](../../docs/testing.md#performance-measurements)说明各阶段的计时范围、预热和 p95。
- [x] **减少启动和每轮请求的重复工作**。按需读取[包版本](__init__.py)、加载网络客户端和[模型目录](capabilities/providers/native/model_catalog.py)。[SDK](sdk/tools.py) 复用同一参数适配器推导出的 schema，[Core](core/plugins/_contracts.py) 在准入时记录完整定义的字符数，延迟工具按实际展示的定义计数。
- [x] **统一提供商配置入口**。[注册表](capabilities/providers/registry.py)指定各提供商的配置类型，[解析器](capabilities/providers/native/config.py)只校验已配置的条目。删除重复字段和映射，保留 `voidcode.toml` 格式。[变更记录](../../docs/CHANGELOG.md#provider-configuration-and-startup)列出内部接口调整。
- [x] **共用文件搜索遍历**。[目录遍历](capabilities/files/_search.py)统一处理排除规则、取消与文件元数据。`glob` 按搜索目录匹配并用有界最大堆保留最新结果，`grep` 按工作区路径过滤。[测试](../../tests/unit/plugins/test_file_search.py)覆盖相同时间戳、部分失败及子目录筛选。
- [x] **扩大类型检查范围**。[ty 配置](../../pyproject.toml)覆盖全部 SDK 单测和共享测试夹具。[FakeServices](../../tests/fixtures/fake_services.py) 对未声明的工具返回 `None`。

## Batch L · 长会话与回退

- [x] **量化历史增长的成本**。[离线基准](../../scripts/perf_workloads.py)增加 [`history` 和 `history-usage`](../../docs/testing.md#performance-measurements)，分别覆盖用量未知和上报模拟 token 用量的场景。同一会话连续读取 50 个不同文件，逐轮核对结果，每 10 轮计时。启动和最终用量检查不计时。
- [x] **减少历史读取和解码**。[事件分页](core/storage/event_stream.py)按需读取正文并遵守字节预算。[存储层](core/storage/_rows.py)保留独立的请求 JSON，首次读取字段时再解码并冻结。[上下文估算](core/coverage.py)只为有实测输入 token 的回合解析请求窗口。[回放](core/context_projection.py)把不可变对象直接交给 SDK 校验。
- [x] **让插件直接读取回退来源**。[`session_info().fork_origin`](../../docs/contracts/plugin.md) 返回直接来源会话和包含在内的最后一个事件序号。[快照插件](plugins/snapshots/snapshots_plugin.py)无需扫描私有事件，已有状态可继续读取。
- [x] **合并重复遍历**。[规则查找](plugins/skills/rules.py)在每次请求中只探测一次同一目录，下次请求可见新规则。[回退校验](core/engine/_rewind.py)一次扫描定位最近完整的工具批次，根会话拒绝非法切点，子会话保留最近完整前缀。

Linux、CPython 3.14.10 同机交替运行 `9abb7029` 与 `a28b800f`，预热 1 组后记录 7 组。50 轮总耗时中位数从 11.37 秒降到 2.56 秒，第 41–50 轮从 4.84 秒降到 0.80 秒。各组均未调用外部模型。

## Batch M · 性能深化与 O(1) 请求窗口

- [x] **事件前缀与投影缓存 + 热路径精简**（`b8e08e89`）：[`SqliteStore`](core/storage/store.py) 增加有界 LRU 连续前缀缓存（磁盘库用 `PRAGMA data_version` 失效），[`ContextProjector`](core/context_projection.py) 缓存不可变回放对象（artifact 结果仍每次重读），[`sdk/json_values.py`](sdk/json_values.py) 优先走内置具体类型，[`coverage.py`](core/coverage.py) 按序号 O(1) 取 intent 并仅解码 `ProviderTokenUsage`，[`grep_tool.py`](capabilities/files/grep_tool.py) 增加无正则/零上下文/区分大小写字面量快路径并按 256 行批量检查取消，[`skills/rules.py`](plugins/skills/rules.py) 单次派发缓存目录符号链接检查。
- [x] **移除内置插件启动期元模式校验**（`8322bccb`）：从 [`sdk/plugin.py`](sdk/plugin.py)、[`core/plugins/_contracts.py`](core/plugins/_contracts.py) 与 [`core/plugins/_catalog.py`](core/plugins/_catalog.py) 移除 `check_draft202012_schema`，改由 [`tests/unit/plugins/test_bundled_schemas.py`](../../tests/unit/plugins/test_bundled_schemas.py) 离线覆盖全部 `bundled_sources()`；保留动态 `result_schema` 运行期校验。
- [x] **推送式观察者去游标**（`dd1659b6`）：`skills`（state v2）与 `todo`（state v4）直接消费推送事实，删除 `cursor_sequence` 与历史分页扫描。
- [x] **请求窗口改为 O(1) 聚合桶**（`726f88e7`）：删除逐消息 `WindowSegment` 与逐消息 `sha256`，[`RequestWindow`](sdk/hooks.py) 只保留固定分类桶（`WindowBucket`）、`reasoning_characters`、`image_count`/`image_bytes`（未知保持 `None`）及按工具聚合的 `WindowToolStats`。150 轮 SQLite 库体积从 `20.9 MiB` 降至 `2.01 MiB`（`-90.4%`）。
- [x] **不可变消息复用与单遍扫描**（`3c4d32c8`）：[`ContextProjector`](core/context_projection.py) 直接复用 `USER_MESSAGE` 与内联工具结果的不可变 `ProviderMessage`，[`skills/rules.py`](plugins/skills/rules.py) 在 POSIX 相对路径快路径中避免重复构造 `Path`，[`execution.py`](core/execution.py) 与 [`fact_delivery.py`](core/fact_delivery.py) 改为单遍早退扫描，[`facts.py`](core/facts.py) 在 `MODEL_TURN` 中仅解码 `usage`。
- [x] **修复重启恢复测试竞态**（`5e4f8e28`）：[`test_collaboration.py`](../../tests/unit/core/test_collaboration.py) 在 `open_core()` 启动后台恢复前校验未恢复的 SQLite 状态。

Linux、CPython 3.14.10 同机交替运行 `2b3afe6a` 与 `3c4d32c8`（预热 1 组、记录 20 组）：`core.open_fresh` `796.0 -> 476.5 ms`（`-40.1%`），`core.next_read_turn` `16.9 -> 12.8 ms`（`-23.9%`），`files.grep_literal` `52.3 -> 46.5 ms`（`-11.0%`），`files.grep_regex_context` `102.8 -> 87.1 ms`（`-15.3%`），`history.50_turns` `2328.3 -> 762.9 ms`（`-67.2%`，20/20 更快；第 41–50 轮 `723.3 -> 161.7 ms`，`-77.6%`），`history-usage.50_turns` `2350.5 -> 722.7 ms`（`-69.3%`，20/20 更快；第 41–50 轮 `743.9 -> 153.1 ms`，`-79.4%`）。（冷启动首调 `files.glob` 受 Gen-1 GC 阈值偏移影响出现单次 13.7 vs 7.8 ms；稳态仍约 7 ms。）

## Batch N · 系统收紧、契约统一与体验修复

> 无未发布包袱，允许破坏性变更：直接删除旧接口、兼容重导出与重复实现，不留适配层。插件与工具契约明细见 [`plugins/TODO.md`](plugins/TODO.md)，TUI/CLI 交互明细见 [`tui/TODO.md`](tui/TODO.md)。

### N0 · 真实缺陷与误导性契约（已修复）

- [x] **修复 `read("local://<subdir>")` 子目录列举不可达**：[`read_tool.py`](capabilities/files/read_tool.py#L169-L179) 对 `local://` 根目录及真实存在的子目录转交 `read_local_resource`，常规文件继续走 `read_workspace_file`。
- [x] **修复二进制文件 `read` 诱导模型解码乱码**：[`_read_io.py`](capabilities/files/_read_io.py#L268-L271) 不再提示对非图片二进制文件调用 `read(path="artifact://...")`，改为说明跳过文本解码并保留 artifact URI 供专用工具处理。
- [x] **修复 `/handoff` 权限声明失真**：[`handoff.py`](plugins/compaction/handoff.py#L287) 补齐 `ToolEffect.NETWORK`。
- [x] **修复 `todo` schema `maxLength` 单位错配**：[`todo/__init__.py`](plugins/todo/__init__.py#L58-L76) 移除按码点计数的 `MAX_TODO_*_BYTES` `maxLength`，统一由 `TodoState.from_payload` 按 UTF-8 字节数校验。
- [x] **修复 `lsp` 两套不一致的 `file://` 解码**：[`lsp/rendering.py`](plugins/lsp/rendering.py#L91-L97) 复用 [`lsp/documents.py`](plugins/lsp/documents.py#L248-L259) 的 `path_from_file_uri`，删除二次 unquote 与忽略 `netloc` 的副本。
- [x] **修复 `core/engine/command_runtime.py` 重复编译 validator & 外部 `$ref` 不一致**：[`command_runtime.py`](core/engine/command_runtime.py#L437-L445) 复用 [`_catalog.py`](core/plugins/_catalog.py#L274-L278) 预编译的 `command_validator`；补齐 `sdk/plugin.py`、`sdk/result_schema.py`、`_catalog.py`、`command_runtime.py`、`model_query.py` 的 `registry=Registry()`。
- [x] **修复 `tui` 误导性提示、`/export md` 丢 `read` 输出与 CLI 示例失效**：详见 [`tui/TODO.md`](tui/TODO.md#立刻修复的缺陷与误导提示)。

### N1 · 去“各写各的”与架构收紧（零向后兼容）

- [x] **收口重复基础工具函数（已核查收敛）**：
  - [x] 模糊匹配与 UTF-8 截断收口至 [`sdk/_text.py`](sdk/_text.py)（合并 `core/engine/_resources.py` 与 `capabilities/files/path_queries.py` 的逐字符克隆 `fuzzy_rank`，以及 `todo/text.py` 与 `skills/limits.py` 的 `truncate_utf8`）；[`tui/picker.py`](tui/picker.py) 已复用 `sdk._text.fuzzy_rank`。
  - [x] 序列化与校验核查：[`capabilities/providers/native/trace.py`](capabilities/providers/native/trace.py) 与 [`plugins/eval/__init__.py`](plugins/eval/__init__.py) 已复用 `canonical_json` / `iter_canonical_json`；`mcp/_content.py` 已有单一 `_bounded_text_part`；`sdk/result_schema.py` 的 `parse_structured_output` 已统一 `model_query.py` 与 `subagents/output.py`；`.partition("://")` 保留用于无 authority 的自定义 `scheme://<suffix>` URI（避免 `urlsplit` 切碎 `netloc`/`#`/`?`）；`sdk/json_values.py:47-48` 为 `StrEnum`/`IntEnum` 子类路径（非死代码），`_wire` 与 `json_wire_value` 边界不同，`decode_payload` 依赖 `validate_json` 保证 `MappingProxyType`/严格 JSON 语义。
  - [x] CAS 重试循环已收口：[`snapshots_plugin.py`](plugins/snapshots/snapshots_plugin.py) 与 [`todo/mutations.py`](plugins/todo/mutations.py) 均已复用 [`capabilities/plugin_state.py`](capabilities/plugin_state.py)（在 `8908e32` 收口）。
- [x] **合并两套 `@` 补全通道**：[`tui/completion.py`](tui/completion.py) 已收敛为单一 `_CompletionRound` 与 `CompletionController.apply()`（无 `_PathCompletionRound` / `_ResourceCompletionRound` / `apply_resource()` 镜像）；裸 `@` 分类面板与更多 `scheme://` 保留为可选体验增强。
- [x] **清理无兼容包袱的遗留路径**：
  - [x] 删除 `awaiting_approval`（统一保留 `waiting_kind`，涉 `sdk/services/projections.py`、`core/delegation/_controls.py`、`plugins/subagents/` 共 5 处）。
  - [x] 删除兼容重导出门面：`plugins/find/find_tool.py`（90L）、`plugins/ast_grep/ast_grep_tool.py`（75L）、单用途 `plugins/subagents/tools.py`（16L）。
  - [x] `hooks` 的 `"backcompat"` 与 `legacy_commands` 已在 `8908e32` 移除。
  - [x] 已删除 `compaction` 无校验意义的 `continuity:<sha256-16>` 标签（[`projection.py`](plugins/compaction/projection.py)）；保留 `core/storage/continuations.py` `_read_parent_closed_child_seqs_locked` 以兼容缺少 `child_sequence` 的历史事件；保留 `goal` 的 `role="user"` 提示（用户提供的目标数据，非 system 指令）。
- [x] **分层依赖与门面评估（已核查，保持边界）**：
  - `AGENTS.md` 允许外层产品适配层（`transport/`、`tui/`）直接依赖 `core/` 与 `capabilities/`；`sdk/` 与 `core/` 的内向约束仍由 `tests/unit/sdk/test_sdk_direction.py` 强制校验。
  - `core/delegation/`、`core/plugins/`、`core/services/` 及 `plugins/mcp/` 现有 mixin/转发层已承载授权、事务、租约与世代隔离，暂不做无 bug 驱动的大规模重写。
- [x] **插件状态/配置与契约核查**：详见 [`plugins/TODO.md`](plugins/TODO.md#batch-n-契约统一与人体工学收紧)（`parse_plugin_config` 已全覆盖、`ask` 描述与 `/compact focus` 已补齐、`ast_grep_replace`/`lsp_apply` 已统一 `summarize_diff`、10 个低频工具已启用 `deferred=True` 节省首包 `31.1%`；`skills` 默认 `enabled=False` 属显式信任开关，`StateSchema` Pydantic 化与破坏性参数重命名保留待明确需求驱动）。

#### N1 · 插件加载、子 Agent 与进程生命周期收敛

**`/rewind` 简化为方案 B：仅根会话前缀分叉 + 旧子会话只读隔离（不再做整树级联 rewind）。** 副作用治理（停止运行中任务/进程、清理 worktree、恢复磁盘文件）与 `/rewind` 解耦为显式独立操作；原分支保持完整不可变。允许破坏性变更（涉及 SQLite schema 与 SDK 契约收缩）。以全仓库减少重复逻辑为目标，避免把同一套管理机制复制到 SDK 和插件。

##### 第一阶段 · 简化 rewind 为方案 B（删除整树级联）

- [x] **核心分叉收敛为根会话前缀复制**。[`session_rewind.py`](core/engine/session_rewind.py)、[`_rewind_plan.py`](core/engine/_rewind_plan.py) 与 [`sessions.py`](core/storage/sessions.py) 只复制根会话 `1..cut` 及其根级 `session_state_history`；已删除 `fork_session_tree`（由 `fork_session_prefix` 直调 `_fork_single_session_locked`）、`_fork_single_session_locked` 的子会话分支（`birth_root_id` / overlay / 合成 `TERMINAL` 检查点）、`_child_causal_cut`、`max_child_cuts` 与多轮重算重试循环。`copy_session_local_dir` 仅复制根会话。保留 [`_rewind.py`](core/engine/_rewind.py) 的根会话工具批次边界校验。
- [x] **删除逻辑/物理子会话映射双轨制并修正 schema 注释漂移**。已移除 [`schema.sql`](core/storage/schema.sql) 的 `session_child_bindings` 表并修正头注释与版本为 schema v14（[`SCHEMA_VERSION = 14`](core/storage/_database.py)）；已清理 [`state.py`](core/storage/state.py)、[`delegation/`](core/delegation/)、[`_children.py`](core/services/_children.py)、[`_reads.py`](core/services/_reads.py)、[`continuations.py`](core/storage/continuations.py)、[`trace.py`](projections/trace.py) 与 [`maintenance/`](maintenance/) 的映射分支；已更新 [`test_causal_subagent_rewind.py`](../../tests/integration/test_causal_subagent_rewind.py) 与 [`test_causal_rewind_effects.py`](../../tests/unit/core/test_causal_rewind_effects.py)。
- [x] **复用 `parent_session_id` 做旧子会话隔离并堵住跨分支泄漏**。不新增 `detached` 标记字段：[`_owned_child`](core/delegation/_records.py) 与 [`_owned_child_record`](core/services/_children.py) 复用 `child.parent_session_id == parent_session_id` 并通过 `child_ownership_error` 明确提示旧子会话来自 rewind 前分支、只读不可续聊。`prepare_subagents_fork` 直接返回 `None`。[`unanswered_child_questions`](core/storage/continuations.py) 已过滤 `child.parent_session_id == session_id`；`read_child_history` / `read_session_history` 严格按 `is_descendant` 拒绝旧分支子会话（方案 3A）。已验证原分支迟到问题/连续两次 rewind 与重启恢复隔离。
- [x] **副作用治理与 rewind 解耦，并清理外层泄漏参数**。`/rewind` 不再隐式取消原分支运行中子任务/后台进程（已移除 `_settle_rewind_active_effects` / `cancel_active`），仅通过只读 `source_active_children` / `source_active_processes` 提示原分支活跃工作（方案 2B）；不在提交后删除 worktree，也不新增清理命令（方案 4A）。已收窄 [`SessionForkContext`](sdk/plugin.py)（移除 `inspect_fork_effects` / `settle_fork_effects` 与子会话上下文类型），精简 [`subagents/lifecycle.py`](plugins/subagents/lifecycle.py)。同步删除 [`_client_rewind_models.py`](sdk/_client_rewind_models.py) 的 `ForkedChildReceipt` 与 `RewindEffectSummary` 旧字段，以及 [`_rewind_restore.py`](_rewind_restore.py)、[`_cli_commands.py`](_cli_commands.py)、`transport/`、`tui/` 中的 `child_cuts` 与 `cancel_active`/`--no-cancel-active`。
- [x] **精简快照跨分支因果合并（方案 1B）**。[`snapshots`](plugins/snapshots/planner.py) 已移除 `child_cuts`、`child_links`、`_descendant_sessions` 与跨会话 `chronological` 回退（仅追踪当前会话 + `fork_links`，状态 schema 升至 v2，子任务写入作为外部边界）。仅回退历史时保留磁盘内容，恢复文件走显式预览/应用并默认保护冲突文件。同步收敛 [`test_snapshots_rewind_plugin.py`](../../tests/integration/test_snapshots_rewind_plugin.py)。

##### 第二阶段 · 合并重复的执行路径

- [x] **P0 简化插件加载与整批热更新**。已修复失败的客户端 `reload` 提前落盘 private snapshot 与翻转 `implicit_default` 的问题：[`reload.py`](core/engine/reload.py) 从已提交 revision 派生 `implicit_default`（移除 [`bootstrap.py`](bootstrap.py) 的 `nonlocal implicit_default`），仅在候选构建与状态校验通过后、提交前调用 `persist_revision`（`pin()` 仍立即落盘供审批）。[`ManagedMcpManager`](plugins/mcp/mcp_manager.py) 改为懒启动事件循环线程（`lsp/owner.py`、`eval`、`browser` 原本已懒启动），[`shutdown()`](plugins/mcp/_shutdown.py) 幂等且未启用循环时不拉起线程（注入服务器状态时在当前线程直接收尾）。其余重复装配（`adopt_generation` 无 `Core` 且拒绝移除有状态插件，与热重载语义不同）维持显式边界。
- [x] **P0 合并子 Agent 等待循环**。Core 的 [`join_child`](core/delegation/_wait.py) 已透传 `admission_guard`（经 `Core` / `generation.py` / `PluginRuntime` / `ChildServices`），取消时立即唤醒并抛 `CancelledError`；[`plugins/subagents/child.py`](plugins/subagents/child.py) 移除 `JOIN_SLICE_SECONDS` 常量，无进度接收器时改为单次 `join_child` 调用（有进度接收器时仅按心跳间隔切分）；保留 [`task_batch_tool.py`](plugins/subagents/task_batch_tool.py) 零超时 `current` 探测以支持重读已交付组结果。
- [x] **P1 合并进程操作的重复实现**。[`core/processes/_background.py`](core/processes/_background.py) 提取 `_session_entries` 与 `_cancel_entries`，消除 [`ProcessHost`](core/processes/_host.py) 与 [`ProcessRegistry`](core/processes/_registry.py) 中 4 处重复过滤与 2 处重复取消循环；保留一次性命令、插件服务和后台任务各自的存活期限与错误语义。

##### 第三阶段 · 缩小 Core 的职责（已完成代码核查）

- [x] **整理子会话的创建和恢复**：已核查 [`spawn`](core/delegation/_spawn.py)（在 `8908e32` 收缩后）：确定性 `keyed_child_id` 已哈希 `parent_session_id`，不再有分叉绑定回退扫描；保留根授权、预算与工作区隔离。
- [x] **统一子任务完成结果的读取**：已核查 [`_outcomes.py`](core/delegation/_outcomes.py)、[`_delivery.py`](core/delegation/_delivery.py) 与 [`_recovery.py`](core/delegation/_recovery.py)：均以持久事件/续接表为唯一事实源，`_child_finished` 仅作进程内唤醒与缓存。
- [x] **清理只做转发的接口和继承层（已核查，保持边界）**。已核查 [`delegation`](core/delegation/)、[`plugins`](core/plugins/) 与 [`services`](core/services/)：并发策略/心跳/展示已收敛至插件（`JOIN_SLICE_SECONDS` 已移除），Core 入口保留事务、权限、租约与世代隔离边界，暂不拆分无实质重复的 mixin 层。
- [x] **评估服务进程职责下放**：核查 LSP（`lsp/owner.py` 已懒启动）与 MCP（`ManagedMcpManager` 已改懒启动）后确认：Core 保留 `spawn_service_process` 的只读/沙箱/租约与世代退出回收边界，下放启动权需新增同等复杂的授权转发层，故**保留现有边界**。

设计参考见 [Neovim 原生包加载](https://github.com/neovim/neovim/blob/master/runtime/doc/pack.txt)、[Pi 扩展工厂](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/src/core/extensions/loader.ts)与 [Pi 重载流程](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/src/core/agent-session.ts)。

### N2 · 高价值体验补齐

- [x] **状态栏常驻上下文水位与缓存命中率**：[`statusline.py`](tui/statusline.py) 与 [`model_usage.py`](projections/model_usage.py) / [`HeadHydration`](sdk/_client_frames.py) 已常驻 `ctx%` 与可选 `cache%`。
- [x] **一键本轮 Diff 浮层（`/diff`）**：[`snapshots`](plugins/snapshots/snapshots_plugin.py) 已新增 `snapshots.diff`（`entry=SlashEntry(("diff",))`），读取 CAS pre-image 并复用 [`summarize_diff`](capabilities/files/paths.py) / `ui.diff` 渲染 unified diff 与恢复动作（`alt+d` 保留给 composer `delete-word-forward` 不抢占）。
- [x] **统一 Diff payload 契约（`edit` / `range_edit` / `ast_grep_replace` / `lsp_apply`）**：[`ast_grep/replace_tool.py`](plugins/ast_grep/replace_tool.py) 与 [`lsp/edits.py`](plugins/lsp/edits.py) 均已复用 [`summarize_diff`](capabilities/files/paths.py) 输出 `diff`/`additions`/`deletions`（`files[]`），[`tui/_diff_render.py`](tui/_diff_render.py) 按形状统一渲染单文件与多文件 diff card。
- [x] **补齐 `shell_exec` 失败诊断与 `.voidcode/agents` 发现**：详见 [`plugins/TODO.md`](plugins/TODO.md#batch-n-契约统一与人体工学收紧)。
- [x] **补齐 `InteractiveApproval` / `InteractiveAsk` / `InteractiveForm` / `/effort` picker**：详见 [`tui/TODO.md`](tui/TODO.md#batch-n-真实缺陷与交互收紧)（思考过程展开切换等可选增强见同文档暂缓说明）。

## 架构保留边界（暂不动）

- **Core 暂不拆出的强耦合不变量**包括 `processes/` 的租约与只读约束、`delegation/` 的 `root_budgets` 与旧子会话跨分支只读隔离（已完成方案 B 收缩，不再保留 `session_child_bindings` 与级联 `/rewind` 事务保护），以及 `foreground_composition`、`interactive_ask`、`coverage.py`、`history_renderer.py`。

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
