# SDK TODO

## P1: 核心契约演进

- [x] **Foreground suspension and the complete `eval` product.**
  - `ForegroundContext` captures owner/revision/idempotency and exposes a cancellable generation-owned lease. Core commits durable requested/settled events, enforces captured/current/draft tool scope, recovers with bounded keyset paging, and terminalizes without replaying cell source.
  - Bundled `eval` requires `EXECUTE` governance, runs only in a generation-owned service process (uses the configured sandbox when present, unconfined otherwise), and routes nested calls through Core; SDK/local/RPC/TUI expose pending and terminal state.
- [x] **Streaming/raw process-output capture.**
  - `run_process`/`run_query_process` expose raw captures; `shell_exec` and `user_shell` consume byte-identical stdout/stderr artifacts. `user_shell` decodes a capped `on_output` prefix with UTF-8 replacement/CRLF normalization and exposes no artifact references on cancellation.
- [x] **资源能力发现/枚举与更多只读资源服务。**
  - `ResourceSchemeCaps` discovery plus typed enumeration and search are available through Core and `PluginServices`; reader callbacks run under read-only provider-owner sub-leases, preserve caller-session isolation, and distinguish unsupported capabilities, missing scopes, contract violations, and backend failures.
- [x] **模型发起的持久化用户问答契约（运行时已落，补齐客户端侧）。**
  - `SessionClient` Protocol 与 Local/RPC Client 现完整提供 `answer_ask` 与 `cancel_ask` 方法，并已接入 CLI 与 TUI。
- [x] **客户端交互契约类型（Core 侧见 `core/TODO.md` P1）。**
  - 排队追问列表与撤回、会话级审批策略（`ApprovalPolicyRule`、`ApprovalPolicyListReceipt`、`ApprovalPolicyRevokeReceipt`）、拒绝理由（`ResumeSpec.reason`）与 `SessionRow` 摘要/时间戳已以冻结 dataclass 完整落地。
- [x] **在 `UsageFact` 与流式错误契约中补齐运行时所需元数据。**
  - `UsageFact` 现携带当前模型的 `context_window`，供 `compaction` 等插件准确计算默认触发门限。
  - `ProviderStreamEvent` 错误变体保留 `retryable`/`retry_after`，流式建连失败退避重试完整保留。
- [x] **收紧 SDK 工具解析契约（`sdk/tools.py`）。**
  - `ToolDiagnostics.from_payload` 与 `Change.from_payload` 改用 `Mapping` 校验与显式操作枚举映射，严格拒绝非布尔 `scratch`，消除 `# type: ignore[arg-type]`。
- [x] **Snapshot current-run capture diagnostics.**
  - `ChildSessionSnapshot.terminal_run` 投影最新已提交的精确 terminal fact（run id、terminal sequence、status、closed capture kind、自身 preview/reference/capture 原因与 eligibility），与按非空 completed 规则筛选的 `latest_outcome` 分离；`agent://` 分别展示两者。

## vNext：契约演进与无兼容包袱设计

- [x] **泛化会话叠加层契约（服务新一代主对话 `/plan` 等场景，不考虑旧 overlay 兼容）。**
  - `PluginServices.set_overlay` / `OverlayState` 从纯布尔 `read-only` 扩展为支持声明可选 `model` 与 `reasoning_effort` 的只读叠加契约（保持 `tier="read-only"` 只收紧不提权，owner 隔离不变，不把配置结构漏进 SDK/Core）。
- [x] **区隔上下文贡献的缓存位置语义。**
  - 为 `ContextContribution`（`sdk/hooks.py`）区分稳定的静态系统前缀与每轮可变动态上下文，避免插件动态内容被归类为对话顶层 `system` 前缀。
- [x] **向工具 Hook 合约透传取消信号。**
  - 在 `ToolHooks` / 生命周期回调及运行边界补充 `abort_signal` 传递约定，确保用户或所有者取消运行不被长达数百秒的外部 hook 命令卡死。
- [x] **收紧持状态插件校验与 `compaction` 统计暴露契约。**
  - `[x]` 梳理持状态内置插件（`eval`、`mcp`、`plan`）对 `prepare_deactivate` 的必需契约并对齐实现。
  - `[x]` 补齐 `WindowSegment.cache_scope`（静态系统前缀 vs 动态尾部上下文）及 `compaction` 预裁剪/机械压缩节省与分片占用结构的类型化视图/查询结果形状（`capabilities/context_queries.py`、`compaction.context` `UiViewData`），供 `/context` 等前端直接消费。

- [x] **Split `sdk/client.py` & add `HeadHydration` stream tail-window contract.**
  - Split `src/voidcode/sdk/client.py` into internal `src/voidcode/sdk/_client_models.py` (wire/DTO schemas & ingress validators) and `src/voidcode/sdk/client.py` (`SessionClient`, `HeadFrame`, `HeadHydration`, frames, capability gates) while preserving 100% public re-exports and SDK layer purity (`tests/unit/sdk/test_sdk_direction.py`).
  - Added `DEFAULT_HEAD_TAIL_LIMIT = 200`, `HeadHydration` / `HeadHydrationWire`, `HeadFrame.hydration`, and `SessionClient.events_stream(..., tail_limit: int | None = None)`.
- [x] **Add optional effect filtering (`pre_tool_effects`, `post_tool_effects`) to `Plugin`.**
  - Allows plugins such as `snapshots` to scope tool hooks to declared `ToolEffect` sets (e.g. `(ToolEffect.WRITE,)`) without intercepting pure `READ` tools.
- [x] **Functional side-effect management & causal cascade rewind contracts (`prepare_fork`, `RewindPlanReceipt`).**
  - Added `ForkChildContext`, `SessionForkContext`, and `Plugin.prepare_fork` to `sdk/plugin.py`.
  - Added `ForkedChildReceipt`, `RewindStateAction`, `IrreversibleEffectSummary`, `RewindEffectSummary`, `RewindPlanReceipt`, optional `RewindReceipt.effects`, `SessionClient.rewind_plan(...)`, and `SessionClient.rewind(..., cancel_active=True)`.
- [x] **Isolated worktree rewind hook contracts & derived session lineage on `SessionRow`.**
  - Added `ForkPrunedChildContext`, `pruned_children`, `cancelled_children`, and `workspace` on `SessionForkContext`, plus generic `Plugin.inspect_fork_effects` and `Plugin.settle_fork_effects` callbacks (`Plugin` -> `IrreversibleEffectSummary`).
  - Added optional `forked_from_session_id` and `forked_through_sequence` on `SessionRow` for client-side branch tree projection.
- [x] **Split oversized SDK contract files & refine read-only vs mutating external effect taxonomy.**
  - `[x]` Split `sdk/_client_models.py` (894 -> 55 lines facade over `_client_common.py` / `_client_run_models.py` / `_client_rewind_models.py`) and `sdk/services/protocols.py` (858 -> 57 lines facade over `_state_protocols.py` / `_read_protocols.py` / `_exec_protocols.py`) with preserved public re-exports and SDK layer purity.
  - `[x]` Added `is_read_only_network_query` and `classify_external_tool_effects` in `sdk/tools.py` (exported from `sdk/__init__.py`) so `READ + NETWORK` queries (`network_read`) are distinguished from bare `network`, `write + network`, `execute`, and `workspace_merge` irreversible external side effects.
- [x] **Lazy SDK package re-exports (Roadmap Direction 2).**
  - PEP 562 `__getattr__` loads public symbols on demand. The type stub and runtime export table are checked together. `voidcode --help`, `show`, and the SQLite inspection path use the lightweight SDK JSON helpers.
- [x] **Secondary SDK module size trimming (Roadmap Direction 5).**
  - `[x]` Split `sdk/tools.py` into smaller modules for outputs, effects, and diagnostics. Preserve the public imports from `sdk.tools` and `sdk`.
  - `[x]` Move declarative UI nodes and theme contracts into separate modules. `sdk/ui.py` retains the public builders and exports.

## 结构债务第二批（无 release 包袱，大胆重构）

- [x] **统一 payload codec 机制（已完成）**。单一 `decode_payload`（实现在叶子模块 `sdk/json_values.py` 避循环、经 `sdk.codec` 转引并导出）收敛五处 `_decode` 克隆与四处内联副本；手写 `from_payload` 中纯 dataclass+`__post_init__` 型已迁 TypeAdapter（ParkIdentity、CompositionDraft、Change、ToolDiagnostics、ImageAttachment、ObservedDenial/NetworkObservation、AskMultiSelect、RawStreamCapture），未知字段/缺失/类型错误统一为 pydantic 严格语义（测试断言已同步）。保留手写胶水三处并注明：hooks WindowSegment/RequestWindow（测量解码容忍强制转换是其契约）、ApprovalDiffPreview（None 探针语义）、AskRequestDraft/AskRequest 与 ObservedEffects（kind 判别/后端必填等重塑逻辑，叶子解码已走 adapter）。
- [x] **收敛常量与校验重复（已完成）**。SQLite 上界字面量 → `sdk/services/common.py` 单一 `SQLITE_INT_MAX`（`MAX_SQLITE_INTEGER` 保留为其别名）；SHA-256 编译模式 → 同文件 `SHA256_PATTERN`/`is_sha256()`，八处编译站点与两处手写循环已收敛（JSON schema 内的 pattern 字符串属另一机制，保持原样）；`MAX_RESOURCE_PAGE_BYTES` 此前已单源。
- [x] **拆薄 `sdk/client.py` 双 facade（已完成，第一阶段）**。删除 `_client_models` 中间层：frames+Wire → `_client_frames.py`，`StreamCancellation` → `_client_stream.py`，capabilities+`SessionClient` → `_client_protocol.py`，`client.py` 收敛为 134 行分组 facade，`__all__` 与转引面（commands/services/trace/transcript/views 等旧顶层导入名）保持不变。
- [x] **删除 Wire 孪生模型（第二阶段，已完成）**。`_client_frames.py` 删除全部 Wire 帧（`ClientWireModel`/`StreamEventWire`/`*FrameWire`/`SessionFrameWire`）；领域帧补 `kind` 字面量字段（event/error/server_restart），HeadHydration 迁 adapter 解码；transport 的 `SessionFrameParams.frame` 与 OpenAPI 声明改用领域 `SessionFrame` 联合由 dataclass 派生 schema。HeadFrame/EventFrame 的手写解码保留（StreamEvent 的 transcript wire→domain 转换胶水）。
- [x] **拆分 `sdk/ask.py`（已完成，667 → facade 48 + `_ask_models` 412 + `_ask_validation` 236）。** models+codecs → `_ask_models.py`，answer validator → `_ask_validation.py`，`ask.py` 保留 facade（懒导出表按模块名 `"ask"` 索引，`__all__` 未变）。

## 插件增强（Neovim 式灵活插件面，契约部分）

> 目标：插件可重写调用、变换结果与上下文（用户自负信任，不做沙箱/信任门/远程市场）。契约先行，治理重解析与审计在 Core 侧（见 core/TODO.md 同名节）。

- [x] **工具调用重写契约（已完成）。** `pre_tool` 返回 `PreToolDecision`：`None` 放行 / `str` 拒绝 / `ToolRewrite` 重写参数（仅 mutating 门）；重写须幂等（审批后 deny-only 重问时等值重写为 no-op）。「cannot rewrite」旧表述已改写（`hooks.py` ToolIntent/ToolRewrite 文档、`plugin-authoring.md`「Tool interception」节）。
- [x] **工具结果变换契约（已完成）。** `post_tool` 返回 `PostToolDecision`：note 之外可返回 `ToolOutputReplacement(output)`；替换类型结构上不携带 body/`changes`/`coverage`/`result_reference`/bounds，core 另校验 bounds 不变与工具 `output_schema`；多插件按注册序链式，后者观察前者替换。
- [x] **受控 context 变换契约（已完成）。** `Plugin.context_transform` 只接收 dynamic 段（`DynamicContextSegment` 元组），返回替换元组或 None；static 前缀在投影层独立组装、结构上不可达。与 additive `ContextContribution` 并存（前者整窗替换，后者追加贡献）。
- [x] **插件配置 Schema（已完成）。** `Plugin.config_schema`（JSON Schema，定一即此）；admission 在 catalog 加载时校验自有配置（注入的 `providers`/`model_roles` 除外），不符可见拒绝整个生成；敏感值仍只进 private snapshot。bundled 插件的逐个声明为后续机械跟进，不在本项范围。
- [x] **工具延迟加载契约（已完成）。** `ToolDefinition.deferred`：组合时只发索引 stub，全定义经既有 `tool://` 文档读取（`read` 工具）按需拉取——不新增元工具；与 `tool_source` 的 digest pinning 兼容（flag 进入定义编码）。
