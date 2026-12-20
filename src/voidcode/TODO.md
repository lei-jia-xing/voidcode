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

- [ ] **收口重复基础工具函数**：
  - 模糊匹配 3→1：合并 [`core/engine/_resources.py`](core/engine/_resources.py#L117-L137) 与 [`path_queries.py`](capabilities/files/path_queries.py#L202-L223) 的逐字符克隆实现（并评估统一 [`tui/picker.py`](tui/picker.py#L30-L57)）至 `sdk/`。
  - 截断/校验/序列化统一：`truncate_utf8`（`todo/text.py` vs `skills/limits.py`）、`_bounded_text`（`mcp/_prompts.py` vs `mcp/_resources.py`）、`_non_negative_int`/`optional_text`（`todo/state.py`、`compaction_plugin.py`、`context_stats.py`、`plan/_storage.py`、`goal/state.py`）、`canonical_json`（收口 12+ 处内联 `json.dumps(..., allow_nan=False)`）、URI 解析统一用 `urlsplit`（取代混用的 `urlparse` 与 15+ 处 `.partition("://")[2]`）。
  - 编解码去重：合并 [`model_query.py`](core/engine/model_query.py#L134-L194) 与 [`sdk/child_schema.py`](sdk/child_schema.py#L24-L88) 的结构化查询校验（统一返回形态）；清理 [`sdk/codec.py`](sdk/codec.py#L43-L56) 与 [`sdk/json_values.py`](sdk/json_values.py#L68-L82) 的重叠容器转换及 [`json_values.py`](sdk/json_values.py#L47-L48) 的死重复判断；评估 `decode_payload`（`:98-104`）直验 Python 对象而非重新 `json.dumps` 再 `validate_json`。
  - CAS 重试循环 2→1：统一 [`snapshots_plugin.py`](plugins/snapshots/snapshots_plugin.py#L335-L351) 与 [`todo/mutations.py`](plugins/todo/mutations.py#L52-L68) 至共享 helper（扩展 [`capabilities/plugin_state.py`](capabilities/plugin_state.py) 支持 `scope="workspace"`）。
- [ ] **合并两套 `@` 补全通道**：将 `workspace.complete_paths` 与 `resource.complete` 收敛为统一补全契约与单一 `CompletionController` 状态机（消除 `_PathCompletionRound` / `_ResourceCompletionRound`、`apply()` / `apply_resource()` 镜像代码），支持裸 `@` 分类面板与更多 `scheme://`（见 [`tui/TODO.md`](tui/TODO.md#batch-n-真实缺陷与交互收紧)）。
- [ ] **清理无兼容包袱的遗留路径**：
  - 删除 `awaiting_approval`（统一保留 `waiting_kind`，涉 `sdk/services/projections.py`、`core/delegation/_controls.py`、`plugins/subagents/` 共 5 处）。
  - 删除兼容重导出门面：`plugins/find/find_tool.py`（90L）、`plugins/ast_grep/ast_grep_tool.py`（75L）、单用途 `plugins/subagents/tools.py`（16L）。
  - 删除 `hooks` 的 `"backcompat"` 与 `legacy_commands`（`hook_config.py:33,48`、`hook_executor.py:165-170`）。
  - 评估清理 `compaction` 无校验意义的 `continuity:<sha256-16>` 标签、`core/storage/continuations.py:193` 旧兜底、`goal` 旧 `user`-role 提示注入。
- [ ] **收口分层泄漏与评估巨型门面**：
  - 理清 `tui/`（`stream_handlers.py`、`local_client.py`、`operations.py`、`events.py`、`completion.py`、`shell_completion.py`、`artifact_viewer.py`、`artifact_actions.py`）对 `core/` 与 `capabilities/` 的直接依赖，以及 `transport/`（`rpc.py:15`、`projection.py:105-107`）对 `capabilities/` 的直接引用。
  - 评估 `Core`（887L 中 73/86 方法为单行转发）与多层 mixin 链（`core/delegation/` 7 层 3,344L、`core/plugins/` 6 层 2,721L、`core/services/` 9-mixin 2,062L、`plugins/mcp/` 4-mixin）。
- [ ] **插件状态/配置单源化与默认集瘦身**：详见 [`plugins/TODO.md`](plugins/TODO.md#batch-n-契约统一与人体工学收紧)（Pydantic 单源 `StateSchema` + `parse_plugin_config`、`skills` 双重 `enabled` 开关、`skills` `cache_scope` 拆段、`loop_guard` 去轮询、默认工具 `deferred=True` 扩充、评估 `find`/`goal`/`todo`/`plan` 边界与 `BUNDLED_PLUGIN_IDS` 默认集合）。

### N2 · 高价值体验补齐

- [ ] **状态栏常驻上下文水位与缓存命中率**：基于已 O(1) 化的 [`RequestWindow`](sdk/hooks.py) 直接在默认状态栏展示 `ctx%` 与 `cache hit%`，消除必须敲 `/context` 才能感知压缩时机的断层。
- [ ] **一键本轮 Diff 浮层（`/diff` / `Alt+D`）**：基于既有 `snapshots` 展示上一轮改动彩色 unified diff 与单文件回滚。
- [ ] **统一 Diff payload 契约**：补齐 `range_edit`、`ast_grep_replace`、`lsp_apply` 的 diff 输出（与 `edit` 正文内联精简 diff），打通 TUI diff card、`/copy` 与 `/export`。
- [ ] **补齐 `shell_exec` 失败诊断与 `.voidcode/agents` 发现**：详见 [`plugins/TODO.md`](plugins/TODO.md#batch-n-契约统一与人体工学收紧)。
- [ ] **补齐 `InteractiveApproval` / `InteractiveAsk` / `InteractiveForm` / `/effort` picker / 思考过程展开**：详见 [`tui/TODO.md`](tui/TODO.md#batch-n-真实缺陷与交互收紧)。

## 架构保留边界（暂不动）

- **Core 暂不拆出的强耦合不变量**包括 `processes/` 的租约、`/rewind` 与只读约束，`delegation/` 的 `root_budgets`、`session_child_bindings` 与级联 `/rewind` 事务保护，以及 `foreground_composition`、`interactive_ask`、`coverage.py`、`history_renderer.py`。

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
