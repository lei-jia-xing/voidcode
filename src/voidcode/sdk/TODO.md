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
