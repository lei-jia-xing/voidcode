# Core TODO

## P0: 输出策略不制造新的业务 MAX

- [x] **分离原始结果、模型投影和 UI 折叠，删除层叠截断与重复载荷。**
  - `ResultProjector._compact_composite_parts` 在计算预算时计入 `presentation`，超限时优先淘汰重复顶层 `presentation` 并按精确 UTF-8 JSON 预算一次性二分截断溢出 `TextPart`（保留完整 raw artifact `reference`）。
  - `context_projection._apply_projection_allocation` 二次收缩阶段传入 `include_images=False` 复用已加载图片列表，消除重复读取与 base64 编码，保留唯一真实边界与 URI 游标。

## P1: 现代 Agent 的交互契约（客户端依赖，见 `tui/TODO.md`）

- [x] **会话级审批策略。**
  - 审批可选“本会话内允许该工具/路径/命令前缀”，作为持久事件 `core.approval_policy_granted`/`core.approval_policy_revoked` 记录，由 Core 在后续工具调用前裁决；客户端不缓存策略。
  - 策略支持 `list_approval_policies` / `revoke_approval_policy`，重放事件恢复，跨会话隔离。
- [x] **带理由的拒绝回传模型。**
  - `ResumeSpec` 支持 `reason` 与 `grant_session_policy`；拒绝理由记录入 `APPROVAL_DECIDED` 并投影回传模型，避免原样重试循环。
- [x] **排队追问可列出、可撤回。**
  - 已补充 `Core.list_followups` / `Core.withdraw_followup` 与 `FOLLOWUP_QUEUED` / `FOLLOWUP_WITHDRAWN` 事件及 SQLite 事务内 `pending` 状态检查 + `expected_revision` CAS 防竞争。
- [x] **运行失败/中断原因成为持久投影。**
  - `TranscriptRun` 现随 `core.run_failed` / `core.run_interrupted` 持久化并编码/解码 `error`、`reason` 与 `stop_cause`，客户端无需从临时 RPC 回执拼接。
- [x] **会话列表携带可辨认摘要。**
  - `SessionRow` 补充首条用户消息摘要（`summary`）、`created_at` 与 `updated_at` 时间戳，由事件流持久投影。
- [x] **按会话分页读取用户输入历史。**
  - TUI 启动与会话切换时从持久事件流恢复用户输入历史至 composer，实现跨重启持久可用（已确认不需要 `Ctrl+R` 搜索交互）。

## P1: 可靠性、并发与生命周期完整

- [x] **流式模型调用补齐首字节前重试与错误属性透传。**
  - `stream_provider_turn` 支持首字节/首 token 前退避重试，透传 `retryable` 与 `retry_after` 属性；一旦有 token 流出则禁止重试，杜绝重试导致内容重复。
- [x] **支持只读工具批次并发执行。**
  - `TurnExecutionManager` / `ToolExecutionManager` 识别整批只读且免审批工具调用，利用线程池并发执行，并在主线程按确定性原始序号严格顺序提交 `TOOL_INTENT` 和 `TOOL_COMPLETED` 事件。
- [x] **生命周期钩子结果持久化并补齐中断路径。**
  - `ToolGovernance.lifecycle_events` 现为每个 owner/run 追加有界 `core.hook_invoked` 事件（note、failure 或 silent），按 run 身份去重；`TurnExecutionManager.stop` 的终态提交原子携带 `session_end(status="interrupted")`，completed/failed 路径保持一次。钩子失败只记录，不改变运行决定。
  - 只读/计划模式下被跳过的 mutating pre-tool gate 追加尽力而为的 `core.hook_skipped` 事件，拒绝语义不变；post-tool note 保持原 output 类型、parts、bounds/reference 与其余 `ToolSuccess` 字段。
- [x] **在 `UsageFact` 中向观测器暴露当前模型上下文窗口。**
  - `ProjectionAllocation`、`UsageFact` 和 `compaction_observer` 现完整传递 `context_window`，保证自动压缩根据真实上下文门限准确触发。

- [x] **修复存储事件写入旁路、唤醒恢复状态误判、会话分页截断与只读批次挂起缺陷。**
  - `storage/adoption.py`、`wakeups.py`、`continuations.py`、`sessions.py` 统一复用 `insert_session_event_locked`，消除绕过索引维护的原样 `INSERT`；`adoption.recover_claimed_wakeup_runs` 复用到共享的 `RUN_INTERRUPTED` `stop_cause` 状态映射（`cancelled`/`failed`）与 checkpoint 更新，并为坏 checkpoint JSON 提供容错。
  - `fact_delivery.py`、`activation_coordinator.py`、`engine/_host_adapters.py`、`engine/_lifecycle.py` 与 `bootstrap.py` 在全量枚举会话时显式传入 `limit=None`，消除超过 100 条会话后的静默漏扫；`fact_delivery.py` 拒绝将 `bool`/`float` 误认作 `dispatch_sequence`。
  - `engine/_sessions.py` 的 `list_approval_policies`/`revoke_approval_policy` 改用 `self.session(session_id)` 强制校验 workspace 归属；`tool_execution.py` 并发只读批次支持 `ToolSuspension`/`ActivationFenced`、统一 `TOOL_INTENT` 提交与拒答上报路径并透传 `staged_wakeups`；`delegation/_spawn.py` 崩溃窗口恢复复用统一的 `CHILD_SPAWNED` 载荷构造（补齐 `root_action_budget`/`result_schema`）。

## P2: 共享运行时机制、模块收敛与强类型

- [x] **为插件补齐“只读受监管服务进程”核心机制（`spawn_query_service_process`）。**
  - `sdk/services/protocols.py`、`core/processes/` 与 `core/services/_processes.py` 现提供 `spawn_query_service_process`：允许只读工具租约启动 generation 托管的服务子进程（共享 `_readonly_sandbox()` 强制只读沙箱、禁止 hook 租约、`write_process`/`cancel_process` 对只读租约仅限其自身 `query_service=True` 句柄且不记录 mutating 观测），已供 `lsp` 直接复用。
- [x] **为插件补齐统一子进程托管与原始流捕获原语（供 `mcp` 等复用）。**
  - `[x]` 一次性进程原始捕获已接通：spawn 前创建 stdout/stderr artifact spill，reader 直接写字节，store 失败转为 `RawStreamCapture.capture_error`，文本默认路径不变。
  - `[x]` generation-owned `live_stdio` 原语已接通：stdout 同时原样写 spool/live buffer，stderr 保留，transport 支持有界 write、EOF、close 解锁与当前 lease cancellation rebind；foreign session 和非 live service 均拒绝。
  - `[x]` MCP stdio 已迁移到 Core service transport；manager 连接、descriptor 缓存与清理身份按 `(session, server)` 隔离，stderr 进入 private spool，reload/close/cancellation 停止 exact process group。
- [x] **按需接通 SDK 已声明但 Core 尚无接线的通用契约。**
  - [x] `sdk/resources.py` 的 `ResourceSchemeCaps` discovery、枚举和搜索已接入 Core 与 `PluginServices`；typed callbacks 在只读 provider-owner sub-lease 下派发并复用 caller-session 隔离，`read_resource` 按声明限制 line/byte paging；区分未知 scheme、不支持的能力、scope absence、contract violation 与后端失败。
  - [x] `sdk/foreground.py` is implemented and dispatched through Core: durable owner/revision/idempotency, generation-fenced cancellable leases, governed nested tool scope, pending/settled projections, cancellation, bounded-page recovery, and no source replay.
  - [x] 为 `sdk/hooks.py` 的 `ToolOutcome` 补充只读 `changes: tuple[Change, ...] = ()`，供 `post_tool` hook 无猜测感知变更路径（用于 LSP 写通诊断等场景）。
  - [x] 增加类型化子成果发布契约（`accepted-yield` + 正常结束信号）与受血缘/作用域约束的 `send_parent` 通道，以及 `wait_children` 阻塞环快失败检查。
- [x] **Provider 流式护栏、混合只读前缀并发与重放投影净化（借鉴 OMP）。**
  - [x] 扩展 `sdk/provider.py` `ProviderErrorKind`（区分可压缩上下文溢出、HTTP 413 `payload_rejected`、`cache_control_unsupported`、`thinking_loop`、`empty_output`），`_provider_turn.py` 延迟 `bytes_flowed` 至实质 delta 到来（裸 `tool_call_start` 不禁首包重试），`retry.py` 尊重 `x-should-retry` 请求头。
  - [x] `_turn_drive.py` 增加单轮内存态重复失败工具调用守卫（`ToolCallLoopGuard`）、`fitOutputTokensToContextWindow` 动态输出上限及 `pause_turn` 非终态续跑支持。
  - [x] `_turn_policy.py` / `tool_execution.py` 对混合批次内的连续免审批 `READ` 前缀并发执行（保留变更屏障与 SQLite 顺序提交）；`ContextProjector.messages` 在重放投影时过滤厂商拒绝模板文本防回声放大。
- [x] **复核 Core storage 大模块拆分与当前体量。**
  - 已从 `continuations.py` 抽出原子 continuation claim 至 `_continuation_claims.py`（413 行），并将 session projections 与 bounded `sessions_page` 拆到 `session_queries.py`（207 行）。当前较大的 storage 模块：`commits.py` 648 行、`adoption.py` 633 行、`wakeups.py` 615 行、`_rows.py` 562 行、`_values.py` 502 行、`continuations.py` 427 行、`_continuation_claims.py` 413 行、`activation.py` 398 行、`sessions.py` 307 行、`state.py` 307 行。`state.py` 保持 cohesive，不为行数单独拆分。
- [x] **完成本轮 Core `Any` 精确收敛；这不表示 Core 全局已无 `Any`。**
  - Storage 保留 `storage/_rows.py` 的 `Sequence[Any]` 作为 SQLite 读取边界，遵循现有 schema-trust contract：fetch row 是异构值序列，按查询定义解码为 `NamedTuple`，不增加逐行校验。
  - 本轮 `engine` schema-validator `Any` 管线已通过 `jsonschema.protocols.Validator` 贯通 catalog、snapshot 与 consumer protocols；`_host_adapters.py::visible_tool_names_for_session` 的 snapshot 参数已收敛为共享 `ToolVisibilitySnapshot`（定义于 `core/_snapshot_contracts.py`，仅要求 `tools`、`native_tools`、`plugin_runtime`；`GovernanceSnapshot`、`BackgroundSnapshot` 与 `CommandSnapshot` 复用该契约）。
  - `_lifecycle.py::visible_tool_names_for_session` 的 snapshot 参数现使用该共享契约；`_persistence.py::lifecycle_events` 与 `_host_adapters.py::gate_denial` 的 snapshot 参数现均与 `governance.py` 实现统一为 `GovernanceSnapshot`；`_sessions.py` 与 `_turn_contracts.py` 的 session budget 返回值现均使用 `PluginBudget`（存储源 `storage.state.session_budgets` 已返回该类型）。
  - [x] Tool input validators and optional command argument/preparation validators are built with `Draft202012Validator`; `_base.py`/`_catalog.py` registries and views use `Validator` or `Validator | None`, and `_Snapshot` plus `TurnExecutionSnapshot`/`GovernanceSnapshot`/`ToolExecutionSnapshot` preserve the type. SDK/plugin declarations and runtime behavior are unchanged.
  - [x] `_sessions.py` 与 `RunCoordinatorHost` 的 follow-up claim/execution 使用 `ClaimedFollowup` 精确表达存储解码后的值；SQLite claim tuple、持久化格式和运行行为不变。
  - [x] `PluginCatalog.background_driver` returns the existing SDK callback contract `Callable[[BackgroundContext], None] | None`; the plugin declaration and driver behavior are unchanged.
  - [x] `PluginCatalog.foreground_composition_driver` returns the existing SDK callback contract `Callable[[ForegroundContext], None] | None`; the plugin declaration and driver behavior are unchanged.
  - [x] `_catalog.py::_check_arity` accepts `Callable[..., object]`; each registration source has an existing callable SDK contract, including the explicitly typed lifecycle fields. `inspect.signature`/`bind` admission behavior is unchanged.
  - [x] `_dispatch.py::execute_query` preserves open payloads as `Mapping[str, object]` from `PluginQuery` through both Core callers; `_provider_instance` returns the registry's `TurnProvider` contract. `stream_turn` retains its runtime streaming check; no runtime shape or validation changes.
  - [x] `_catalog.py::_load_plugin` keeps the dynamic `create_plugin` factory as `object` through its existing callable check and treats its result as `object` until existing `isinstance(..., Plugin)` admission validation narrows it. Dynamic module loading, admission behavior, and SDK contracts are unchanged.
  - `plugins/_lifecycle.py::__exit__` 现使用标准 context-manager 异常三元组类型，不属于插件动态边界。

## vNext：Schema v7、Prompt Cache 保序与长会话扩展性

- [x] **推进 Storage Schema v7（无历史版本兼容负担，统一收口主对话 `/plan` 底座与索引）。**
  - 扩展 `session_overlays` 支持可选 `model_override` 与 `reasoning_effort_override`；`TurnDriver` 按 `子会话 birth.model > 活跃 owner overlay 覆写 > 当前生效配置` 确定性解析模型与推理强度，并在写入及分派前严格校验目标 `provider/model` 存在于已接纳配置与注册表（失效即显式报错，不静默降级）。
  - 为 `sessions` 表增加 `(workspace, updated_at)` 索引（`sessions_workspace_updated_idx`），并用单次/批量 SQL 投影（`session_metas`）取代 `session_meta` 的 `1 + 2N` N+1 查询。
- [x] **修复 Prompt Cache 前缀失效链路，补齐 OpenAI / Google 适配器缺口。**
  - 重构 `ContextProjector.messages` 与 `anthropic_native.py` / `openai_responses.py` / `openai_native.py` 的系统块拼接逻辑：保持基础系统指令前缀字节稳定，禁止将每轮可变插件上下文（如规则 `touched_paths`、`goal`/`todo`/`mcp` 状态、`Tool Guidance` 与 `/plan` 动态引导）提升至顶层 `system`/`instructions` 前缀之前。
  - 在 `openai_native.py` 接入 `prompt_cache_key`；在 `google_native.py` 接入 `write_provider_trace`。
- [x] **消除长会话投影热点，建立 $0 成本离线性能压测基准。**
  - `UsageProjector` 通过 `provider_usage_rows` 直接经 SQLite `json_extract` 提取轻量用量元数据，彻底避免每轮 `budget_admission` 全量解码历史 `MODEL_TURN` 消息与工具参数；`TraceProjector` 已将 `since_sequence` / `until_sequence` 过滤下推至 `SqliteStore.events` 主键区间查询，并建立 10,200 事件压测基线。
- [x] **向 Hook 执行链路传递 `abort_signal` 并修复 Windows Sandbox 遗留约束。**
  - `[x]` 将当前 run 的 `Cancellation` / `abort_signal` 贯通到 `ToolGovernance` 与 `PluginRuntime` 的 `pre_tool` / `post_tool` / `lifecycle` 调用。
  - `[x]` 补全 `core/sandbox.py` (`ENV_BASELINE_KEYS`、`TMP`/`TEMP`) 与 `bootstrap.py` 对 Windows 运行必需环境变量（`SYSTEMROOT`/`COMSPEC`/`USERPROFILE`/`LOCALAPPDATA`/`APPDATA`/`TEMP`/`TMP`/`PATHEXT`/`WINDIR`）的支持。
- [x] **拆薄超千行引擎核心模块与统一会话列表元信息。**
  - `[x]` 已将 `tool_execution.py` 拆分为 [`_tool_contracts.py`](./engine/_tool_contracts.py)、[`_tool_reporting.py`](./engine/_tool_reporting.py)、[`_tool_suspension.py`](./engine/_tool_suspension.py) 与外观入口 [`tool_execution.py`](./engine/tool_execution.py)；已将 `background_execution.py` 拆分为 [`_background_contracts.py`](./_background_contracts.py)、[`_background_contexts.py`](./_background_contexts.py)、[`_background_waits.py`](./_background_waits.py)、[`_background_driver.py`](./_background_driver.py) 与外观入口 [`background_execution.py`](./background_execution.py)；`[x]` 已统一 `cli.py sessions` 与 RPC/Local `session.list` 的摘要与时间戳语义。
- [x] **支持按工具声明 `ToolEffect` 范围过滤 `pre_tool` / `post_tool` Hook。**
  - `PluginCatalog.pre_tool_hooks_for` / `post_tool_hooks_for`、`ToolGovernance` 与 `_turn_policy.py` 按工具效果匹配 hook，使写前快照类 `pre_tool(pre_tool_effects=(ToolEffect.WRITE,))` 不会阻塞 `READ` 工具并发批次。
- [x] **Schema v8 与函数式副作用管理 / 因果级联 `/rewind`（Causal Subtree Fork + State History）。**
  - Storage 升级至 Schema v8：新增严格 append-only `session_state_history`（每次 `session` 作用域状态变更持久化不可变历史版本，`session_states_at(session_id, through_sequence)` 按时间点回溯重建）与 `session_child_bindings`（保存 `parent_session_id + logical_child_id -> physical_child_id` 映射，在不修改不可变复制事件载荷的前提下保住 Prompt Cache 与原有 `task_id` / `agent://` / `transcript://` 寻址）。
  - `delegation` 在 `send_child` 记录 `origin_parent_sequence`；`engine/_rewind_plan.py`（`rewind_plan`）与 `fork_session_tree` 递归计算子会话因果截断点：存活子会话精确回退至父节点 cut 之后首次 `send` 之前并原子分叉，被抛弃或截断后的子孙节点与活跃非只读后台进程在 `cancel_active=True` 下自动终止，不可逆 `execute`/`network` 工具边界清晰计入 `RewindEffectSummary`。
  - `PluginRuntime` 接入纯函数钩子 `Plugin.prepare_fork` 校验与净化所有持状态内置插件（`subagents` / `cron` / `eval` / `goal` / `plan` / `todo` / `compaction` / `workflows`）。
- [x] **通用 Fork 副作用检查/清理流水线与零 Schema 改动分叉谱系批量投影。**
  - `PluginRuntime` 与 `_rewind_plan.py` / `_sessions.py` 接入泛化 `inspect_fork_effects`（只读预览）与 `settle_fork_effects`（`fork_session_tree` 事务提交后执行，清理可逆外部资源并汇总保留冲突），并对未声明 `write` 却报告 `fact_metadata["changes"]` 的工具统一标注 `"workspace_merge"` 副作用边界（零 Core-to-Plugin 耦合）。
  - `session_queries.py` 新增按 500 切块的 `session_fork_origins` / `session_fork_origin` 索引探测查询，从 `core.session_rewound` 投影 `forked_from_session_id` 与 `forked_through_sequence` 至 `RewindReceipt.session`。
- [x] **拆薄 `core/engine` 大文件并细化不可逆外部副作用分级。**
  - `[x]` 已将 [`_lifecycle.py`](./engine/_lifecycle.py) 拆分为 [`_lifecycle_contracts.py`](./engine/_lifecycle_contracts.py)（281 行）、[`_lifecycle_cancel.py`](./engine/_lifecycle_cancel.py)（209 行）与 [`_lifecycle.py`](./engine/_lifecycle.py)（492 行）；已将 [`run_coordinator.py`](./engine/run_coordinator.py) 拆分为 [`_run_contracts.py`](./engine/_run_contracts.py)（273 行）、[`_resume_flow.py`](./engine/_resume_flow.py)（420 行）与外观入口 [`run_coordinator.py`](./engine/run_coordinator.py)（274 行）；并在 `CoreWakeups._wakeup_loop` 引入 `_shutdown_event.wait(1.0)` 消除每个 `Core.close()` 1s 退出阻塞。
  - `[x]` 配合 SDK `classify_external_tool_effects` 重构 `_external_effects_in_events` 与 `RewindEffectSummary.external_reads`，将纯只读外网查询（`READ + NETWORK`）与不可逆外部副作用清晰分离。
- [x] **补齐 Keyed Child 因果分叉检索、因果截断保护与核心类型收敛（Roadmap 方向 1 & 4）。**
  - `[x]` 更新 `DelegationManager`（`_resolve_keyed_child` / `find_keyed_child` / `_recover_keyed_spawn` / `cancel_descendant_subtree`）与 `ChildServices._owned_child_record` 沿着分叉父会话的 `session_child_bindings` 精确解析并复用被因果分叉的子会话；`build_causal_rewind_plan` 引入 `max_child_cuts` 防止 `cancel_active=True` 将临时停止标记写入分叉子前缀。
  - `[x]` 消除 `openai_native.py`（泛型化 `OpenAIHttpTransport[OpenAI]`）、`capabilities/files/`（`ArtifactStreamSink` / `_Resource*Services` 逆变协议对齐 `PydanticTool.parse_call_arguments`）与 `log_config.py`（`_open -> TextIOWrapper`）中非第三方 SDK 调用所需的 `cast` / `# type: ignore`。
- [x] **会话分支归档剪枝与 CAS Artifact / Spool 孤儿垃圾回收（Roadmap 方向 3）。**
  - `[x]` 只读 `state-usage` 盘点整个状态目录及 SQLite 空闲页。可选引用扫描覆盖持久事件、插件当前状态和历史状态，并汇总数据库中出现的 CAS 摘要。
  - `[x]` Schema v9 支持可逆归档。归档事务更新分支树并在根会话追加审计事件。归档期间保留待执行工作，显式取消归档后恢复准入。分叉来源取该会话最新的回退事件。
  - `[x]` `prune-plan` 从同一 SQLite 快照报告归档分支占用及 Core 已知阻塞项，覆盖其他分支的回退引用、委派绑定和未结工作。
  - `[x]` 状态目录级共享及独占租约覆盖 Core 和离线写入。Schema v11 持久化会话、续跑入队顺序及剪枝收据，`state-compact` 在独占租约内回收 SQLite 空闲页。
  - `[x]` `prune SESSION --confirm` 在离线独占事务内复核阻塞项、删除归档分支并保留不可复用的 ID。RPC、TUI 可读取同一份计划。
  - `[x]` `state-gc` 标记持久事件、插件状态与 artifact 依赖；仅回收无引用 CAS 文件。按显式 spool 时限删除孤儿进程输出，并保护活跃句柄持有的文件。

## 结构债务第二批（无 release 包袱，大胆重构）

- [x] **删除已验证死代码。** `staged_failure_kwargs`（`engine/_tool_contracts.py`）、`CommitResult`（`engine/commit_pipeline.py`）、`validate_root_action_extension`（`engine/governance.py`）全仓仅定义处出现，已删。
- [x] **拆分 `CoreSessions` god-mixin（已完成，808 → `_sessions` 123 + `_session_run` 235 + `_session_rewind` 251 + `_session_reads` 242 + `_session_followups` 140）。** 按 run/resume、rewind、reads、follow-ups 切为四个新 mixin，approvals 与尾部委托留在 `CoreSessions`，`Core` 组合五者、公开签名不变。跨簇调用（`session()`、`_create_session_row`）经 `_LifecycleContracts` 声明解析。
- [x] **拆分 `CoreBackground`（已完成，731 → `_background` 79 + `_foreground_composition` 465 + `_deferred_cancellation` 277）。** foreground-composition settlement 与 deferred-request cancellation 切为 `_foreground_composition.py` + `_deferred_cancellation.py`，`Core` 组合三者；跨簇调用（settle→cancel、cancel→tool-wait commit、adopt→pending drain）经 `_LifecycleContracts` 新增抽象声明解析。
- [x] **（远期）mixin 迁移到显式 manager——增量路径已落地，收敛为持续方式。** 两轮拆分（CoreBackground、CoreSessions）后每个 mixin 是单职责簇并委托既有显式 manager（`CommitPipeline`、`TurnDriver`、`ToolGovernance`、`FollowupManager` 等），跨簇调用经 `_LifecycleContracts` 抽象声明。后续按簇在触碰时继续抽取，不再立项大爆炸迁移。

## 插件增强（Neovim 式灵活插件面，治理部分）

> 契约见 sdk/TODO.md 同名节。要点：重写不走直通路——重写后调用重跑治理，原始与重写双双入审计事件；变换不动审计字段。

- [x] **重写调用的治理重解析（已完成）。** `ToolGovernance.gate_decision` 链式应用重写；驱动对生效调用重跑 schema 与只读解析，审批策略/预览/弹窗绑定生效参数；`core.tool_intent` 与 `core.tool_completed` 以 `call`=原始请求恒定不变、`effective_call`+`rewrites`（归属+逐步参数）记录生效调用，审批载荷同理。intent/审批恢复按持久化生效调用精确重放，不重新推导。
- [x] **结果变换链与审计边界（已完成）。** 替换在 durable commit 前应用并链式传递；bounds 变更时该插件本次变换失效并以可见 note 记录（整调用不失败）；应用归属入 `hook_transforms` 可回放。`changes/result_reference`/body 由替换类型结构性排除；`coverage` 在替换应用时标记 clipped（可见性主张不可伪造）。
- [x] **context 变换的缓存护栏（已完成）。** 投影阶段对 dynamic 段链式执行变换，static 前缀独立组装、字节级不变（prompt-cache 稳定性测试为护栏）；失败 fail-closed 回退未变换窗口，按 owner+logical_turn 去重记录 `core.hook_invoked`（kind=`context_transform`）并附 steering 说明。
- [x] **延迟工具目录组合（经既有 read-uri 机制加载，已完成）。** deferred 工具广告为索引 stub（描述指向 `read(path="tool://<name>")`）；模型读完 `tool://` 文档后全定义进入广告，加载集从 SDK 拥有的 `tool_documentation` 结果体契约派生（重启可恢复、无元工具）。deferred 是定义作者的显式 opt-in，不按工具数量自动触发。
- [x] **生成准入的源码 digest（已完成，仅记录不拦截）。** revision payload 的 `plugin_sources` 记录每个启用插件的源码树 sha256 + plugin.json 元数据，catalog 可见。原案「漂移拒绝重启」与既有「重启导入当前源码」语义冲突（多项既有测试编码该语义），故 digest 只作身份记录，随 reload/adoption 刷新，不作门禁。
