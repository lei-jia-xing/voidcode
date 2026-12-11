# VoidCode TODO

## 明确不做（附重启触发条件）

> 基线：oh-my-pi（can1357/oh-my-pi）。已有等价实现不重复造：eval 工具桥、task worktree+类型化 yield、shell 自动后台、roles 基础路由、WS RPC/CLI/TUI 入口。无触发条件不重启被否决项。

### 短期明确不做（附重启触发条件）

- **TTSR 流规则**：需改 core 流式管线（中断/注入/重试语义），与 provider turn 风险面叠加。触发：出现可复现的规则注入场景且现有 `_loop_guard` + hooks 规则不足以覆盖。
- **Hashline 编辑**：read/grep/edit 三面改造，OMP 收益为自报且第三方复现结论不一。触发：离线回放测评证明行级锚点优于现 `expectedHash`（整文件）方案。
- **DAP 调试器**：新协议客户端 + 适配器矩阵，与编码主循环无关、成本高。触发：真实调试（断点/单步）成为高频诉求。
- **跨会话 memory**：脱敏、注入与 prompt-cache 前缀面大；会话内已有 compaction。触发：出现明确的跨会话复用诉求。
- **LSP format-on-write**：独立 formatter 插件曾被主动删除（见 CHANGELOG），无新证据不回滚；`willRenameFiles` 自动接线同理，仅在真实误改案例出现后再议。
- **ACP / stdio NDJSON RPC**：WS RPC + `SessionClient` 已覆盖程序化接入，现无编辑器集成诉求。触发：出现确定的编辑器宿主需求。
- **Engine mixin 架构迁移**：`Core` 由 14 个 cluster mixin 组合共享可变状态；全量改 host-Protocol manager 是大工程且收益仅结构性。决定冻结存量；新集群必须用 host-Protocol＋manager 对象（如 `ContinuationScheduler`），不再新增 mixin。触发：某个 mixin 边界的非共享状态需求使共享 `self._*` 成为可证明的缺陷源。
