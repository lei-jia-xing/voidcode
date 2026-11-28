# Product, Transport & Engineering TODO

涵盖外层产品装配（`bootstrap.py`、`config.py`、`cli.py`）、传输服务（`transport/`）、文档与打包（`docs/`、`pyproject.toml`、`tests/`）。

## P0：开箱即用与能力接线

- [x] **修复 `bootstrap.py` 遗漏 bundled 插件 `find`。**
  - `src/voidcode/plugins/find/` 已有完整实现、README 与单测，但 `BUNDLED_PLUGIN_IDS`（`bootstrap.py`）此前漏掉了 `"find"`；现已接入并验证。
- [ ] **首次运行引导与诊断归入未来 TUI，CLI 不再新增 `init`、不保留 `doctor`。**
  - [x] bare CLI 交互式启动异常已改为向 stderr 打印明文错误，不再输出裸 JSON。
  - 不再在 CLI 新增 `init` / `doctor`：首次运行配置引导与完整诊断属于未来 TUI 的能力，将在 TUI 中实现。

## P1：配置迁移、CLI 完整度与前端清理

- [x] **彻底移除 Web 前端（`frontend/`、静态包分发与前端 CI/hook）。**
  - 已删除 `frontend/`、`transport/static.py`、`scripts/generate_frontend_api_types.py`、`scripts/verify_packaged_web_bundle.py`、`_web_dist` 打包逻辑、`serve --open` 与相关 pre-commit / mise / GitHub Actions 任务（保留通用场景夹具于 `tests/fixtures/artifact_scene.py`）；`transport/` 与 `voidcode serve` 收敛为纯 WebSocket/HTTP JSON-RPC API 与 `/api/health`、`/api/openapi.json`，保留 CORS `OPTIONS` 预检先于 Bearer 鉴权、`401` CORS 头与 `ParkRevisionError` -> `409 stale_revision` 修复。
- [x] **产品配置直接切换为 TOML（`voidcode.toml`），不保留任何 JSON 过渡或历史包袱。**
  - `config.py` 新增标准库 `tomllib` 解析与 `dumps_toml` 规范序列化，`CONFIG_FILE_NAME = "voidcode.toml"`；支持 `tui.banner = false` 与 `providers.<name>.api_key = false` 原生 TOML 语义；同步更新 `bootstrap.py`、`cli.py`、`core/engine/__init__.py`、`tui/`、`plugins/`、示例、文档与全量测试。
- [x] **补齐 `cli.py` 子命令参数与交互能力。**
  - `resume` 子命令现支持 `--reason`、`--grant-policy` 与 `--interaction`；`run` 现补齐 `--interaction`；新增 `approval-policies` 查询子命令与 `answer-ask` / `cancel-ask` 子命令，并在 `open_core` 前校验 `answer-ask --values` JSON。

## P2：配置收敛、文档一致性与工程卫生

- [x] **清理 `bootstrap.py`、`config.py`、`cli.py` 的配置多重投影与重复解析。**
  - `[x]` `cli.py` 已复用 `transport/projection.py` 的 `session_payload`，移除重复 `_session_payload`。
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
