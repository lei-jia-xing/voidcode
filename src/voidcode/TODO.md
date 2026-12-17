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

## 架构保留边界（暂不动）

- **Core 暂不拆出的强耦合不变量**：`processes/` + `sandbox.py`（9 处租约/rewind/read-only 刚性不变量）、`delegation/`（`root_budgets` + `session_child_bindings` + 级联 `/rewind` 事务保护）、`foreground_composition`、`interactive_ask`、`coverage.py`、`history_renderer.py`。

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
- **其他观察项**：advisor 式只读回合审查、`OverlayState` Minor Mode 扩展、剩余 5 个动态 schema 工具（`ask`/`lsp`/`lsp_apply`/`task`/`task_batch`）、会话书签/置顶、插件测试/脚手架检查（`doctor --plugins`）、跨 schema 版本逃生导出导入；`container://` 仅在 `/plan` 只读模式下频繁需要免 `EXECUTE` 查容器日志时再议（常规场景直接用 `shell_exec` + `artifact://`）。

### 已排除的方案

- **OMP 重终端/旁路能力**（`xd://`、`resolve`、模型可调 `checkpoint`、`computer`、`tts`/`omp-voice`、`generate_image`、`collab-web`、`sshfs` 挂载）。
- **OMP 特殊运行时/噱头方案**（SnapCompact 像素位图压缩、QuickJS/WASM Codemode、Rust N-API 重写）。
- **Engine mixin / 单插件无事务热替换 / 无沙箱 `exec_lua` 后门 / `trust.json` 第二套信任门 / 包管理 lockfile UI / `vim.g` 全局可变选项 / 多态虚拟 URI 写入**（写入统一走会话隔离的真实磁盘目录 `local://`）。
