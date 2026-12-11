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
- **dogfood 验证**：确定性版已落地（`tests/unit/core/test_self_bootstrap.py::test_agent_self_bootstrap_full_lifecycle_discovered_plugin`：discovered 插件经 `reload` 工具激活→使用→v2+migrate→坏版本拒绝且旧世代存活→禁用+`prepare_deactivate`）。剩余 live 版：真实模型在 scratch 工作区仅靠 `docs://plugin-authoring` 自主完成同一生老病死，人在场批准，记录卡点回折文档/测试。触发：排期一次真实会话（需真实 provider 配置）。

### Batch 3 — 语义补齐（事件总线 / provider 观察钩 / 工具字段）

- **开放事件订阅**：观察者事实从闭集 8 类扩展为 owner 命名空间通配订阅（`plugin.<owner>.*`），对标 Neovim `User` 事件。触发：Batch 2 dogfood 出现跨插件事件需求，或届时评审。
- **Provider 请求观察钩**：先只读观察（请求头/响应状态），payload 改写面单独立项评审（触碰静态系统前缀不可达的刻意设计）。触发：出现可复现的请求改写场景。
- **工具 guidelines 字段**：`ToolDefinition` 增加扁平规则条目（进系统提示 `<rules>` 段，须自带工具名），对标 Pi `promptGuidelines`；`deferred` 启用须有内置 dogfood 证据再推广。触发：Batch 2 dogfood 时按需。

### 编辑器/OMP 借鉴候选（第二、三档，调研后分级，待触发）

> 基线：Emacs（apropos/describe 家族）、Neovim（help 聚合、checkhealth、augroup 自省）、oh-my-pi（provider fallback）。已落地：`tool://`/`docs://` 的 enumerable/searchable caps（apropos + helpgrep 同一机制，复用既有 `search_resource` 契约）；`docs://commands` 与 `docs://resources` live 目录页；`docs://plugin-authoring` 自举段改写为双触发路径 + 生命周期清单（依据 dogfood 确定性测试）。以下均不先行，各自触发成立时再议：

- **owner/where-is 投影**：已落地——`CatalogSnapshot.tool_owners` + `tool_owner()` 服务面（静态/原生工具；动态贡献工具 v1 返回 None）、`docs://tools` owner 列、`tool://` 页 owner 行与 body 字段、保留命令 `/help <name>` 详情投影（数据单源于 `CommandDescriptor`，未知命令可见失败并给出相近名）。`tool://` 对 invisible 工具仍返回无页，不泄漏不可见工具的存在。
- **订阅自省枚举**：已落地——`CatalogSnapshot` 补 observers/hooks（owner + kinds/hook 面单），`ToolServices.list_observers()` / `list_hooks()` 只读枚举；只借 augroup 的可列举、不借运行时动态注销。通配订阅本身仍按 Batch 3 触发。
- **斜杠补全扩展到第二参数位**：现有 enum/布尔补全仅首参。触发：出现真实的双 enum 自然文本斜杠命令（表单面未覆盖时）。
- **离线 doctor 预检面**（Neovim `:checkhealth` 类比）：不开 core 的只读聚合——配置解析、sandbox 后端探测、凭据在场性（脱敏）、存储 schema 版本与容量、准入阻塞项；与 catalog（需开 core）、auth check（单凭据）、trace（运行时遥测）、transport health（HTTP 面）分工。注意 legacy doctor 曾被删除，复活须说明定位差异。触发：下一次"配置错/sandbox 缺失要连查六条命令"类事件。
- **`docs://` 插件贡献页聚合**（helptags 类比）：插件向 docs 命名空间贡献页面并自动并入 index；需先设计聚合机制（现为 files 能力硬编码页）。触发：首个自举/外部插件需要文档却无法进入规范文档面时。
- **插件 `config_schema` 发现面**：`docs://config` 执行配置页已落地（`ConfigSummary`：model/policy/配额/已准入插件源，密钥构造性排除）；剩余缺口是各插件自身 config 键的发现（bundled 零声明、目录快照不带 schemas）。触发：插件作者反复询问配置键、或"该值从哪来"排障高频。
- **provider fallback chain**（OMP）：per-role 有序故障转移列表 + 同 provider 多凭证轮换，切换须落审计事件；先记录真实 429/配额撞墙次数。触发：撞墙记录成立（弱成立，不先行）。
- **文档模糊查找**：`:help` 式主题模糊匹配打分。触发：docs 贡献页面数超过约 20 页（届时复用 path fuzzy 排序语义）。
- **观察项（落在既有契约内、真实诉求出现时顺手做）**：`conflict://`/`pr://` 单个只读 reader、advisor 式只读回合审查（仅 turn 末、notes 非中断注入）、会话书签/置顶（需动存储 schema，优先级最低）。LSP `typeDefinition`/`declaration` 操作已落地（与 `goToDefinition` 同形态的只读位置操作）。

### 明确不做（附重启触发条件）

- **单插件热替换 / 无事务重源**：与不可变快照+整代原子切换模型冲突；Neovim 重源叠加是反面教材。触发：整代切换成本被实证为自举频率瓶颈且事务替代方案成熟。
- **无沙箱自由代码执行**（`exec_lua` 式后门）：自举代码必须过准入与批准门。触发：无（治理模型是产品根基）。
- **项目信任门第二套体系**（Pi `trust.json`）：工作区准入+记录配置已覆盖加载面。触发：插件分发出现多来源信任分级需求。
- **包管理/lockfile UI**（vim.pack/lazy 式）：插件发现三路径（捆绑/.voidcode 发现/显式 path）已够。触发：出现真实分发/版本锁定诉求。
- **全局可变 option 文化**（Neovim `vim.g` 穿透）：配置仍走类型化准入面。触发：无。
