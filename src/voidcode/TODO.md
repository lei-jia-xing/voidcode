# Product, Transport & Engineering TODO

涵盖外层产品装配（`bootstrap.py`、`config.py`、`cli.py`）、传输服务（`transport/`）、文档与打包（`docs/`、`pyproject.toml`、`tests/`）。

## P0：开箱即用与能力接线

- [x] **修复 `bootstrap.py` 遗漏 bundled 插件 `find`。**
  - `src/voidcode/plugins/find/` 已有完整实现、README 与单测，但 `BUNDLED_PLUGIN_IDS`（`bootstrap.py`）此前漏掉了 `"find"`；现已接入并验证。
- [x] **CLI 与 TUI 均不添加向导（`init`/`setup`）与诊断（`doctor`）命令。**
  - [x] bare CLI 交互式启动异常已改为向 stderr 打印明文错误，不再输出裸 JSON（已确认 TUI 亦不添加 `/setup` 与 `/doctor`）。
- [x] **支持声明式模型角色路由（`[model.roles]`：`smol`/`slow`/`plan`/`compaction`/`judge`）。**
  - 在 `config.py` 严格解析可选 `[model.roles]` 映射并 Fail-closed 校验；经只读查询向 `compaction`/`btw`/`find`/`review` 暴露目标模型，不将产品配置漏入 `core/`。
- [x] **仅追加事件的纯投影观测（`session.trace` Span 树与截断重读率）。**
  - 直接从现有 `session_events` 投影父子 Span/TTFT 与截断恢复频率并暴露只读 RPC 查询（`session.trace` / `CoreLocalClient.trace` / `CoreRpcClient.trace` / `voidcode trace`），不新增二级数据库。

## P1：整仓可维护性重构

从 `resume` 请求和工具分派两条调用链开始，再推进到状态读取、事件消费和其余插件。目标是让内部函数直接接收含义明确的类型，减少重复校验、运行时判型和异常转换。子系统工作见 [Core](core/TODO.md)、[SDK](sdk/TODO.md)、[插件](plugins/TODO.md) 和 [TUI](tui/TODO.md) 的 TODO。

- [x] **统一 `resume` 的入口校验与内部类型。** 贯通 CLI、RPC、本地客户端到 Core 的审批与预算提交。用 Pydantic v2 在输入边界声明共享字段约束，内部用不可变类型表达审批决定和预算扩展。依赖会话状态的审批与预算判断由 Core 负责。
  - `ResumeSpec`/`ResumeRequest` 是严格冻结的共享模型；CLI 在 `open_core` 前校验，RPC、本地客户端与 Core 不再各自复制规则。审批与根预算扩展在 Core 边界提取为 `ApprovalDecision`/`RootActionExtension`，会话、checkpoint、grant idempotency 与治理检查仍由 Core 持有。
- [x] **重写工具与命令的调用契约。** 先拆掉 `return_outcome` 控制返回形状的接口，让 Core 的执行入口始终接收带暂存变更的结果，参数拒绝也进入同一结果类型。内置工具和命令从同一份参数声明派生 schema 和解析逻辑，处理函数直接接收已解析的参数。动态工具在注册时明确声明其 JSON Schema 输入契约。
  - [x] 删除 `return_outcome`：`PluginRuntime.invoke` 始终返回 `ToolInvocationOutcome`，schema 拒绝、取消、抛错与正常返回共享同一形状。
  - [x] 新增 `Arguments`/`NoArguments`/`PydanticTool`/`PydanticCommand`，支持模型与 `TypeAdapter` union；admission 强制 schema 与声明一致。全部官方工具与命令及 Core 保留命令/`core_reload` 已迁移，handler 直接接收解析后的参数。
  - [x] 复杂操作 union 与动态 descriptor：todo 工具、workflow_run、subagents task/task_batch 已迁移到 PydanticTool（保留 allOf/union schema 与稳定错误消息）；MCP 继续使用显式 JSON Schema envelope 与 discovered descriptor。
- [x] **将 Core 的决策从执行流程中提取出来。** 优先覆盖审批、挂起、取消和恢复。让纯函数根据类型化状态产出下一步决策，由协调层执行 I/O 和事务提交。删除纯转发的 Host 方法，收敛同一内部值的多种表示，减少调用方对继承链的依赖。
  - [x] 将 pending tool-call 投影移到 `core/execution.py` 纯函数；RunCoordinator、ask、background 与 batch settlement 移除重复 Host 转发和 `TurnDriver` 继承依赖。
  - [x] **将 resume 的 batch interruption 判断提取为纯函数。** checkpoint/event validation、`RUN_RESUMED` 提交顺序和后续 drive 仍由协调器负责。
  - [x] ask 的 answered/cancelled/expired 结果与 `ASK_ANSWERED` 事件映射已提取为纯投影；原子提交与冲突转换仍由协调层负责。
  - [x] ask 挂起准入现由类型化挂起状态的纯函数决策；取消检查、拒绝上报与 park 的事务提交/事件顺序仍由协调层负责。
  - [x] 工具审批准入由类型化状态纯函数选择执行、请求或 unattended 拒绝；拒绝文案与 `APPROVAL_REQUESTED` 事务提交顺序仍由协调层负责。
  - [x] Tool cancellation preserves the report-before-stop transaction for `ToolFailure` results with execution observations; other cancelled results discard staged work, and stop cause remains sourced from the active abort token.
  - [x] `RunCoordinator` 与 `_turn_drive` 改直接通过 `store` 读取持久化会话与预算并删除 `CoreHostAdapters` 的 6 个纯转发 `store_*`/`root_budget*` 方法；`_turn_terminal.stop` 抽出纯决策 `decide_terminal_stop`。
  - [x] `RunCoordinator` 恢复审批分派抽离纯决策 `decide_resumed_approval` 与 `approval_binding_changed`，并移除未使用的 `RunCoordinatorHost.definition_of` / `CoreHostAdapters.definition_of` 纯转发。
- [x] **在读取边界解码状态和事件。** 先做 `workflows` 和 `goal` 的状态读取、`subagents` 的参数分派、TUI 的工具事件，再扩展到其他插件和适配器。消费者直接读取类型化字段。有限变体集中用 `match` 分派，开放能力沿用 `Protocol` 和能力声明。
  - `[x] workflows` 的 run/owner-state `schema_version` 解码显式拒绝非整数值（包括 `bool`）；与 `goal` 的严格整数检查一致，不改持久化格式。
  - `[x] subagents.task_batch` 的嵌套 item 由严格 Pydantic `_BatchItem` 模型解码；外部 schema、拒绝语义与持久化形状不变。
  - [x] TUI 在分派前将 `core.tool_intent` payload 解码为类型化 invocation/call/icon 值；保持已提交 cursor 与渲染顺序不变。
  - [x] MCP 缓存工具描述符的 safety 子对象由局部解码器投影为 `McpToolSafety`；缓存形状、类型宽容规则和现有拒绝文本不变。
  - [x] Core 延迟工具请求（`core.tool_deferred`）在 `core/execution.py` 边界统一解码为 `DeferredToolRequest`，共享 `find_pending_deferred_request` 与 `deferred_cancellation_draft`；`workflows` 后台入口与 `workflow.run`/`workflow_run` 同步收敛到边界解码，不再丢弃 Pydantic 结果重解析。
  - [x] `core/execution.py` 新增 `ApprovalRequestPayload` 与 `ToolIntentPayload` 边界解码；`plugins/eval` 将持久化 `namespaces` 状态与 worker 协议帧收口为 `EvalNamespacesState` / `EvalReadyFrame` | `EvalToolCallFrame` | `EvalResultFrame` 边界模型并用 `match` 分派（`_worker.py` 同步解码请求）；`plugins/hooks` 在 `HookExecutionEvent` 上直接提供类型化 `action`/`diagnostic`/`guidance` 字段。
- [x] **收敛异常处理。** 将预期的业务拒绝、等待和冲突表达为显式结果，在能决定如何处理的边界转换库异常。用 `with` 管理资源生命周期，`suppress` 用于已知可以安全继续的单条清理操作。
  - [x] Background tool waits preserve unknown captured tool/stance authority as `None`; known empty scopes stay `()` and still produce durable nested refusals.
  - [x] Todo mutation 将过期 revision 与 CAS 重试耗尽建模为冻结冲突结果；工具/命令保留原错误文案，非法操作仍抛 `ValueError`。
  - [x] `_catalog.py::_check_arity` wraps `inspect.signature`'s documented `TypeError`/`ValueError` and `Signature.bind`'s `TypeError` with the existing `ValueError` message; unrelated inspection failures propagate.
  - [x] `_persistence.py::commit_control_event` 改用 `contextlib.suppress` 简化 best-effort 清理。
  - [x] 收窄 `session_queries.py` 的事件摘要解析异常为 `(json.JSONDecodeError, TypeError, ValueError)`，抽离 `FollowupManager._mark_claimed_failed_best_effort` 统一恢复，启动恢复循环补充 `warning` 诊断日志，并将核心与 hooks 里的单步清理收敛为 `contextlib.suppress`。
- [x] **在真实调用链上评估第三方库。** 用 `workflows` 节点规划对比原生类型和 `returns.Result`，检查失败路径是否更易读、能删掉多少异常转换，以及 Python 3.14 下 `ty` 能否保留具体错误类型。原型放在插件内部。若事件入口有整层模型和转换可以合并，再对比 Pydantic v2 和 `msgspec` 对带标签事件的解码。
  - [x] `workflows` 节点规划目前有 2 个 `Query*`→`ValueError` 分支；原生 union 与 `returns.Result` 均由 ty 保留具体错误 union，但脚本边界仍需 `ValueError`，净转换无减少，推荐标准库 union。背景 action 入口无完整模型/转换层可合并，Pydantic/msgspec 比较条件不成立；不引入依赖。
- [x] **按可观察行为验收每批迁移。** 迁移完调用方后删除旧路径并运行 `mise run check`。覆盖 CLI/RPC 契约、参数拒绝与错误分类、只读批次的提交顺序、取消、SQLite v6 旧会话的打开与恢复，以及插件接入。用删掉的重复规则和调用层评价进展，用 `isinstance` 的分布定位下一批候选。
  - 两批调用契约迁移已提交；`mise run check` 通过（Ruff、ty、3386 项测试），新增 CLI/RPC 参数边界、resume 规则、schema/model 一致性、union 解析与 runtime outcome 形状覆盖。

## P1：配置迁移、CLI 完整度与前端清理

- [x] **彻底移除 Web 前端（`frontend/`、静态包分发与前端 CI/hook）。**
  - 已删除 `frontend/`、`transport/static.py`、`scripts/generate_frontend_api_types.py`、`scripts/verify_packaged_web_bundle.py`、`_web_dist` 打包逻辑、`serve --open` 与相关 pre-commit / mise / GitHub Actions 任务（保留通用场景夹具于 `tests/fixtures/artifact_scene.py`）；`transport/` 与 `voidcode serve` 收敛为纯 WebSocket/HTTP JSON-RPC API 与 `/api/health`、`/api/openapi.json`，保留 CORS `OPTIONS` 预检先于 Bearer 鉴权、`401` CORS 头与 `ParkRevisionError` -> `409 stale_revision` 修复。
- [x] **产品配置直接切换为 TOML（`voidcode.toml`），不保留任何 JSON 过渡或历史包袱。**
  - `config.py` 新增标准库 `tomllib` 解析与 `dumps_toml` 规范序列化，`CONFIG_FILE_NAME = "voidcode.toml"`；支持 `tui.banner = false` 与 `providers.<name>.api_key = false` 原生 TOML 语义；同步更新 `bootstrap.py`、`cli.py`、`core/engine/__init__.py`、`tui/`、`plugins/`、示例、文档与全量测试。
- [x] **补齐 `cli.py` 子命令参数与交互能力。**
  - `resume` 子命令现支持 `--reason`、`--grant-policy` 与 `--interaction`；`run` 现补齐 `--interaction`；新增 `approval-policies` 查询子命令与 `answer-ask` / `cancel-ask` 子命令，并在 `open_core` 前校验 `answer-ask --values` JSON。

## P2：配置收敛、文档一致性与工程卫生

- [x] **清理 `bootstrap.py`、`config.py`、`cli.py` 的配置多重投影与重复解析。**
  - `[x]` CLI 和 RPC 共用 `transport/session_projection.py` 的 `session_payload`。
  - `[x]` `admit_live` 与 `restore_admission` 共用 `_build_admission`，provider 校验只绑定一次；adoption 也复用 admission 自带的校验入口，不再单独拼接 provider 名字集合。
- [x] **修正过时与自相矛盾的文档。**
  - `[x]` 已修复失效链接、provider 描述、重复命令条目与前端清理后的 transport/client 文案。
  - `[x]` 删除 `testing.md` 的旧全量基线，补回 fixture/xdist 说明；CHANGELOG 顶部明确前端、静态服务、生成类型与串行测试记录属于历史。
- [x] **清理 `pyproject.toml` 未用依赖并收敛剩余测试夹具副本。**
  - [x] `click`、`tenacity`、`pydantic-settings`、`rapidfuzz` 在 `src/`、`tests/`、`scripts/` 中均无引用；已从 `pyproject.toml` 移除并由 `uv lock` 更新锁文件。
  - [x] 已核查列出的 6 个文件并收敛可机械替换的副本：`test_process_lease.py`、`test_cancellation.py`、`test_followup_image_refs.py`、`test_find_plugin.py` 与 integration `test_goal_plugin.py` 改用 `core_factory`；`tests/fixtures/s5_plugin.py` 与 unit `test_goal_plugin.py` 不含 core/loopback 夹具。goal/find 的配置内联保留（分别需要 files 启用与无 path 插件）。
  - [x] integration governance/transport/activation/vertical、tally、child structured、subagents monitor、workflows restart、background actions/tool-wait 与 session conformance 的普通 loopback 生命周期均改用 `core_factory.loopback_server`；带门控/延迟的专用夹具保留。
- [x] **测试提速与低价值用例去重。**
  - 默认启用 8 个 xdist worker；普通 CLI 测试进程内化，真实崩溃/隔离子进程测试保留；缓存 catalog revision 并缩短 loopback server teardown 轮询。
  - 删除重复 provider wire、TUI 渲染、历史别名与冗余 integration 场景；核心 durability、governance、security、SDK 契约和真实进程生命周期测试保留。

## vNext：零真实 LLM 测评成本下的演进路线图

> 约束前提：**暂不引入付费真实 Agent 测评**，**CI 改动暂缓**，优先依赖确定性协议回放、离线 SQLite 压测与契约收敛推进。

### 优先级 P0：新一代主对话 `/plan` 与 Prompt Cache 保序（高收益收口）

- [x] **主对话 `/plan` 最佳架构重构（零历史兼容负担，详情见 [Core](core/TODO.md)、[SDK](sdk/TODO.md)、[插件](plugins/TODO.md) 与 [TUI](tui/TODO.md) TODO）。**
  - `[x]` Core/SDK 通过 Schema v7 泛化 `session_overlays` 支持会话级只读叠加附带经校验的 `model_override` / `reasoning_effort_override`（子会话 `birth.model` > 活跃 overlay > 默认配置模型，模型失效显式报错）。
  - `[x]` `plan` 插件实现 `/plan [focus]` 自动切入 `[model.roles].plan`（回落 `slow`）、`plan_draft` 草案工具 + 结构化草案 + `PLAN` 状态栏标识、缓存友好动态提示以及 `/plan approve` 确认交接回默认实现模型的闭环，并移除冗余 `plan.status`。
- [x] **修复动态插件上下文击穿 Prompt Cache 前缀，并扩展 $0 成本多协议回放测试台。**
  - 重构 `ContextProjector.messages` 与 Provider 系统消息序列化（区分静态系统前缀与每轮动态上下文），补齐 OpenAI `prompt_cache_key` 与 Google trace 接线。
  - 扩展 `tests/provider_loopback.py` 支持 OpenAI Chat / Responses、Anthropic Messages 与 Google 协议回放，离线校验多轮工具与规则变化下的**系统前缀稳定性**、`LoopGuard`、动态输出上限与 `Compaction` 触发准确度（替代付费真人测评）。

### 优先级 P1：契约清债、Windows Sandbox 修复与文档对齐

- [x] **半接线能力收尾与插件契约对齐。**
  - `[x]` `subagents` 接入 `[model.roles]`（放开 `profiles/registry.py` 仅 `inherit` 限制）；`eval` 与 `mcp` 补齐 `prepare_deactivate`；`archive` / `sqlite` 以默认禁用的可选内置插件接入 `bootstrap.py`；向 tool/lifecycle hooks 传递 `abort_signal`；`web_search` 通过 `_bounded_decode.read_bounded_http_bytes` 补齐增量解压内存上限；清理死代码（移除 `capabilities/judgment.py`、`apply_edits_then_rename`、`runtime_file_rule_contexts`）。
- [x] **补齐 Windows `sandbox` 配置/环境变量兼容性与 `adopt` CLI 入口。**
  - `[x]` 修复 `config.py` `_is_absolute_sandbox_root` 以支持跨平台绝对路径；同步扩展 `core/sandbox.py` `ENV_BASELINE_KEYS`（复用至 `bootstrap.py`）与 Windows `TMP`/`TEMP` 透传；为 `cli.py` 补齐 `adopt` 子命令以暴露 `adopt_generation`。
- [x] **全仓文档同步校对。**
  - `[x]` 清理 `AGENTS.md`、根目录 `README.md`、`docs/architecture.md`、`docs/command-ux.md`、`docs/configuration.md`、`docs/contracts/hot-activation.md` 及 `plugins/{plan,web,workflows}/README.md` 中残留的旧命令与过时插件/Schema/安全边界描述。

### 优先级 P2：长会话性能、TUI 观测面板与外部工作流扩展

- [x] **万级事件 SQLite 性能治理与离线基准。**
  - `[x]` 借 Schema v7 补充 `sessions(workspace, updated_at)` 索引（`sessions_workspace_updated_idx`），用 `session_metas` 批量索引探测消除 `session_meta` 的 `1 + 2N` N+1 查询（覆盖 `RPC`、`LocalCoreClient` 与 `cli.py sessions`），并将 `UsageProjector`（SQLite `json_extract` 轻量提取，跳过历史消息编解码）与 `TraceProjector`（区间 SQL `sequence > ? AND sequence <= ?` 下推）优化落地，建立 10,200 事件离线压测基准（`tests/unit/core/test_schema_v7_overlays_and_scale.py`）。
- [x] **TUI 日常体验与观测能力升级。**
  - `[x]` 完成 `/context`、状态栏 Cost/`tok/s` 整合与 `/trace` 只读面板（`/trace` 消费 `session.trace` 展现 Run/Turn/Tool/Child Span 树、TTFT、Decode `tok/s` 与截断恢复率；状态栏直接整合真实 `$cost` 与可选 `speed` 段，不增设冗余 `/cost` 命令）。
  - `[x]` 完成历史/代码块/Diff 复制与导出（`/copy`、`/export`、`copy.picker` 动作）、`Ctrl+O` 会话工具 Artifact 历史浏览与并发工具实时进度均分展示。
  - `[x]` 完成 `/rewind [turn|last]` 衍生分叉会话回退（Core 通过 `fork_session_prefix` + `core.session_rewound` 保持原会话事件流与触发器严格 append-only 不可变，安全校验批边界与 `window_projections`/`observer_receipts`，暴露 RPC `session.rewind_points`/`session.rewind`、`voidcode rewind` CLI，并在 TUI 切换至派生会话时自动重放保留前缀与预填误发输入/图片）。
  - `[x]` 完成长会话尾部窗口重放与前缀用量水合（初始 `after_sequence=0` 订阅默认以 `DEFAULT_HEAD_TAIL_LIMIT=200` 经 Core SQL `tail_window` 仅重放尾部事件，经 `HeadFrame.hydration` 水合 `prefix_usage` / `latest_input_tokens` / `latest_output_tps` / `recent_prompts` 并提示早期事件已省略；`after_sequence > 0` 重连与切回会话保持无损与完整累计用量）。
  - `[x]` 跨平台剪贴板图片兜底（`tui/clipboard_image.py` 新增 Windows `pwsh`/`powershell` 与 macOS `osascript` PNG 读取兜底，拒绝将纯文本误当作路径）。
  - `[x]` 完成 `shell_exec`/`eval`/`read` 工具卡排版微调（紧凑执行状态徽标/持续时间/尺寸摘要与连续 `read` 紧邻分组节奏）及内置工作区 `snapshots` 插件（SDK/Core 新增 `pre_tool_effects`/`post_tool_effects` 效果过滤保证不拖慢只读并发、`snapshots` 记录 CAS pre-image 与外部命令边界并集成 TUI `/rewind` 文件预览弹窗及 CLI `--restore-files`/`--include-conflicts`）。
- [x] **外部自动化与 Remote MCP 接入。**
  - `[x]` `cli.py`：`voidcode run -` 从 UTF-8 stdin 读取 prompt（空输入在创建状态库前 fail closed），`voidcode run --stream-jsonl` 结合 `wait_for_commit`/`events_after` 实时 flush 新增事件行与终端 `run_result` 载荷并保持 `0`/`1`/`130` 退出码。
  - `[x]` `plugins/mcp`：`remote-http` 新增 `bearer_token_env` 与 `headers`（`${ENV_VAR}` 运行时解析，密钥仅在建连时传入 HTTP 客户端、不落盘）；结合 `ToolContext.interactive` 与泛化 `CompositionDraft`（`action`+`payload`），在交互且 `ask` 可见时将 `elicitation/create` 映射至 Core `ask` 并在重启后按 `replay_policy="never"` fail closed（同时修正 `interactive_ask.py` 恢复 `foreground_composition` 嵌套 `ask` 时的批次校验与 `run_id` 保持）。
  - `[x]` `plugins/hooks`：新增 `pre_tool_rules` / `post_tool_rules` 规则组 matcher，支持工具 glob、`PurePosixPath.full_match` 工作区路径（含 `**`）及参数 glob 组合，兼容既有扁平配置。
- [x] **工程质量收敛与 MCP 交互审批超时解耦。**
  - `[x]` `sdk/client.py` 拆分为 `sdk/_client_models.py` 与 `sdk/client.py`，收敛单文件复杂度并保持公开导出 100% 向后兼容。
  - `[x]` `plugins/mcp`：通过 `ElicitationBridge.has_pending_elicitation()` 与 `_call_tool_with_paused_budget()`，在工具执行触发 `elicitation` 挂起等待 `ask` 审批期间暂停消耗 `request_timeout_seconds` 预算，避免人类思考耗时导致 MCP 工具调用误超时。
- [x] **Worktree `/rewind` 副作用账本、分叉谱系树状呈现与多文件快照预捕获补全。**
  - `[x]` 贯通 [`WorktreeMergeResult.created_files`](file:///home/hunter/Workspace/voidcode/src/voidcode/capabilities/worktrees.py)、`subagents` 隔离 worktree 的 `inspect_fork_effects`/`settle_fork_effects`（Fork 提交后自动清理非冲突 worktree、保留并报告冲突）与 `workspace_merge` 副作用边界。
  - `[x]` 贯通 `session_fork_origins` -> `transport/rpc.py`、`CoreLocalClient`、`cli.py sessions` 与 TUI `/session` 分叉树；补全 `snapshots/models.py` 对 `file://` URI、`lsp_apply` 与 `ast_grep_replace` (`targets`) 的写前快照捕获；同步修正 [`README.md`](file:///home/hunter/Workspace/voidcode/README.md) 过时的 `"never rewind"` 描述。
- [x] **大模块拆分、集成测试提速与外部副作用细分治理（Roadmap Directions 3 & 4）。**
  - `[x]` 完成全部 8 个近 900 行模块的职责正交拆分并完整保留外观入口导出：`tui/view_renderers.py`（941 → 246 + `_diff_render.py` 306 + `_tool_render.py` 424）、`cli.py`（895 → 197 + `_cli_parser.py` 347 + `_cli_commands.py` 385）、`sdk/_client_models.py`（894 → 55 + `_client_common.py` 274 + `_client_run_models.py` 387 + `_client_rewind_models.py` 256）、`tui/event_pump.py`（895 → 301 + `_pump_runtime.py` 380 + `_pump_session.py` 366）、`core/engine/_lifecycle.py`（892 → 492 + `_lifecycle_contracts.py` 281 + `_lifecycle_cancel.py` 209）、`plugins/workflows/nodes.py`（875 → 362 + `_node_planning.py` 292 + `_node_completion.py` 269）、`sdk/services/protocols.py`（858 → 57 + `_state_protocols.py` 365 + `_read_protocols.py` 322 + `_exec_protocols.py` 164）、`core/engine/run_coordinator.py`（847 → 274 + `_run_contracts.py` 273 + `_resume_flow.py` 420）。
  - `[x]` 为 `CoreWakeups._wakeup_loop` 引入 `_shutdown_event.wait(1.0)` 消除每个 `Core.close()` 1.000s 退出阻塞，并按实际能力裁剪核心集成测试的默认全量 23 插件冷启动范围（`test_core_transport.py` 从 88.71s 降至 15.54s）。
  - `[x]` 细化 `ToolEffect.NETWORK` 只读外网查询与不可逆外部变更分类：`sdk/tools.py` 新增 `is_read_only_network_query` / `classify_external_tool_effects`，`_rewind_plan.py` 与 TUI 将纯粹 `READ + NETWORK` 查询独立记入 `external_reads` 并在 `/rewind` 中以低噪 dim 文案提示而不触发不可逆告警。

## 后续规划（Post-1b1b28a Roadmap）

- [x] **方向 1：补齐 `workflows` / Keyed Child 因果 `/rewind` 闭环（详情见 [Core](core/TODO.md)、[插件](plugins/TODO.md) TODO）。**
  - `[x]` 打通 [`_resolve_keyed_child`](file:///home/hunter/Workspace/voidcode/src/voidcode/core/delegation/_spawn.py) / [`cancel_descendant_subtree`](file:///home/hunter/Workspace/voidcode/src/voidcode/core/delegation/_cancellation.py) / [`ChildServices._owned_child_record`](file:///home/hunter/Workspace/voidcode/src/voidcode/core/services/_children.py) 与 `session_child_bindings` 解析；在 [`build_causal_rewind_plan`](file:///home/hunter/Workspace/voidcode/src/voidcode/core/engine/_rewind_plan.py) 引入 `max_child_cuts`，防止 `cancel_active=True` 的临时终止事件污染存活分叉子会话。
  - `[x]` 完善 [`prepare_workflows_fork`](file:///home/hunter/Workspace/voidcode/src/voidcode/plugins/workflows/lifecycle.py) 对 `forked_children` / `pruned_children` 的节点绑定收敛，并补齐 [`test_workflows_plugin.py`](file:///home/hunter/Workspace/voidcode/tests/integration/test_workflows_plugin.py) `cancel_active=True` `/rewind` 后不重复 spawn 并继续完成 `workflow.resume` 的端到端集成测试。
- [x] **方向 2：CLI 冷启动提速（`sdk.__init__` 惰性导出）与集成测试插件集瘦身（详情见 [SDK](sdk/TODO.md)、[插件](plugins/TODO.md) TODO）。**
  - `[x]` SDK 使用 PEP 562 惰性导出公开符号。CLI 的 `--help` 和 `show` 直接走轻量解析与存储读取路径。
  - `[x]` 收窄共享 loopback 测试配置及首批插件集成测试的内置插件范围。
  - `[x]` `sessions` 从同一只读 SQLite 快照读取会话、摘要、时间戳和分支来源。首次使用返回空列表。启动恢复在 Core 打开时执行，列表显示已提交状态。
- [x] **方向 3：会话分支归档/剪枝与 CAS Artifact / Spool 孤儿垃圾回收（详情见 [Core](core/TODO.md) TODO）。**
  - `[x]` `voidcode state-usage` 提供状态目录占用、SQLite 空闲页和可选的 Artifact 摘要引用盘点。
  - `[x]` CLI、RPC 和 TUI 支持可逆分支归档。普通列表隐藏已归档分支，直接读取历史仍可用。
  - `[x]` `voidcode prune-plan SESSION` 只读预览归档分支的事件占用和已知阻塞项。
  - `[x]` `voidcode state-compact` 在整个状态目录离线时回收 SQLite 空闲页。
  - `[x]` CLI 在离线独占事务内剪枝，RPC/TUI 提供在线预览。活跃会话的事件流和历史状态仍保持 append-only。
  - `[x]` `voidcode state-gc` 可预览并清理无引用 Artifact 与到期进程输出；RPC/TUI 提供只读计划，进程 spool 会跳过仍被运行进程持有的文件。
- [x] **方向 4：清零生产代码非第三方适配边界 `cast` / `# type: ignore` 并统一工具副作用细分类（详情见 [Core](core/TODO.md)、[插件](plugins/TODO.md) TODO）。**
  - `[x]` 消除 `src/voidcode/` 非第三方 SDK/untyped 基类边界（仅保留 `openai_native.py` / `_anthropic_wire.py` SDK 调用与 `web_fetch.py` `MarkdownConverter` 覆盖）的剩余 `cast` / `# type: ignore`（引入 `ArtifactStreamSink` / `_Resource*Services` 逆变协议、泛型化 `OpenAIHttpTransport[OpenAI]`、`log_config.py` 返回 `TextIOWrapper`），放宽 `is_read_only_network_query` / `classify_external_tool_effects` 为 `Collection`，并将 `/btw` 调整为 `{ToolEffect.READ, ToolEffect.NETWORK}`。
  - `[x]` 其余 `tests/` 目录存量测试文件的渐进 `ty` 类型收敛已分批推进至全量归零。
    - 第一批：`tests/fixtures/fake_services.py`（21 → 0，字段按 SDK 契约收敛、补齐缺失抽象方法与进程/后台 action 原语）与 `tests/fixtures/artifact_scene.py`（5 → 0）；全量 `ty check tests` 2667 → 2248。
    - 后续批次：逐文件收敛至零（含 warning 清零），主要手法为 bind-once + `isinstance` 收窄、`tests/fixtures/narrowing.py` 解码动态载荷、本地 stub 子类化真实契约（`FakeServices`/`Disabled*Manager`/`StubClient`）、转发包装器显式参数化，故意非法入参保留单行定向 `# ty: ignore[<rule>]`；全量 `ty check tests` 2248 → 0（`All checks passed!`，含 warning 清零）。
    - 同步移除阶段化命名：`s5_plugin.py` → `seam_plugin.py`、`test_p1_convergence.py` → `test_core_decision_boundaries.py`、`test_p2a_features.py` → `test_core_plugin_governance.py`、`test_services_s3.py` → `test_services_contracts.py`，并清理相关文档字符串中的 P/S 阶段编号。
- [x] **方向 5：次大核心 / Provider 模块结构收敛（按需推进，详情见 [SDK](sdk/TODO.md) TODO）。**
  - `[x]` 拆分 `sdk/tools.py` 的输出、效应和诊断契约，以及 `sdk/ui.py` 的节点和主题契约，保留现有 SDK 导入入口。
  - `[x]` 拆分次大模块并保留外观入口导出：`anthropic_native.py`（794 → 589 + `_anthropic_wire.py` 226）、`google_native.py`（770 → 564 + `_google_messages.py` 117 + `_google_wire.py` 112）、`compaction/context_stats.py`（784 → 461 + `context_commands.py` 95 + `context_render.py` 242）与 `tui/terminal_app.py`（777 → 389 + `entrypoint.py` 96）。

## OMP 借鉴（收敛版：只做短期项，其余明确不做）

> 基线：oh-my-pi（can1357/oh-my-pi）。已有等价实现不重复造：eval 工具桥、task worktree+类型化 yield、shell 自动后台、roles 基础路由、WS RPC/CLI/TUI 入口。无触发条件不重启被否决项。

- [x] **结构债第一批（已完成）**：删 6 处死代码；`MAX_RESOURCE_PAGE_BYTES` 与四份 `_now_ms` 去重；删 background/cron 两处 `ModuleType` monkeypatch 假面具（测试改指真模块）；`providers/native/config.py` 851 行拆为 `_config_payloads/_config_domain/_config_parse` facade；凭证类型下沉 `capabilities/providers/native/credentials.py`，capability 不再 import 外层 `auth_store`（store 留产品层，flows 改依赖 `CredentialStore` Protocol）。续批见 [Core](core/TODO.md) 与 [SDK](sdk/TODO.md)「结构债务第二批」。
- [x] **ask 推荐选项（已完成）**：`ChoiceOption.recommended`（每题至多一个，SDK 三处模型校验）+ ask 插件参数透传与双推荐拒绝 + TUI 三处预选（Choices 索引、Ask 单选值、多选种子与焦点）。超时仍为到期失效，不自动提交。
- [x] **provider 配置三表合一（已完成）**：六形状合并为 pydantic dataclass（payload 即领域类型，`replace()` 兼容），删平行 `ProviderConfigs` 87 字段类与逐字段解析器，`ProviderConfigs` 改为 entries dict 持有者；Google/Copilot 跨字段规则留在解析层保错误文案。`config.py` 851 行单文件 → `_config_payloads` 444 + `_config_parse` 134 + facade 56。`registry.py` 数据表保留不拆。

### 短期明确不做（附重启触发条件）

- **TTSR 流规则**：需改 core 流式管线（中断/注入/重试语义），与 provider turn 风险面叠加。触发：出现可复现的规则注入场景且现有 `_loop_guard` + hooks 规则不足以覆盖。
- **Hashline 编辑**：read/grep/edit 三面改造，OMP 收益为自报且第三方复现结论不一。触发：离线回放测评证明行级锚点优于现 `expectedHash`（整文件）方案。
- **DAP 调试器**：新协议客户端 + 适配器矩阵，与编码主循环无关、成本高。触发：真实调试（断点/单步）成为高频诉求。
- **跨会话 memory**：脱敏、注入与 prompt-cache 前缀面大；会话内已有 compaction。触发：出现明确的跨会话复用诉求。
- **LSP format-on-write**：独立 formatter 插件曾被主动删除（见 CHANGELOG），无新证据不回滚；`willRenameFiles` 自动接线同理，仅在真实误改案例出现后再议。
- **ACP / stdio NDJSON RPC**：WS RPC + `SessionClient` 已覆盖程序化接入，现无编辑器集成诉求。触发：出现确定的编辑器宿主需求。

## 插件增强路线（Neovim 式灵活插件面）

> 目标形态：类似 Neovim 的高灵活插件生态——插件是与宿主同权的一等代码（可重写工具调用/结果/上下文、可声明式组装），**安全由用户自管**：不做沙箱、不做项目信任门、不做远程插件市场。契约见 [SDK](sdk/TODO.md)「插件增强」节，治理见 [Core](core/TODO.md) 同名节；本节只列产品装配侧。

- [x] **插件目录自动发现（已完成）。** workspace `.voidcode/plugins/<id>/`（含 `__init__.py`）自动发现并启用；`voidcode.toml` 显式条目覆盖/禁用发现结果；非法 id 目录可见报错。无发现时逐字保持 bundled+显式语义。
- [x] **插件元数据清单（仅展示，已完成）。** 可选 `plugin.json`（name/version/description）记入 revision，`catalog`（CommandCatalog.plugins）展示名称/版本/描述与源码 sha256；不参与信任决策。
- [x] **声明式 bundle 组装（零代码插件包，已完成）。** `bundle.json`（plugins 启用+config 覆盖 / disable / skills / agents 目录）经 bootstrap 合成 PluginEntry 集，显式配置优先（skills/agents 目录为追加合并）；发现（`.voidcode/plugins/<id>/`）与显式 path 均可登记，目录本身无 Python 代码。subagents 新增 `agent_dirs` 配置承接 agents 目录。远程分发不在此项（本地路径/发现即可）。
