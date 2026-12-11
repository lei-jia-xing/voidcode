# VoidCode TODO

## 明确不做（附重启触发条件）

> 基线：oh-my-pi（can1357/oh-my-pi）。已有等价实现不重复造：eval 工具桥、task worktree+类型化 yield、shell 自动后台、roles 基础路由、WS RPC/CLI/TUI 入口。无触发条件不重启被否决项。

### 短期明确不做（附重启触发条件）

- **TTSR 流规则**：需改 core 流式管线（中断/注入/重试语义），与 provider turn 风险面叠加。触发：出现可复现的规则注入场景且现有 `_loop_guard` + hooks 规则不足以覆盖。
- **Hashline 编辑**：read/grep/edit 三面改造，OMP 收益为自报且第三方复现结论不一。触发：离线回放测评证明行级锚点优于现 `expectedHash`（整文件）方案。
- **DAP 调试器**：新协议客户端 + 适配器矩阵，与编码主循环无关、成本高。触发：真实调试（断点/单步）成为高频诉求。
- **跨会话 memory**：脱敏、注入与 prompt-cache 前缀面大；会话内已有 compaction。触发：出现明确的跨会话复用诉求。
- **eval user function（会话函数晋升为 governed tool）**：已调研 Emacs/Neovim 后否决当前形态——会话内函数复用 eval 持久命名空间已可达，持久改造走自举插件路线；晋升机制（命名空间/schema 生成/恢复语义）的成本需重复率证据回本。触发：dogfood 实证同一过程在会话内重复调用 ≥3 次普遍成立，或自举插件路径摩擦被实证为瓶颈。重启时按已调研结论评审：默认共享 define 时的 `namespace_key`、schema 在 define 时 host AST 生成并存注册记录、effects 恒 EXECUTE。
- **LSP format-on-write**：独立 formatter 插件曾被主动删除（见 CHANGELOG），无新证据不回滚；`willRenameFiles` 自动接线同理，仅在真实误改案例出现后再议。
- **ACP / stdio NDJSON RPC**：WS RPC + `SessionClient` 已覆盖程序化接入，现无编辑器集成诉求。触发：出现确定的编辑器宿主需求。
- **Engine mixin 架构迁移（已完成）**：14 个 Core cluster mixin + TurnDriver 内部 mixin 链全部溶解。现行形态：`Core` = `CoreLifecycle`（状态/锁/fence/会话原语）+ 本体（构造与门面委托），全部职责逻辑在 manager 对象（窄 `*Host` 协议），`_LifecycleContracts` 已删（38 抽象→0）。模式：逻辑进 manager，门面进 `Core` 本体，lifecycle 只留状态原语（session/archive/create-row/fence/install_snapshot）。重启触发：无——迁移已收口；新集群继续走 manager + 窄 Host 协议，禁止新增 mixin。

## 自进化 / 自举 SDK 路线（调研后立项，待开工）

> 基线：Pi（earendil-works/pi，扩展控制面五语义 observe/modify/block/inject/replace；`registerTool` 立即生效、`/reload` 受限一等命令、`agent_settled` 边界 shim）与 Neovim（句柄对象模型、`nvim_get_api_info` 自描述、namespace 隔离、autocmd 事件完备性、约定目录发现）。VoidCode 已有等价强项不重造：整代事务热激活（强于两者）、事件流+会话树、治理化 pre_tool fail-closed、deferred 工具、bind/ask 查询、resource readers、views。缺口按杠杆排序分三批；自举必须走批准+世代事务，不学无事务重源（Neovim 叠加 handler）与无沙箱自由执行。

### Batch 1 — 自省面（目录枚举 + trace 服务）

- **目录枚举服务**：`PluginServices` 增加 list tools/commands/providers/views/queries/readers（带会话可见性语义；未知与不可见须可区分，取代 `tool_definition` 单查同为 None 的含糊）。对标 Neovim `nvim_get_api_info` / Pi `getAllTools()`。
- **`trace()` 服务方法**：把 Core/客户端面 `SessionTraceReport` 开放给插件（现仅 Core 门面）。触发：无——Batch 1 首项，与枚举服务同批。

### Batch 2 — 自举回路核心（运行时准入 + 状态迁移钩）

- **运行时准入服务**：`PluginServices` 增加请求激活面（写文件后经服务触发，仍走批准门 + 整代原子切换；或扩展保留 `reload` 工具参数指定启用集）。禁止绕过批准的自由注册（不学 Pi/Neovim 无门加载）。触发：Batch 1 完成。
- **`migrate_state` 钩**：`Plugin` 增加可选纯函数迁移（同 owner 跨版本状态变换），与现有"版本精确匹配拒绝"契约对齐（声明迁移才允许版本差）。触发：与运行时准入同批——自写新版插件改状态形状即需要。
- **dogfood 验证**：agent 自己写插件并经准入服务自举生效一次，作为回路闭环证据。触发：前两项落地后立即做。

### Batch 3 — 语义补齐（事件总线 / provider 观察钩 / 工具字段）

- **开放事件订阅**：观察者事实从闭集 8 类扩展为 owner 命名空间通配订阅（`plugin.<owner>.*`），对标 Neovim `User` 事件。触发：Batch 2 dogfood 出现跨插件事件需求，或届时评审。
- **Provider 请求观察钩**：先只读观察（请求头/响应状态），payload 改写面单独立项评审（触碰静态系统前缀不可达的刻意设计）。触发：出现可复现的请求改写场景。
- **工具 guidelines 字段**：`ToolDefinition` 增加扁平规则条目（进系统提示 `<rules>` 段，须自带工具名），对标 Pi `promptGuidelines`；`deferred` 启用须有内置 dogfood 证据再推广。触发：Batch 2 dogfood 时按需。

### 明确不做（附重启触发条件）

- **单插件热替换 / 无事务重源**：与不可变快照+整代原子切换模型冲突；Neovim 重源叠加是反面教材。触发：整代切换成本被实证为自举频率瓶颈且事务替代方案成熟。
- **无沙箱自由代码执行**（`exec_lua` 式后门）：自举代码必须过准入与批准门。触发：无（治理模型是产品根基）。
- **项目信任门第二套体系**（Pi `trust.json`）：工作区准入+记录配置已覆盖加载面。触发：插件分发出现多来源信任分级需求。
- **包管理/lockfile UI**（vim.pack/lazy 式）：插件发现三路径（捆绑/.voidcode 发现/显式 path）已够。触发：出现真实分发/版本锁定诉求。
- **全局可变 option 文化**（Neovim `vim.g` 穿透）：配置仍走类型化准入面。触发：无。
