# Changelog

Notable changes to the VoidCode runtime, grouped by milestone.

Historical verification entries describe the tree at the time. References to the removed frontend, static bundle serving, generated frontend API types, browser tests, frontend mise tasks, and serial-only pytest runs are historical, not current instructions.

## Unreleased

### Async client SDK

- **Breaking programming interface**: `voidcode.client.Client.local()` and `Client.remote()` own async contexts; workspace operations stay on Client and session operations are bound to Session handles. The former synchronous client factory, public protocol and their old exports have been removed; the TUI keeps the private shared transport.
- Typed approval, ask and composition receipts preserve the existing wire fields. `ClientError` supplies stable machine codes, including explicit missing/duplicate session errors. A stale session handle never silently creates a new session.
- Closing an observer does not cancel a model run. Async callers own their operations until the client drains them on close; explicit session cancellation remains separate. See the [SDK quickstart](../examples/sdk-client/README.md).

### Batch O: Documentation sync, cancel gate closure, completion UX & test hygiene

- **Cancel & boundary fixes**: closed non-composition parked `ask` and `approval` gates atomically in `cancel_session()` (`_lifecycle_cancel.py`), extracted shared `parked_ask_request_id()` in `core/execution.py` to fix `ASK_REQUESTED.request.request_id` lookup across `_lifecycle_cancel.py`, `deferred_cancellation.py`, and `foreground_composition.py`, and captured `had_batch` before `interrupt_batch` so the terminal commit no longer triggers `AskAnswerConflict` after writing `ASK_ANSWERED`. Narrowed 3 broad `except Exception: pass` sites (`transport/http.py`, `_cli_commands.py`, `tui/entrypoint.py`), immediately evicted zero-refcount stale digests on same-`(root, plugin_id)` cache insert (`core/plugins/_catalog.py`), and deferred `resource_read_cancel_plugin` gate import to `create_plugin()`.
- **TUI & plugin UX**: added multi-argument completion (`/session archive|unarchive|prune-plan <id>`, `/export <fmt> <path>`, `/edit <path>`, `/thinking on|off|toggle`), `Ctrl+T` / `/thinking` expansion and history trace overlay, plugin slash command `{` JSON field-name completion (`input_catalog.py`, `completion.py`), and `todo` `edit` operation (rewriting task text or renaming phases while preserving task ids, status, and blockers).
- **Test speed & hygiene**: cached plugin modules by content digest (`_PLUGIN_MODULE_CACHE`), lazy-imported `tree_sitter_language_pack`, woke local commit waiters immediately on stream cancel / `Core.close()`, layered `mise run test:unit` / `test:integration` tasks (`pytest -n 8`: `209.13s -> 121.06s`, then `92.01s` with `--dist loadgroup`), deduplicated `free_port()` (`tests/fixtures/network.py`) and `TuiPty` (`tests/fixtures/tui_pty.py`), and grouped `test_tui_monitor.py` `live_server` tests with `xdist_group` + `--dist loadgroup`.
- **Docs sync**: updated `README.md`, `docs/testing.md`, `docs/command-ux.md`, and archived completed Batch F–N history from `src/voidcode/TODO.md` into this changelog.

### Batch N: System tightening, contract unification & Option B rewind

- **Option B `/rewind` simplification (schema v14)**: simplified rewind to root-session prefix fork only, removing `session_child_bindings`, cascading child cuts, `child_cuts`, `cancel_active`, and cross-branch `snapshots` causal merging (state v2). Old subagents stay read-only and isolated via `parent_session_id == session_id` and `is_descendant` checks; active source children/processes are surfaced read-only without implicit cancellation.
- **Core/plugin defect fixes & convergence**: fixed `read("local://<subdir>")`, binary `read` guidance, `/handoff` `ToolEffect.NETWORK`, `todo` UTF-8 byte validation, single `lsp` `path_from_file_uri`, precompiled `command_validator` + `Registry()`, `sdk/_text.py` (`fuzzy_rank`, `truncate_utf8`), `capabilities/plugin_state.py` CAS helper, single `@` completion round, lazy `ManagedMcpManager`, single-call `join_child`, shared `core/processes/_background.py` helpers, and atomic `reload.py` revision persistence.
- **Ergonomics & schema savings**: added statusline `ctx%`/`cache%`, `/diff` (`snapshots.diff`), unified `summarize_diff` payloads, `InteractiveApproval`/`InteractiveAsk`/`InteractiveForm`/`/effort` picker, and deferred 12 low-frequency bundled tools (including `get_goal`/`create_goal`, wire schema `43,454 -> 33,330` chars / `-23.3%`).

### Batches F–J: Evals, vertical plugins, process transport & core slimming

- **Docs & evals (F–G)**: archived early TODO history, aligned schema/plugin docs, added `evals/discovery_bench.py` and `evals/delegation_bench.py`, added read-only `conflict://` resource reader, differentiated `waiting_kind` (`"approval" | "ask"`), and wired `ViewAction(kind="switch_session")` + `@local://`/`@artifact://`/`@skill://` completion with lazy preview.
- **Optional vertical plugins (H)**: added default-disabled `forge` (`pr://`, `issue://`, `ci://`), `browser` (Playwright + `console://`/`netlog://`), and `repo_map` (`sym://` via tree-sitter).
- **Process transport & optional sandbox (I–J)**: added optional read timeout to `ServiceProcessTransport.read`, `persist_stdout=False` for browser screenshots, `include`/`exclude` filtering for `sym://` grep, `doctor --plugins`, optional native sandbox extension sharing `run_oneshot`, transaction-only background enqueueing, deduplicated resume authorization checks, and unified `fact_for_event` projections.

### O(1) request windows, startup, and hot paths

- Replaced per-message `WindowSegment` arrays (and per-message `sha256` digests) in `PROVIDER_INTENT.request_window` with O(1)-bounded category buckets (`WindowBucket`), `reasoning_characters`, top-level `image_count`/`image_bytes` (`None` when unknown, never `0`), and per-tool aggregates (`WindowToolStats`). Over 150 turns, SQLite database size dropped from `20.9 MiB` to `2.01 MiB` (`-90.4%`). Removed `WindowSegment` and `WindowSegmentWire` with no compatibility shim (pre-release).
- Removed runtime `check_draft202012_schema` meta-checks for bundled plugin state/tool/command declarations (`sdk/plugin.py`, `core/plugins/_contracts.py`, `core/plugins/_catalog.py`) and covered all `bundled_sources()` in `tests/unit/plugins/test_bundled_schemas.py`. Dynamic caller-supplied `result_schema` checks remain active.
- Switched `skills` (`RULES_STATE_SCHEMA_VERSION = 2`) and `todo` (`SCHEMA_VERSION = 4`) observers to consume pushed facts directly, removing `cursor_sequence` and historical fact-page scans.
- Added bounded LRU contiguous-prefix event caching on `SqliteStore` (invalidated via `PRAGMA data_version` on disk DBs) and immutable `ProviderMessage` caching on `ContextProjector` (for `USER_MESSAGE`, `MODEL_TURN`, and inline `TOOL_COMPLETED`/`TOOL_INTERRUPTED`, while still re-reading artifact-backed tool results).
- Tightened hot paths: `json_values.py` exact builtin fast paths, `coverage.py` O(1) intent lookup + `ProviderTokenUsage`-only decode, `facts.py` `ProviderTokenUsage`-only decode on `MODEL_TURN`, `skills/rules.py` per-dispatch string-path symlink cache, `capabilities/files/grep_tool.py` literal loop and batched cancellation checks, and single-pass `find_pending_deferred_request` / `settle_unsettled_dispatches`.
- Fixed a startup-recovery race in `tests/unit/core/test_collaboration.py` (`test_restart_recovers_an_older_missing_fact_beside_a_newer_run_without_replay`) by asserting unrecovered DB state before `open_core()` starts background recovery.
- Cumulative paired benchmark (`scripts/bench_perf.py --baseline-root 2b3afe6a --repeat 20 --warmup 1`, Linux CPython 3.14.10): `core.open_fresh` `796.0 -> 476.5 ms` (`-40.1%`), `core.next_read_turn` `16.9 -> 12.8 ms` (`-23.9%`), `files.grep_literal` `52.3 -> 46.5 ms` (`-11.0%`), `files.grep_regex_context` `102.8 -> 87.1 ms` (`-15.3%`), `history.50_turns` per-sample sum `2328.3 -> 762.9 ms` (`-67.2%`, 20/20 faster; turns 41–50 `723.3 -> 161.7 ms`, `-77.6%`), `history-usage.50_turns` `2350.5 -> 722.7 ms` (`-69.3%`, 20/20 faster; turns 41–50 `743.9 -> 153.1 ms`, `-79.4%`). A single Gen-1 GC boundary shift (1656 → 1794 gen-0 allocations before the first call) accounts for the cold `files.glob` sample (`7.7 -> 11.4 ms`); steady-state `glob` remains ~7 ms.

- Added `@local://`, `@artifact://`, and `@skill://` resource completion with lazy async detail preview (`sdk/resources.py`, `core/engine/_resources.py`, `resource.complete`/`resource.preview` RPC, and `tui/completion.py`). Typing `@local:`, `@artifact:`, or `@skill:` expands to `<scheme>://` and lists bounded candidates (`artifact://` is strictly session-scoped, newest-first, and skips binary excerpts; `skill://` strips the server-path header block from previews); highlighting a candidate lazily fetches and caches a compact single-line preview with stale-reply cancellation and terminal control escaping.

### Long sessions and rewind provenance

- Plugins can read the immediate rewind source and inclusive event cut through `services.session_info().fork_origin`. The snapshots plugin uses this typed projection and keeps its existing on-disk state format.
- `read_events(include_payload=False)` omits event bodies at the database. Context sizing skips historical request windows for turns without measured input tokens. The optional [history benchmarks](testing.md#performance-measurements) measure 50 verified read turns with and without synthetic token usage.
- Stored provider requests decode on first access. Context replay passes immutable event fields directly to the SDK decoders. File rule discovery visits each directory once per request and picks up new overrides on the next request.
- Rewind scans native tool batches once. An explicit root cut still rejects an unfinished batch, and a causal child cut retreats to the last complete batch.

### Provider configuration and startup

- The provider registry now selects the configuration model for each built-in provider. Admission validates configured entries and loads the model catalog on demand. The `voidcode.toml` format and plugin SDK are unchanged.
- For code using internal modules, replace `ProviderConfigsPayload.model_validate(data)` with `parse_provider_configs_payload(data, source="providers")` from `voidcode.capabilities.providers.native.config`. Read a built-in entry with `configs.entry(name)`. The canonical provider id is the configuration key. The old `PROVIDER_CONFIG_FIELDS`, `PROVIDER_CONFIG_PAYLOAD_KEYS` and `PROVIDER_WIRES` maps have been removed. Use `PROVIDER_TABLE_BY_ID[name].config_kind` in `voidcode.capabilities.providers.registry` for the configuration type and `.wire` for the protocol.

### Batches A–E: Core slimming, evals, CLI schema, UX & plugin convergence
- **Core slimming & surface pruning**: moved `ToolCallLoopGuard` (`plugins/loop_guard`), offline state maintenance (`voidcode.maintenance`), `/rewind` branch summarization (`projections/rewind.py`), provider retries (`capabilities/providers/retry.py`), and scoped approval patterns (`sdk/_approval_patterns.py`) out of `core/`; added `Plugin.before_turn` and `Plugin.context_overflow` hooks. Removed `cron` + `wakeups` and `workflows` + plugin-side `background_actions` while preserving `foreground_composition` (`eval` and `mcp` elicitation) and upgrading SQLite to schema v13 (with `session_search_fts` FTS5 full-text search from v12).
- **Performance, evals & prompt-cache stability**: cut cold `open_core` startup ~4x via lazy provider/PIL/markdownify/schema validation and cached JSON meta-schema checks (`sdk/_schema_cache.py`); added `scripts/bench_perf.py`, `tests/unit/core/test_prompt_cache_stability.py`, and the out-of-core `evals/` harness (`ledger.py`, `edit_bench.py`, `compaction_bench.py`).
- **Declarative CLI, TUI convergence & plugins**: replaced flat CLI options/commands with the single-source `_cli_schema.py` tree (`run`, `resume`, `serve`, `doctor`, `completions`, `auth`, `session`, `state`, `rpc`), unified TUI `UiNode`/`ViewData` rendering, pruned redundant `/` completions into overlays and `Alt+P`, added `handoff` + `ViewActionKind` (`new_session` / `seed_draft`), added optional `ssh` (`ssh://` + `ssh_exec`), `archive` (`archive://`), and `sqlite` (`sqlite://`) plugins, and removed mandatory `expectedHash` from `edit`/`write`/`ast_grep_replace`.

### Provider login
- The hand-written provider datasets (`provider_table.json`, `thinking_rules.json`) are now typed Python literals in `registry.py` / `thinking_rules.py` — the single source for provider rows and thinking rules, with probe/provenance notes as comments — replacing two JSON files and their parsers. The models.dev-derived catalog stays a generated JSON snapshot. Upstream (omp/pi) source citations in comments no longer carry line numbers.
- Added 23 OpenAI-compatible providers from the omp/pi frontier roster (aimlapi, alibaba-coding-plan, cerebras, chutes, commandcode, coralbricks, deepinfra, inception, liquid, meta, modal, modular, ollama-cloud, refuseless, sakana, sambanova, scaleway, siliconflow, siliconflow-cn, stepfun, synthetic, vercel-ai-gateway, verda), each probed unauthenticated against its `/models` endpoint and catalogued from models.dev. Existing catalog entries are untouched by the merge; a full regeneration is left to the daily workflow.
- Added litellm and bifrost local-gateway rows and abliteration; endpoint-shaped providers now accept a general `api = "responses"` selection (abliteration pins it), so Responses-only gateways work beyond the first-party OpenAI row.
- Added a second omp-roster wave: arkanecloud, charm-hyper, firepass, helmcode, nanogpt, otari, qianfan, qwen-portal, singularityapi-dev, singularityapi-tech, yolo-auto, zhipu-coding-plan, minimax-code, minimax-code-cn, umans, moonshotai-cn, zai-coding-cn, google-vertex (sharing the google shape), and keyless local engines ollama, lm-studio, llama.cpp, and vllm. Runtime-only rows discover models from the live endpoint; bases were probed unauthenticated and recorded per row.
- Added `voidcode auth login|logout|check <provider>`: API-key login prompts without echo into the machine-global auth store (`<state-root>/auth.json`, 0600, serialized cross-process writes, shared across workspaces pi-style; an earlier per-workspace location was replaced before release, so no migration exists), logout removes the stored credential idempotently, and check reports readiness as JSON (exit 0/1/2). Stored logins join credential precedence between explicit `voidcode.toml` configuration and environment discovery and are captured into the revision snapshot at admission (adopt with `/reload`).
- Account sign-in joined the same store for anthropic, openai, github-copilot, xai, kimi-code, and openrouter: `auth login` runs the provider's browser/PKCE or device-code flow (`--no-browser`, `--api-key` to store a key instead), expired OAuth credentials refresh under the store lock at live admission and on `auth check`, bearer providers resolve as `Authorization` on the Anthropic wire, a stored OpenAI login pins the Responses route, and Copilot turns carry the identity headers with the base URL derived from the token. Callback landing pages are styled HTML like pi's. The OpenAI ChatGPT sign-in and refresh rotation were verified live against a real account; inference model availability for that token follows the account's accessible catalog. OpenAI Codex as a separate backend, Google AI Ultra (app-owned client + DPoP), meta, and radius remain out of scope.

### Product and engineering cleanup
- Removed the React/Bun web client, static bundle delivery, generated frontend API types, frontend CI/hooks, and `serve --open`. The WebSocket/HTTP JSON-RPC transport and CLI/TUI remain; the Python artifact scene moved to `tests/fixtures/artifact_scene.py`.
- Static analysis uses separate Ruff checks for non-test Python (`src`, `scripts`, `examples`) and tests (`tests`) in mise, pre-commit, CI, and release verification; ty remains on `src` only. A baseline `ty check src tests` emitted 2,396 test diagnostics, recorded as future gradual typing work rather than suppressed.
- Python tests now run with eight xdist workers in mise, CI, and release commands. Ordinary CLI tests use `tests/fixtures/cli.py` in-process, catalog revisions are cached, loopback teardown is prompt, and 40 redundant/historical cases were removed while core governance, durability, security, provider-wire, SDK, and process-lifecycle coverage remains.
- Admission construction and provider validation now share one path across live admission, restore, and adoption. Repeated loopback fixture lifecycle copies use `tests/fixtures/core_factory.py`.
- The TUI samples terminal geometry only on the UI thread after SIGWINCH, restores the documented short-session footer, wraps status reasons instead of clipping them, and commits control-safe failures for follow-ups, live views, reconnects, malformed session events, and model-config reads.
- TUI navigation uses direct controls: `/model` opens a searchable model picker, and `/session` browses sessions. Type `/` for suggestions instead of opening a separate help screen. The read-only provider catalog is `/providers models`; CLI/RPC command IDs are unchanged.
- `/goal` opens the goal panel on Enter; Tab shows its subcommands with their usage. Edit and Replace share one form and refuse to change a different goal.
- Interactive `todo.update` now targets the selected stable task id, so duplicate task wording cannot update the wrong task. Todo commands rely on their internal CAS retries instead of declaring a redundant core retry loop; clear shares the same CAS path, and reminder policies reject fields from the other state machine.
- Subagents spawn/output/wait receipts share one outcome projector, and goal tool/command/observer/deactivation paths share one validated open-window closer. Goal creation now shares one state builder; workflow cancellation and run/node result paging reuse common helpers.
- `run_process`/`run_query_process` now support byte-identical raw artifact capture. `shell_exec` consumes those references directly, preserving invalid UTF-8/NUL/CRLF bytes and avoiding full decode/re-encode copies; store failures remain typed capture failures.
- Generation-owned services now support `live_stdio`: stdout is tee'd unchanged to the durable spool and a bounded live transport, stderr remains captured, and `ServiceProcessTransport` provides bounded write, EOF, close-unblock, and current-lease cancellation rebinding.
- MCP stdio now uses that Core transport instead of the SDK's own subprocess. Manager connections, descriptors, and cleanup are scoped by `(session, server)`; stderr is retained in private spools, and reload/close/cancellation stops the exact service group.
- MCP now uses governed `mcp_discover` followed by native `mcp__<server>__<tool>` projections with original schemas. The overloaded `mcp` call proxy is removed. Resources retain explicit list/read/template tools, prompts are client commands, and tools/prompts list-change notifications invalidate session-scoped caches. All operations remain `WRITE + NETWORK` and are never replayed after an uncertain outcome.
- Core adds a generic passive `tool_source` contract and per-dispatch pinned effective catalog. Dynamic tools carry exact targets and definition digests; native batches, approval resume, history metadata, and session visibility no longer depend on a generation-static tool alone.
- Foreground composition suspension is first-class and durable: owner/revision/idempotency, nested governed tool leases, cancellation, pending/settled client projection, and bounded-page startup recovery are explicit. Recovery terminalizes outstanding requester-only nested requests before composition settlement. The bundled `eval` is `EXECUTE`-governed, runs only in a generation-owned process (sandboxed when configured, unconfined otherwise), persists JSON-safe namespace values, and never replays cell source after interruption.
- Core delegation recovery decodes birth records into typed values before use; the core package now has no `cast(...)` calls. Current docs no longer describe the removed web client or HTTP/SSE transport.
- Resource readers expose capability discovery, bound enum/search paging, and Core enforces requested limits and advancing cursors.
- Storage splits session read projections/keyset recovery paging into `session_queries.py` and atomic continuation claims into `_continuation_claims.py`; typing cleanups preserve behavior.
- Added the default-enabled bundled `ask` tool for durable structured user questions. It reuses the SDK ask contract, checks referenced artifacts before parking, and returns the typed answer body without routing information gathering through approval gates.


### C1 image slices: magic raster ingress and OpenAI tool structure
- `read` classifies raster attachments by magic bytes, sharing one PNG/JPEG/GIF/WebP sniffer with TUI attachments. A raster extension must agree with the bytes; extensionless or non-raster filenames with proven raster bytes attach under the detected MIME. Empty, truncated-header, and extension/bytes-mismatched rasters fail as typed `invalid_image` results before any artifact spill. The shared Python artifact-scene fixture at `tests/fixtures/artifact_scene.py`, used by TUI acceptance, now exercises the extensionless screenshot.
- OpenAI Chat Completions preserves assistant tool-call turns and native `tool` messages when a tool result carries images instead of rewriting the request into synthetic JSON user messages. Images are appended after each tool batch as one labelled user feedback message identifying the call id/name, with already-emitted images deduplicated; user images keep the normal `image_url` path. Replay behaves identically, and text-only payloads are byte-shape unchanged.
- Verification: files/artifacts/read, media/image/composite projection, provider payload/streaming, and TUI artifact-surface suites, including a real Core two-turn replay and the TUI PTY artifact scene; `ruff check`, `ruff format --check`, `ty check src`.

### Production hardening
- **Web:** `web_fetch` classifies the destination after unwrapping IPv4-mapped IPv6 and rejects anything that is not global-unicast or multicast (loopback, private, link-local, CGNAT/cloud metadata, reserved, benchmarking) before connecting and again on every redirect; DNS resolution failures fail closed and redirect rejection reasons survive. Fetch and search clients ignore proxy environment variables, and search checks cancellation per streamed chunk. `VOIDCODE_ALLOW_LOCAL_NETWORK_FETCH=1` remains the documented test-only override. Residuals: DNS-rebinding between validation and connect, and decompression byte caps that are not hard memory bounds.
- **Review:** tracked diffs, `git show` targets, and untracked listings apply conservative secret-basename exclusions (credential keys and secret stores) while keeping ordinary and secret-named source files; dispatch is documented as a post-hoc event with its crash window.
- **Skills:** a later duplicate skill declaration is isolated as a uniquely labelled broken row without hiding the first healthy skill, catalog, or unrelated reads. Candidate enumeration and AGENTS.md/rulebook ingestion are byte-bounded with visible diagnostics, and rulebook key/value frontmatter is strict.
- **Subagents:** `wait` ignores parked follow-ups that cannot be claimed yet; a pre-run driver death publishes a failed terminal fact; a spawn failure after the durable reservation raises `ChildSpawnIncomplete` carrying the child id, and startup recovery continues lost drivers. The plugin declares its v1 state schema and the SDK exposes `ChildStatus`.
- **Cron:** the first schedule seeds its facts cursor at the session tip; malformed owned firings and re-arm conflicts disable or park the schedule visibly instead of stranding it; terminal keyed wakeups are refused; a failed claimed wakeup is abandoned with exactly one `run_interrupted` and its terminal fact replayed, while async workers are bounded to 8 and drain the backlog. State v2 caps schedules at 50; v1 still fails startup visibly with no automatic migration.
- **Goal:** replacement confirmations and live actions pin goal id/status and refuse stale versions; goals bind pursuing and retired run ids so stale terminal facts cannot touch a newer goal; state is v2 with strict cold-start and hot-activation validation and no migration. A spilled objective needs the files plugin for model access, and a pending pursuit waits for a user run or explicit drain after restart.
- Historical pre-removal verification: focused cron/wakeup, goal, skills/rules, web, review, and delegation/collaboration/subagents suites; full Python suite with `-n 8`; `mise run lint`, `mise run typecheck`, `mise run frontend:api:check`, `mise run frontend:check`, and `pre-commit run --all-files`. The frontend tasks no longer exist.

### Turn execution split behind the `TurnDriver` facade
- `core/engine/turn_execution.py` is now a ~30-line facade re-exporting `CoreResult`, `TurnDriver`, the host protocols, `MODEL_CONFIGURATION_GUIDANCE`, and the existing private tool-call decoders. Provider streaming/decode/retry, turn policy (budgets, aborts, deferred calls, readonly batches), the governed drive loop, terminal stop/fail/result, and host contracts live in `_provider_turn.py`, `_turn_policy.py`, `_turn_drive.py`, `_turn_terminal.py`, and `_turn_contracts.py` (largest 445 lines).
- Method bodies, signatures, events, approvals, budgets, cancellation, and concurrency are unchanged; `TurnDriver` remains the single monkeypatch surface (`driver.stop`, `driver.fail`, `stream_provider_turn`, `budget_admission`, `drive`).
- Verification: turn/tool/commit/stream/activation/run/background/core integration suites; `ruff check`, `ruff format --check`, `ty check src`.

### TUI terminal primitives split behind the `term` facade
- `tui/term.py` is now a 304-line facade: `Terminal` composition, public exports, and the input/output loop stay there, while `term_text` owns ANSI-aware metrics/wrapping/layout, `term_capabilities` owns fd/size/colour/cell detection, `term_session` owns raw mode/private modes/signal lifecycle, `term_paint` owns committed rows and the inline live region, `term_kitty` owns Kitty probing/upload/placement/reply routing, and `term_clipboard` owns OSC 52 text. `term_ansi` holds the shared control sequences.
- The facade preserves every existing import (`Terminal`, `visible_width`, `clamp_row`, `cell_len`, `copy_to_clipboard`, `TerminalKittyReply`, `_detect_color_system`, and the rest) and the test-visible private hooks used by the Kitty reply/PTY suites. Paint order, cursor anchoring, resize geometry, raw-mode restoration, and upload correlation are unchanged; no new `Any` or string dispatch was introduced.
- Tests: `tests/unit/tui`, `tests/unit/test_core_tui.py`, `tests/integration/test_tui_resize.py`, `test_tui_monitor.py`, `test_tui_command_browsers.py`, `test_tui_path_completion.py`, and `test_artifact_tui_surface.py`; `ruff check`, `ruff format --check`, `ty check src`.

### SDK service vocabulary split behind the stable facade
- `src/voidcode/sdk/services.py` is now the `src/voidcode/sdk/services/` package grouped by common errors/constants, model-query results, budgets/usage, processes, artifacts/receipts, child/session projections, and Protocols. The facade preserves every existing public name and the historical `voidcode.sdk.services` import path; frozen dataclasses, Protocol signatures, typed errors, and wire payloads are unchanged, and private TypeAdapters stay internal.
- The SDK direction guard now resolves relative imports against the SDK root, so nested contract modules cannot escape `voidcode.sdk` or depend on core/plugins.
- Tests: service-importing SDK, plugin, capability, and core suites plus `test_sdk_direction`; `ruff check`, `ruff format --check`, `ty check src`.

### Partial post-exit process capture is explicit
- After the child exits, the process host still joins its pipe readers inside the documented 2-second drain budget. A reader that is still alive at expiry now marks the result `truncated=True` with `ProcessResult.capture_issue == "reader_drain_timeout"`; stdout/stderr are the consistent prefix read so far, never a complete-looking capture.
- Normal exits, process-group cleanup, timeouts, cancellation, capture bounds, and sandboxed runs keep their existing paths. The capture snapshot is locked so a stalled reader cannot race the returned prefix.
- Regression: `test_post_exit_drain_timeout_reports_flagged_partial_capture` blocks the progress sink across child exit and asserts the flagged partial prefix. Verification: process lease/host, shell exec/user shell, large media capture, sandbox integration; `ruff check`, `ruff format --check`, `ty check src`.

### Core plugin runtime and delegation split behind stable facades
- `core/plugins.py` is now a package whose `PluginRuntime` facade composes private mixins for factory loading and catalog admission, invocation leases, tool/command/provider dispatch, observer/fact delivery, lifecycle hooks, and state seams. `PluginSource`, `LeaseContext`, `LeaseIdentity`, `ToolInvocationOutcome`, `FrozenStaged`, `ToolSuspension`, and `CommandInvocationOutcome` keep their names and fields.
- `core/delegation.py` is now a package whose `DelegationManager` facade composes private mixins for durable birth/fence reads, outcome projection and its in-process cache, exactly-once terminal publication, spawn/idempotent recovery, subtree cancellation, waits/joins, owner controls, startup recovery, and notice delivery. `DELEGATION_MAX_DEPTH`, `CHILD_*` representation constants, `_child_run_status`, and `_terminal_run_result` stay importable from the facade.
- Events, approvals, cancellation/quota/persistence semantics, and the documented public surfaces are unchanged. Only the two tests that patched `voidcode.core.delegation.decode_provider_result` point at the private outcomes module that still owns the decode call.
- Verification: `tests/unit/core/test_collaboration.py`, plugin runtime/fact/lease/host-lifecycle/resource-reader/provider suites, and subagent monitor/cron/btw/activation integration suites; `ruff check`, `ruff format --check`, `ty check src`.

### Core services and process host split behind stable facades
- `core/services.py` is now a package whose `RuntimeServices` facade is assembled from private concern mixins: lease gates, process access, artifacts, staged state/budgets, bounded reads, session projections, wakeups, child sessions, background actions, and governed invocation. `ResourceReaderServicesView` remains the thin same-gate read view, and `SuspendOutsideTool` keeps its name.
- `core/processes.py` is now a package with the same `ProcessHost`, `ProcessRegistry`, and `ProcessResult` surface; capture/streams, procfs signaling, supervised entries, one-shot sandbox/exec lifecycle, cleanup/reaping, and the core-lifetime host live in private modules. Process groups, timeouts, cancellation windows, capture bounds, sandbox plans/effects, artifact references, and event staging are unchanged.
- Every split module is under 400 lines; the two old modules (1596 and 1287 lines) are gone. No callers or tests needed import changes; only monkeypatch-visible public methods remain on the same classes.
- Verification: process host/lease, resource-reader, child-capture, media-projection, payload-bound, transcript-contract, command-lifecycle, and sandbox integration suites; `ruff check`, `ruff format --check`, `ty check src`.

### Core engine split behind the `Core` facade
- `core/engine/__init__.py` is now a deliberate ~220-line facade: construction, public exports, and MRO composition live there, while lifecycle/state, activation, commands, sessions, children, wakeups, background actions, persistence hooks, and host adapters live in private responsibility mixins (`_lifecycle.py`, `_activation.py`, `_commands.py`, `_sessions.py`, `_children.py`, `_wakeups.py`, `_background.py`, `_persistence.py`, `_host_adapters.py`, `_capability.py` for reserved specs and the immutable snapshot). Every module is under 750 lines.
- Public signatures, events, persistence, governance, approvals, and test-visible private aliases (`_commit`, `_interrupt_batch`, `_commit_control_event`, `_drive_pending`, `_drive_pending_activations`, `_wakeup_loop`) are unchanged; the engine remains free of concrete plugin/capability imports.
- Verification: full `tests/unit/core` plus activation/command/background/followup/wakeup/collaboration/subagents integration suites; `ruff check`, `ruff format --check`, `ty check src`.

### Composer image attachments in the TUI
- The composer accepts bounded image files by path (`Alt+I` typed path, `/tui attach <path> [path...]`) without clearing the draft or moving the caret. Pending images render above the composer with name, media type, byte size, and removal via `Alt+R` or `/tui detach [index|all]`.
- Ingress validates extension against magic bytes (PNG/JPEG/GIF/WebP), requires at most 4 images, 2 MiB per image, and 2 MiB total; violations commit a visible transcript row and never enter `RunSpec.images`.
- `Alt+V`/`/tui image` reads the desktop clipboard asynchronously through optional `wl-paste`/`xclip`, accepting only a declared image target or one `text/uri-list` local image. A text-only clipboard is never reinterpreted as a path; missing readers and missing image data surface as `Clipboard image unavailable`.
- Images travel with both idle runs and queued follow-ups (the core already spills queued images to artifact references and rehydrates them). Failed/upgrade-rejected sends restore images when they restore the prompt; `Alt+Up` withdrawal still recalls prompt text only and says so when `image_count > 0`.
- Tests: `tests/unit/tui/test_image_attachments.py` covers path/multi-path attach, removal, draft/caret, extension/magic/size/count/total validation, send images and badge rendering, image-only refusal, unavailable/successful clipboard, queued carry, failed-restore, withdrawal limit, and clipboard readers. Verification: `tests/unit/tui`, `tests/unit/test_core_tui.py`, `tests/unit/core/test_image_input.py`, `tests/unit/core/test_followup_image_refs.py`; `ruff check`, `ruff format --check`, `ty check src`.

### TUI client capability declarations
- `SessionClient` now exposes an immutable `ClientCapabilities` declaration built from typed `ClientCapability` values. `CoreLocalClient` declares `embedded`, `model_switch`, and `thinking_switch`; `CoreRpcClient` declares an empty set. Both are exported from `voidcode.sdk`/`sdk.client`.
- The TUI no longer type-checks concrete clients or imports them inside functions: footer `~` shortening dispatches on `embedded`, `/tui model`/`/tui thinking` switching dispatches on `model_switch`/`thinking_switch`, and help marks gated controls from the same declarations. Undeclared switches still commit the existing visible "Model config lives with the server" refusal; viewing admitted model/thinking state remains available on every arm.
- Tests: local/RPC real-arm declarations and protocol conformance, frozen declarations, footer shortening, remote refusal without side effects, remote read-only model/thinking display, local thinking switch+reload, capability-aware help, and an AST guard against concrete-client imports and `isinstance(..., client)` in the TUI path.
- Verification: `tests/unit/tui`, `tests/unit/test_core_tui.py`, `tests/unit/test_session_client_conformance.py`; `ruff check`, `ruff format --check`, `ty check src`.

### Native provider adapters share one tool-name map
- Chat Completions and Anthropic Messages now derive their per-turn tool-name map from one `tool_name_maps` helper and one 64-character cap in `native/_wire_common.py`. Both wires continue to serialize the same sanitized names for tool definitions and replayed calls/results, including hash-separated collisions, so the wire payloads are unchanged.
- Tests build both adapters' payloads and compare the serialized names against the shared map, and pin the inclusive 64-character boundary.
- Verification: `tests/unit/plugins/test_provider_tool_names.py`, provider streaming/reasoning/lifecycle and image-input suites; `ruff check`, `ruff format --check`, `ty check src`.

### Exact terminal-run capture diagnostics on child snapshots
- `ChildSessionSnapshot` gains `terminal_run: TerminalRunCapture | None`, the newest committed `core.child_finished` fact for a visible descendant regardless of output eligibility. It carries the exact run id, terminal-fact event sequence, status, stop cause, a closed capture kind (`inline`, `artifact`, `preview_only`, `empty`, `capture_failed`, `not_completed`), the same eligibility flag, and that fact's own output reference/preview/capture causes. `latest_outcome` keeps its completed-with-full-output rule; the two may name different runs and never borrow each other's output or errors. Malformed selected facts raise the existing typed `StoreConflict`; capture kinds are never inferred from error text.
- `agent://` renders the terminal-run identity/capture diagnosis and its own preview/reference/causes separately from the eligible published output, including when no eligible output exists. No RPC/client method or new resource scheme was added.
- Tests: exact-vs-eligible, preview-only, failed/interrupted/cancelled, completed-empty, no terminal fact, stable `(run_id, terminal_sequence)` across reads and unrelated facts, typed malformed payloads, and SDK contract invariants. Verification: `tests/unit/core/test_child_snapshot_capture.py`, `tests/unit/sdk/test_sdk_contracts.py`, `tests/unit/plugins/test_subagents_plugin.py`, `tests/integration/test_subagents_plugin.py`; `ruff check`, `ruff format --check`, `ty check src`.

### Files ignore stack honors nested `.gitignore` and repository excludes
- `GitIgnoreMatcher` now loads the search root's `.git/info/exclude` (lowest precedence), root `.gitignore`, and nested `.gitignore` files lazily as traversal reaches each directory. Every file is relative to its own directory, so anchored patterns anchor there and floating patterns stay below it; `**`, directory-only patterns, and `!` negation follow Git, deeper files override ancestors, and the last matching rule wins. Ignored subtrees are never scanned for ignore files. `glob`, `grep`, path completion, and `find` (through its grep query) all use this one matcher; hidden inclusion and the `respect_gitignore` opt-in are unchanged, and global excludes remain out of scope.
- A line pathspec rejects (a bare `!`, invalid character range, or trailing escape) is escaped into a literal pattern instead of aborting the search or being silently dropped. An unreadable ignore file is still a typed failure.
- Tests: root/nested/exclude sources, precedence and negation, anchored vs floating, directory-only and `**`, malformed literals without a crash, hidden defaults, lazy recursion, path completion with and without a root `.gitignore`, find's pass-through, and unreadable files.
- Verification: `tests/unit/plugins/test_gitignore.py`, `test_files.py`, `test_find_plugin.py`, `tests/unit/capabilities/test_path_queries.py`; `ruff check`, `ruff format --check`, `ty check src`.

### Recursive fuzzy `@path` completion in the TUI
- `@path` now exposes the query contract's recursion and fuzzy matching without changing normal prefix behavior. A `**` segment (`@src/**`, `@src/**/frag`, `@**/frag`) requests depth 6; no marker keeps depth 1. Prefix matches always win; only an empty prefix round triggers one fuzzy pass, and fuzzy matches the path below the requested directory so recursive searches can select nested files.
- The TUI sends the translated `query`/`depth`/`mode` through the same `workspace.complete_paths` RPC or direct core query, retaining the single in-flight round, newest-prefix queue, draft/caret checks, token aborts, and 50-result bound. Recursive failures remain typed and visible.
- Tests: TUI recursive prefix/acceptance, recursive fuzzy, prefix-wins fallback, hidden/default-ignore, Unicode, result limit, recursive unavailable/contract failures, request translation, and local/RPC recursive and fuzzy completion. Docs update the explicit trigger and fuzzy fallback.
- Verification: path-query, TUI completion, and RPC completion suites; `ruff check`, `ruff format --check`, `ty check src`.

### Workspace `@path` completion uses the files query
- The files plugin owns `workspace.path_completion`: frozen request/result dataclasses, prefix or fuzzy matching, depth 1–16, limit 1–200, hidden opt-in, root `.gitignore` filtering, deterministic directory-first ordering, a 64 KiB answer budget, and workspace-relative paths only. Symlinks resolving outside the workspace and default-ignored directories are never offered. Disabling files makes the query unavailable.
- The TUI no longer runs synchronous `iterdir()` on the UI thread or resolves server paths locally. It asks the query asynchronously through `SessionClient.complete_paths` on both local and RPC clients, keeps at most one request in flight plus the newest pending prefix, and applies only the reply whose serial, session/generation, draft, and caret still match. A new key or a dismissed popup aborts the old token; the draft and caret are never modified by a reply. Unavailable, contract, and ordinary query failures are typed and reported once in the transcript.
- `workspace.complete_paths` joins the JSON-RPC method table as the narrow client entry to that one query; `core_error_status` maps `QueryUnavailable` to `query_unavailable` and `QueryContractError` to `query_contract`, which both clients turn back into the SDK types. Completion is server-workspace-relative for remote clients, and docs state that no local fallback exists.
- Tests: path-query contract/provider (prefix/fuzzy, recursion/depth, ignore/hidden, Unicode, bounds, symlink/outside), async TUI (stale/out-of-order, unavailable/contract, dismissed reply), local and RPC completion, and files-disabled behavior.

### TUI client forwarding, ack resilience, and numbered diffs
- `CoreRpcClient.run` and `CoreLocalClient.run` now forward `RunSpec.interaction`; `resume` already forwarded it, and the local/RPC conformance suite now proves unattended run and approval→resume behavior on both client arms.
- `CoreRpcClient.events_stream` treats `session.ack` as best-effort: a concurrent `ConnectionClosed` is ignored while other send failures still surface. `_detect_color_system` disables color whenever `NO_COLOR` is present, including the empty string.
- Diff result cards and `DiffViewData` previews show two-column old/new line numbers bounded to six digits; `write` overwrite diffs (previous file ≤64 KiB) render through the same shape-only card as `edit`.
- Verification: TUI diff/style/terminal/RPC-stream tests, the local+RPC session-client conformance suite, `ruff check`, `ruff format --check`, and `ty check src` on the changed files.

### Typed model-query and process failure classification
- Governed model-query failures now have dedicated SDK types raised at their source: budget exhaustion, context-provider failure, unavailable runtime, missing/malformed model, oversize prompt, cancellation, and unexpected native tool calls. `/btw` maps these by `isinstance` only; message text is never parsed for classification.
- Process invocation failures now carry a stable `ProcessFailure.kind` (`start_failed`, `capture_failed`, `sandbox_failed`, `process_failed`). The `!` command and `shell_exec` map that field instead of matching exception substrings; misleading messages no longer affect the reported code.
- Tests deliberately use contradictory messages to prove classification is type/field-based, and core tests assert the typed classes at their sources.
- Verification: `/btw` unit/integration, model-query, first-boot, user-shell, and exec-shell suites; `ruff check`, `ruff format --check`, and `ty check src`.

### Workflows: conflict-safe state, owned failure lifetime, and schema versioning
- Workflow state commits are serialized per session across concurrent runs and pause/resume/cancel; a lost owner-state CAS is retried by re-reading and re-applying the pure callback (bounded). Mutating control commands opt into a core-command re-run (`CommandDefinition.retry_state_conflict`) only because their calls are idempotent.
- A keyed node adopts an already-started child via `find_child` before spawning, including after a resume with a new captured root; a spawn whose node-row save is lost is recorded separately or named in the parked-run error. Pristine reserved-but-unstarted children still go through keyed spawn.
- Node threads use a driver-owned executor, so a failed run no longer waits out sibling `to_thread` joins; any failed/cancelled terminal run cancels every open node child's descendant subtree. A script that catches a node error and returns still marks the run failed and now fails the action. Park/cancel transitions notify the origin session.
- Workflow drivers yield their dispatch slot while `BackgroundContext.activation_requested` is set; `Core.begin_activation` waits a bounded drain window before refusing. Running/waiting child sessions still block activation as before.
- The plugin registers `StateSchema(version=SCHEMA_VERSION)` with a minimal payload schema, so a future version bump fails admission instead of reads; README fixes the fingerprint/`label` and action-failure claims and documents the lifetime `max_root_children` requirement (default 4).
- Tests: workflow unit (CAS retry/adoption, failure-cancels-descendants, park notice, cancel-subtree notice, state schema) and integration (two concurrent runs, caught node error failing the action) plus the existing workflow/restart and affected core background/activation/command suites.

### `user_shell`: bounded artifacts, truthful status, and cancellation
- `!` is now the only client entry surface: the command id `shell` remains callable by RPC/CLI but is not exposed as a slash command. It uses non-login `/bin/sh -c` semantics, a configurable 1–600s timeout (default 600), and client-side single-`!` stripping; remote clients execute on the core host. It remains an independent human surface: no approval-mode, pre-tool-hook, or tool-allowlist gate, and disabling `exec` does not disable `!`.
- Completed commands return `ok`; nonzero exits, timeouts, and cancellations return `error` with stable `data.error` codes/guidance, so CLI/RPC exit status is honest. Full captured stdout/stderr are stored as separate 128 MiB-ceiling artifacts; results carry a bounded 16 KiB preview plus references, `capture_truncated` is distinct from artifact presence, and the compact `shell_executed` event no longer carries raw streams or a record string.
- Commands may opt in to preserving their explicit cancelled error and staged event; `user_shell` does, while `/btw` keeps the discard-on-cancel default so no paid answer is persisted. The TUI can now cancel an idle-session command with ESC/`/cancel`, and a disabled `user_shell` descriptor makes `!` fail visibly instead of becoming a model prompt.
- Tests cover artifact/preview bounds, compact events, nonzero/timeout CLI exits, real cancellation, idle TUI cancellation, disabled-plugin behavior, double-`!`, argument forwarding, and SDK/core process-service signature alignment; README/configuration/command-UX docs state the actual policy and limits.

### `/btw` cancellation, bounds, and conflict-safe accounting
- `/btw` now hands the command/run abort signal to the governed model query, so cancelling the invoking work stops the provider turn and returns a stable `cancelled` command error. A cancelled command receipt no longer retains a partial or paid answer.
- Model-query usage accounting and public command/observer commits retry a lost event-sequence CAS against the fresh session tip, matching the turn commit path. A side query that finishes beside a RUNNING turn no longer fails after billing.
- The command bounds input to the 64 KiB prompt ceiling (schema `maxLength` plus a UTF-8 byte check) and answers to 16 KiB (plus a requested 2048-token output cap), stores the answer once as command output, and maps empty answers, native tool-call replies, provider failures, and cancellation to stable error codes without raw exception text.
- README/contract docs state the actual behavior: included plugin context, core usage/receipt events, observer accounting, read-only/NETWORK admission, no command approval gate, no root-action reservation, and no idempotency key.
- Tests cover busy-RUNNING concurrency, forced CAS conflicts, resume after `/btw`, read-only admission, cancellation, provider tool-call replies, oversize input/output, usage-fact observers, and root-budget exemption.
- Verification: `/btw` unit/integration suites, affected core commit/model-query/command/cancellation tests, `ruff check`, `ruff format --check`, and `ty check src`.

### File tools: typed boundaries and bounded mutations
- `write` now raises the shared typed boundary for every failure (`stale_edit`/`tool_input_mismatch`/`tool_execution_error` with a reason and retry guidance; missing/stale hashes point at `read(hash_only=true)`), creates through `replace_file`'s exclusive `os.link` instead of check-then-`os.replace`, re-checks an overwrite by streamed hash, and renders a diff only when the previous file is at most 64 KiB. Its hand-written schema (character-based `maxLength`) became one pydantic model, so argument errors are typed and the byte cap is the only size bound.
- One 64 KiB mutation-content cap now covers `write.content`, the sum of text-edit `newString`, and the sum of range `newText`, measured in UTF-8 bytes with one `input_too_large` failure. Both edit modes refuse a literal leaf symlink, text edit's diff header is workspace-relative, and every successful mutation reports its committed hash as `Change.content_hash`.
- `read` converts reader `ValueError`/`PermissionError`/`OSError`/`ResourceContractError` and unknown resources into typed failures (invalid arguments, denied lineage, backend failure, not found) instead of generic crashes; filesystem and artifact I/O errors during file reads are typed too. Readers reject generic cursors they do not honor (`tool://` offset/limit, `transcript://` `offset`) and transcripts declare `offset_unit=bytes`. The long-line recovery artifact is spilled only when the clipped page is returned, so a skipped overlong line leaves no unreferenced artifact; the clipped-page prefix check keeps its old offset-aware semantics.
- `glob` and `grep` share one glob dialect (`pathlib.full_match`, with basename-any-depth filters for grep's `include`/`exclude`) and one default policy (hidden entries included, `.gitignore` opt-in); `grep` gains `include_hidden`, counts and reports files skipped as non-UTF-8, and `glob` applies its limit after a deterministic newest-first sort (bounded top-K heap). Binary sniffing treats ESC as text so ANSI logs render as text.
- `ResourceReaderServices` documentation now states that artifact reads are content-addressed workspace state, not caller-scoped; the files README documents the 64 KiB policy, the text-vs-range freshness split, the reader cursor contract, and the fact that disabling the files plugin removes every registered resource scheme from model reach.
- Verification: `tests/unit/plugins/test_files.py`, `test_files_artifacts.py`, `test_file_search.py`, `test_gitignore.py`, `test_find_plugin.py`, `test_skills_plugin.py`, `test_web_fetch.py`, `test_lsp_tool.py`, `test_lsp_managed.py`, `tests/unit/core/test_resource_readers.py`, `test_media_projection.py`; `ruff check`, `ruff format --check`, and `ty check src`.

### Cron recovers fact processing from a durable cursor
- Cron now keeps a durable `facts_cursor` in its v2 state (optional for stored v2 rows, defaulting to 0). On every writable run-start (`run_requested`), `wakeup_fired`, and `run_finished` notification it pages `read_facts` from the cursor to exhaustion with no page cap, processes wakeup/terminal facts in order through the same pending/settlement logic, and commits the advanced cursor atomically with state, events, and successor wakeups. A receipted observer error or stage-time state CAS leaves the cursor unadvanced; the next trigger replays the range. A firing whose terminal fact is in the same page settles without a live run, including resumed runs.
- Observer subscriptions now include `run_requested`; the plugin API exposes no writable process-startup/lifecycle hook (`session_start`/`session_end` leases are read-only), so process startup begins catch-up on the next writable trigger (new run start or claimed wakeup). Existing v1 cron state still requires a reset; v2 state without the new cursor loads and starts from zero.
- Verification: cron unit tests for >200-fact paging, post-CAS recovery, terminal-only and same-page settlement, no duplicate observer/catch-up settlement; integration cron suite; `ruff check`, `ruff format --check`, `ty check src`.

### Cron settles from wakeup facts, not history scans
- The cron observer now subscribes to `wakeup_fired` and `run_finished`. A fired wakeup records a durable pending settlement (schedule/wakeup, fired sequence, role, payload); the next terminal run settles it independently of the run id, so an approval/ask park and its resume still re-arm or retire the schedule. The bounded 3-page history scan and `cursor_sequence` are gone; a late replayed firing whose run already finished pauses visibly with `settlement_missed`.
- Schedule creation, deletion, and re-arm stage wakeups/cancellations through `stage_wakeup`/`stage_cancel_wakeup`, so a cancelled or CAS-rejected tool/command/observer result leaves no orphan wakeup. Delete/claim remains deliberately non-interrupting and now carries a bounded note.
- Recurring policy is enforced at creation and settlement: `every` is 1 minute to under 7 days, a first/next fire at or after the 7-day expiry is refused or retired, and a typed budget/`limit_reached` stop disables a recurring schedule instead of re-arming. One-shot failure inspection is preserved. State schema v2 stores the actual armed `next_fire_at`, pending settlement, and last terminal sequence; malformed state yields a bounded `schedule_error` event or a clear tool/command failure.
- `cron_list` reports the stored armed/pending instant and status, and `/loop` documentation now states that fired prompts are ordinary user text, the 1-minute minimum, the cancellation path, and the in-flight-run caveat.
- Verification: cron unit/integration (long-sequence wakeup facts, parked approval→resume, duplicate settlement, staged create/delete/CAS, expiry/limit policy); `ruff check`, `ruff format --check`, and `ty check` on the changed files.

### Plan overlay is the single mode truth
- The plan plugin no longer declares session state or a deactivation transform. `/plan`, `/plan off`, `/plan status`, and the plan context all read the core-owned `session_overlays` row through the new owner-scoped `services.overlay_active()`; `services.session_read_only()` exposes the effective stance for the status note. Enter/off are last-writer overlay operations, so a concurrent pair can never disagree with enforcement.
- Legacy plan state rows are ignored (and can no longer block `/plan off`). Disabling the plugin deletes its overlay in the activation transaction; no state is parked or restored. `/plan status` reports `Plan mode: active`/`inactive` and names another read-only reason when the overlay is absent but the session is still restricted.
- The plan instruction now denies only external mutation (`WRITE`/`EXECUTE`); `SESSION`, `NETWORK`, and read-only `SPAWN` remain available. Documentation covers hooks, pre-existing background work, LSP denial, web egress, and the `/core reload` configuration exception.
- Fixed the stale changelog claim that overlay mutation needs a `direct_user` authority marker: plugins are trusted and overlay setters are owner-scoped `PluginServices`.
- Verification: plan unit/integration and focused overlay/activation tests; `ruff check`, `ruff format --check`, and `ty check` on the changed source files.

### Unstarted child driver recovery
- Spawn birth records now carry the accepted driver input (`prompt`, `max_steps`). Startup recovery continues only a pristine reservation whose queued driver future was lost at close, repairs a missing parent spawn fact first, and never replays a child that already ran or was explicitly cancelled.
- An idle reservation that cannot be safely started (missing/malformed birth, revision/root mismatch, committed work without a run identity) is claimed once as a bounded failed run and published as a parent fact/notice instead of staying idle forever.
- Verification: focused Core collaboration/delegation recovery tests; `ruff check`, `ruff format --check`, and `ty check src` green.

### Typed owner-budget exhaustion stops
- A run stopped by a known owner budget now records a typed `BudgetExhaustion` on `core.run_interrupted` and `RunFinishedFact`: `owner_tokens` with the exact `max_input_tokens`/`max_output_tokens`/`max_total_tokens` source, `owner_cost_usd`, or `owner_elapsed_seconds`, with the measured consumed value, configured limit, clamped remaining, and `raise_owner_budget` continuation. Enforcement thresholds, stop status, and stop cause are unchanged; provider-turn and root-action forms are unchanged.
- An unknown owner metric still fails before dispatch and produces no typed exhaustion, so missing token/cost/elapsed measurements are never replaced by guessed counters.
- Verification: 163 passed across turn-execution domain, core facts, SDK contracts/SDK-fact integration, model-query, goal unit/integration, btw, and the governance/collaboration budget regressions; `ruff check`, `ruff format --check`, and `ty check src` green.

### Goal accounting and state-transition hardening
- Finite `goal.edit` budgets now refuse visibly when the requested budget is at/below closed-window spend or leaves no tokens for the current open window; non-active edits follow resume's remaining-spend rule, so an active goal is never left with a zero/underfunded Core allowance.
- Create/set/resume and `RunFinished` use one single-pending pursuit path: the owner's queued pursue message is replaced in the same transaction, so a run cannot leave two pending pursue messages while repeated resume still starts work.
- The plugin declares `StateSchema(version=SCHEMA_VERSION)`; hot activation validates state payloads and accepts the explicit cleared `{}` row. Windows now require an explicit `end_sequence` key, non-negative ordered bounds, no overlap, and at most one final open window; cleared state is distinguished from arbitrary falsey payloads.
- `update_goal` is idempotent for the current status, refuses `blocked` from `complete`/`paused`, and stages no duplicate terminal event. `RunFinished` saves only on real state change, and only an objective edit resets the blocked audit.
- `user_stop` pauses/clears/cancels only when it actually transitions an active goal; paused/complete/limited goals retain their Core budget and emit no false pause. `/goal clear` clears stale budget/continuations even when no goal exists (malformed state still fails visibly), and views/forms/results show the truncation note, `Unbounded` remaining, consistent required labels, and pause remaining tokens.
- Goal accounting consumes model-query `UsageFact`s by dispatch sequence exactly once; a side-query bill is charged to its window without subtracting the closed-window report twice.
- Core `limit_reached` stops now pause an active goal at the stop sequence, cancel its automatic queue, and record `goal_paused` with the stop cause plus any typed `budget_exhaustion`; the goal's own token budget and Core constraint stay intact for edit/resume, and provider-turn/root-action limits are never mislabeled as the goal token cap. Complete/paused/limited goals are untouched. The goal budget is documented as a session-scoped cap, not a child/chain budget.

### Model-query spend reaches observers
- A committed `core.model_query` now decodes as exactly one public `UsageFact` with `source="model_query"`, the invoking owner, exact event/dispatch sequence, provider/model, unknown-preserving usage, cost, and elapsed time. Live delivery reuses the frozen-eligibility/once-only receipt path, so `usage` observers (goal accounting, budgets, compaction) see side-query spend without a second session-report read; the session usage projection still bills the same event directly and is not doubled.
- `RunFinishedFact` now carries the core's typed `budget_exhaustion` when a finite provider-turn, root-action, or owner budget cap stopped the run.
- Model-query events written before this contract (no frozen `eligible_owners`) stay readable through `read_facts` but are not replayed to push observers, because no honest recipient list was recorded. A side query committed before a root session's first run stays pending until a run captures a root; child sessions use their birth record.
- Verification: core facts/model-query/SDK-facts, btw, find, compaction, commit-pipeline, goal unit and goal integration suites = 202 passed plus 200 SDK tests; `ruff check`, `ruff format --check`, and `ty check src` green.

### Durable hook outcomes and result-preserving notes
- Lifecycle hooks now keep their evidence: every `session_start`/`session_end` invocation appends one bounded `core.hook_invoked` event per owner and run, carrying the returned note, a bounded failure, or an explicit `silent` outcome. The event field set is `kind`, `owner`, `logical_turn`, `status`, `outcome`, and optional bounded `note`/`failure` (with `*_truncated` flags); the durable record is also the exactly-once guard, so a same-run re-entry cannot ask an owner twice. A hook failure never changes the run's decision.
- `session_end` now rides the terminal commit for `completed`, `failed`, and `interrupted` runs, including `stop`/user stop, owner cancel, limit reached, shutdown, parked approval cancellation, and a terminal background tool-wait interruption. The interrupted record carries `status="interrupted"` and the stop reason as `error`. There is no second end record on failure paths.
- Post-tool hook notes append without flattening the result: `TextOutput.text` is extended, `CompositeOutput` gains one trailing `TextPart` with all original parts/bounds intact, and `EmptyOutput`/`AttachmentOutput` extend `presentation`. `body`, `coverage`, `changes`, `steering_context`, `result_reference`, and output bounds/references survive. An output outside the closed SDK union is refused visibly instead of being replaced by text.
- Mutating pre-tool gates skipped under read-only/plan now append a best-effort `core.hook_skipped` event (`kind`, `owner`, `reason`, `tool_name`, `tool_call_id`, `logical_turn`). Denial semantics are unchanged: the skip is visibility, not a refusal.
- SDK: `RunLifecycle` and `Plugin` documentation now state the durable-event shape, once-per-run guard, and interrupted/failed end statuses.
- Verification: lifecycle/hook-output/pre-gate/post-hook/artifact/lease/ask/background/turn/tool/SDK and hooks-plugin integration suites = **316 passed**; `ruff check`, `ruff format --check`, and `ty check src` green on the changed files.

### Visible child delivery and strict child facts
- `send_child` receipts now distinguish `parked` from `queued`: a recoverably interrupted child keeps the follow-up durable but cannot claim it without an explicit resume, so the receipt no longer promises future consumption. A claim conflict whose continuation is no longer durable fails visibly.
- Child terminal facts are decoded strictly: required child/run identity and terminal status must be present and exact, optional strings are no longer coerced, and a malformed/missing run id can no longer match an arbitrary run. Recovery publications record a verbatim `output_error` when the provider result cannot decode instead of silently publishing `output=None`.
- Verification: focused Core collaboration/SDK receipt/fact-decoder tests; `ruff check`, `ruff format --check`, and `ty check src` green on the changed files.

### Plugin model-query accounting
- `core.model_query` usage now participates in the session usage report and every active owner budget: a plugin-invoked query is charged once, attributed to the invoking owner, and missing usage/cost stays unknown. Budget admission runs before a side query and refuses an already-exhausted window with the same visible reason as a turn dispatch.
- The usage commit is strict, so a billed query whose usage fact cannot be persisted fails the call instead of disappearing; a reply that unexpectedly carries tool calls still records its measured bill before the contract error is raised. No retries or fallbacks were added.
- Verification: `tests/unit/core/test_model_query_structured.py` + `tests/integration/test_btw_plugin.py` + the real-find judge round trip = 17 passed; related usage/budget/find batch = 65 passed; `ruff check`, `ruff format --check`, and `ty check src` green on the changed files.

### Find files queries
- `find` no longer imports or instantiates `GrepTool`/`ReadTool`. The files plugin registers typed `workspace.find_grep`/`workspace.find_read` queries whose handlers invoke the same tools, so disabling files removes find's workspace access. Find returns a visible `find_files_unavailable` failure with no direct-read fallback; malformed query answers are `find_query_contract` failures.
- Verification: `tests/unit/plugins/test_find_plugin.py` 38 passed; `tests/unit/plugins/test_files.py` 90 passed; `tests/unit/test_bundled_sources.py` 1 passed; `ruff check`, `ruff format --check`, and `ty check src` green.

### Find: judge coverage, network effect, bounded evidence
- `find` now compares candidate ids against returned verdicts: candidates with no verdict appear in `coverage.unjudged` as `missing_verdict`, force `partial`, and add a model-visible detail line. This replaces the previous `ok`/`no_hit` claims when a judge silently omitted candidates.
- Effects move to the honest whole-tool union `READ`+`NETWORK`; `find` is therefore never replayed after a crash. Literal mode remains model-free. The tool-level declaration and future per-operation effects are documented in the find README and the plugin-authoring contract.
- The judge prompt is JSON-framed as untrusted data, capped below the core's 64 KiB limit (including the structured suffix), and may drop suffix candidate cards with a visible `prompt_budget`/`partial` reason. `query` is capped at 1000 characters and `max_output_tokens` at 8000. Only match lines shown to the judge are selectable (`line_not_shown` otherwise).
- Provider failures are classified from `ProviderExecutionError.kind` (cancelled, transient, not_configured, missing_auth, …); the unreachable `timeout` status is removed. Cancelled turns caused by the caller report a confirmed stop. `model_calls`/`candidates_judged` no longer claim a dispatch that never happened.
- Evidence validation distinguishes `range_too_large` and `evidence_page_clipped` from real out-of-range lines, and opaque/binary read pages are typed `evidence_unreadable` instead of a bare `ValueError`. Model-visible detail now reports limit drops, snippet caps, dropped/failed prescreen terms, and unreadable fallback evidence. Literal/fallback matching is case-sensitive, matching “exact text”.
- `respect_gitignore` defaults to true and is passed explicitly to every shared-grep call; `respect_gitignore: false` is the deliberate escape hatch for ignored/generated files. Grep's own default is unchanged. Only the search root's `.gitignore` is read; nested ignore files and explicit-file bypass are documented.
- Verification: `tests/unit/plugins/test_find_plugin.py` 34 passed; `tests/unit/test_bundled_sources.py` 1 passed; `ruff check`, `ruff format --check`, and `ty check src` green.

### Compaction budgets, summaries, and re-enable hardening
- Budget: `threshold_tokens: 0` is consistently "off" with or without a catalog window; an explicit reserve at or above an explicit threshold is refused, and a defaulted reserve that cannot fit under an explicit threshold is dropped instead of collapsing the trigger to `1`. The observer returns before reading history when the gate is unsized.
- Default auto-compaction: the `usage` observer's derived gate now uses the dispatch's persisted effective input limit (`UsageFact.input_limit_tokens`, read from the committed `PROVIDER_INTENT.projection_allocation.limit_tokens`) instead of an absent window. No live model probe or guessed window is introduced; an absent/unknown allocation stays unsized, and an explicit `threshold_tokens` still overrides. The `run_finished` path has no allocation of its own and remains unsized without an explicit threshold.
- History paging: `HistoryServices.read_context_history` accepts `after_sequence` and returns ordered pages whose safe boundaries are certified from the session's first event (never a page suffix). Compaction reads 600-record pages to the session end, so the old 600-event cap and its silent no-op are gone; `run_finished` and manual `/compact` see the same full prefix, and the core still revalidates every projection.
- Deactivation: the parked state clears `last_projection` (the cursor survives), so a re-enable can re-project immediately after the core deletes the row instead of waiting for a new provider-visible event.
- Summaries: the material is now a bounded representative sample (earliest constraints plus newest covered work) with bounded declared tool-call arguments, omitted-image and truncated-material markers, and an explicit untrusted-data instruction. Tail retention counts provider-visible characters rather than JSON payload bytes; an image-bearing or unknown-image newest dispatch disables the rate instead of inflating it.
- Docs: the "verifiable" compaction claim is removed; prefix-certified history paging, the absent-allocation/unsized `run_finished` behavior, the retention fallback, the no-op wording, and inner-vs-outer `enabled` are documented. The older "Model-only compaction" note that stored `deterministic` rows still validate is superseded: state v2 refuses that kind.

### Exec hardening: typed failures, cancellation cleanup, bounded stdin, honest ps/logs
- The expected-failure boundary (`ToolDiagnosticError`, `raise_tool_diagnostic`, `expected_failures`) moved to the shared `capabilities/tool_errors.py` and now guards both exec tools as well as the files tools; only the diagnostic error and pydantic validation become results, while bare `ValueError`/`OSError`/programming errors propagate. Exec input/environment failures (invalid workspace, failed/duplicate start, unknown or foreign process id, corrupt process state, closed stdin, unconfirmed stop) are typed diagnostics.
- `background_process start` checks cancellation after spawning, after persisting the identity, and after the readiness wait; it stops the process group and persists a confirmed exit instead of returning a cancelled success note. `send` is capped at 64 KiB and uses a non-blocking, deadline- and cancel-bounded core pipe write that reports partial writes exactly.
- `ps` renders process rows in model text with a per-line cap and total render budget (omissions disclosed, typed body retained), scoped to the caller's session (foreign ids are unknown); `logs` shows its real next offsets, enforces per-line and total render budgets, fixes `truncated` to describe clipping/scan caps/next pages, and points at `proc://` byte paging instead of private spool paths. Omitted `proc://` byte limits default to `MAX_RESOURCE_PAGE_BYTES`, and both exec tools declare only `EXECUTE` (SPAWN remains delegation's effect).

### Files capability: honest page hashes, merged range edits, workspace-only mutations
- `read` now reports a SHA-256 and whole-file coverage only for an untruncated page starting at offset 1 and reaching EOF; offset>1 pages never claim them, and partial pages omit them while keeping `next_offset`. Line count is reported whenever the read reaches EOF (including offset>1 and clipped artifact passes). Visible over-long lines switch immediately to one full-file artifact pass with a hard line cap, digest/byte-count checks, and a visible-prefix consistency check; `hash_only=true` supplies `expectedHash` after a partial read. `edit` absorbs LSP-style range edits (`mode="range"`, multi-file, optional `positionEncoding`/`version`) and `apply_workspace_edit` is removed from the plugin surface; both edit modes share one raw-bytes/hash/decode/preflight/atomic-replace core, match EOL-insensitively, preserve LF/CRLF/lone-CR files, refuse mixed endings visibly, and report every changed file's new SHA-256. `write` and both edit modes reject targets outside the workspace with a typed failure (invalid paths are a separate `invalid_path` diagnostic) while `read`/`glob`/`grep` keep external read access. Public file/find invokes convert only shared file diagnostics and pydantic argument-validation errors into typed failures; programming and I/O errors still raise.

### Zero-compat lifecycle state and ordered public-fact delivery
- Compaction state (user-visible): the plugin's state schema is now version 2 and requires `schema_version` plus `summary_kind: "model"`. A stored version 1 state, a missing required key, or the retired `deterministic` kind is refused visibly; there is no read-time migration or normalization.
- Fact delivery (user-visible for state that violates the contract): a child without its captured birth authorization, or a run without a valid cursor root/budget, now raises `FactDeliveryContractError` (a typed `ValueError`) instead of delivering on a rootless lease. The store already refuses new rootless births; recovery must start from a complete capture.
- Public facts committed outside a turn (child spawn, command invoke/confirm, background invocation) now share one stamp-and-deliver path. Eligible owners are frozen at commit, delivery happens before the call returns, and nested observer commits are queued behind the active delivery so observer-visible order equals durable event order. A failed child-spawn fact commit is visible to the caller instead of being downgraded to a diagnostic.
- Duplicate/dead surfaces removed: one TUI approval-payload decoder (`tui/gates.py:approval_gate_from_payload`) shared by stream events and approval receipts; one `BudgetExhaustion.from_payload` decoder; one `wire_object` guard in `core/execution.py`. The `background_live_actions` snapshot set, the duplicate live background-cancel dispatch, the duplicate `end_activation` call, the private-snapshot `version` field, `logical_turn` default fallbacks, and TUI `getattr(terminal, "height", 24)` fallbacks are deleted. Lifecycle states are StrEnums decoded once in storage (`SessionStatus`, `CheckpointKind`, `ContinuationStatus`, `ConfirmationStatus`); an out-of-set stored value raises `StoredValueError`.
- Internal splits: `core/execution.py` (87 lines), `core/context_projection.py` (305 lines), and `core/fact_delivery.py` (371 lines) now own the execution projection, provider-context construction, and observer delivery; `engine.py` is 5,633 lines. See the maintainability entry below for the collaborator history.
- Verification (2026-11-21): serial `uv run python -m pytest -q` = **2476 passed in 25:03**; `ruff check .`, `ruff format --check .` (479 files), `ty check src`, `frontend:api:check`, `frontend:lint`, `frontend:typecheck`, `frontend:test` (90 passed), and `pre-commit run --all-files` all green. Two TUI test fixtures were made deterministic during the gate: the stream-cancel stub now exposes `height`, and the async RPC start assertions wait for the client start event; isolated reruns were 2 passed and 5 passed.

### Maintainability cleanup: background/TUI splits, provider registry, CLI parsing, durable media sidecars
- Core: `core/background_execution.py` (767 lines) now owns background driver invoke and tool-wait accounting; `Core._build_runtime` is the single cold/hot runtime builder; `LeaseContext` is composed from frozen `LeaseIdentity` + `LeaseStaging`. `engine.py` is 6,058 lines. Remaining shared point: `_commit_tool_wait_events` stays in `Core` because cancellation settlement and tool wait share its atomic commit/notify path.
- TUI: stream event families move to `tui/stream_handlers.py` (306 lines); `terminal_app.py` is 2,225 lines. The idle-render test uses the shared `wait_for`, and no event-ordering or scrollback-commit behavior changes.
- CLI (user-visible): root `--workspace`/`--state-dir` are parsed by a standard argparse pre-parser and remain accepted before or after the subcommand, including `--opt=value`; `--` still ends option parsing for prompts. The hand-rolled argv scanner is gone, so option/value knowledge lives only in argparse.
- Durability (user-visible): artifact `.media` sidecars are written to a temporary file, flushed and fsynced, hard-linked into place (first claim wins), then the directory is fsynced. A crash can no longer publish a referenced artifact with an empty media type; content addressing and `ArtifactReference` are unchanged.
- Providers (internal import surface): the provider row module/data moved from `capabilities/providers/native/` to `capabilities/providers/registry.py` + `provider_table.json`. The private `voidcode.capabilities.providers.native.provider_table` import path is deleted; configuration and provider behavior are unchanged. Out-of-tree code importing that private path must switch to the registry.
- Tests (internal): `mise run test`, `test:coverage`, and CI run pytest serially (no xdist); shared `loopback_server`/`wait_for`/`register_core` cover the remaining suites, with the remaining local fixture exceptions recorded in `docs/TODO.md`.
- Verification (2026-11-21): serial `uv run python -m pytest -q` = **2470 passed in 25:05**; `ruff check .`, `ruff format --check .` (475 files), `ty check src`, `frontend:api:check`, `frontend:lint`, `frontend:typecheck`, and `frontend:test` (90 passed) all green. After hook-required formatting-only edits, the five touched test files re-ran **48 passed**.

### Runtime ownership literals: kernel → core (BREAKING for old state)
- Event `source`/`actor`, artifact `owner`, session overlay owner, continuation owner (including SQL predicates), and the terminal StopCause/status are now the literal `"core"` / `"core_lost"`. Tests and current docs/contracts were updated with them.
- No read-normalization or compatibility shim: rows/events written by older builds with `"kernel"` or `"kernel_lost"` are not mapped. Under the existing zero-backward-compatibility policy, old-database bookkeeping rows/statuses are no longer recognized; start from a fresh state directory when crossing this change.
- Historical `docs/CHANGELOG.md` entries and the intentional audit lines in `core/TODO.md`/`docs/TODO.md` that describe the deleted `kernel_identity` table or the old `owner='kernel'` row are left verbatim as history.
- Verification: serial `-n0` — `test_files.py` 66, `test_facts.py` 11, `test_artifacts.py` 9, `test_delegation.py` 3, `test_background_actions.py` 18, `test_background_tool_wait.py` 13, `test_core_transport.py` 13, `test_resource_caps.py` 8 (141 passed); renamed-literal consumers (`test_followup_queue`, `test_followup_image_refs`, `test_image_input`, `test_p2a_features`, `test_storage`, `test_core_tui`, `test_session_client_conformance`, `tui/test_live_tool_progress`, `test_sdk_facts`) 141 passed; `grep` over `src/voidcode/**/*.py` finds zero `"kernel"`/`'kernel'`/`"kernel_lost"` literals; `ruff check .` passed, `ruff format --check .` 471 files formatted, `ty check src` passed.

### Config ingress single loader and second test-factory tranche
- `cli._tui_prefs` now reads `voidcode.json` once through `config.load_config(..., allow_missing=True)`; the hand-rolled `json.loads`/`parse_config` and `except Exception: file_tui = {}` are gone. A missing file still means defaults; a malformed or unreadable file now fails visibly with its path (`main` prints `status=failed`) instead of silently discarding the user's TUI preferences.
- `bootstrap.config_from_snapshot` keeps the private-snapshot credential boundary (digest-verified snapshot only; no live file or environment) and the explicit “all five sections present” refusal, but drops per-section `isinstance` + `json_wire_object` copying; section shapes are validated by the single `parse_config` path.
- Tests: six integration files (`cron`, `todo`, `plan`, `review`, `skills`, `btw`) now use `core_factory.loopback_server`; 22 passed serially (`-n0`). New CLI prefs tests cover file values and the visible malformed-file failure (`test_cli_arguments.py` 10 passed); `test_provider_passthrough.py` + `test_config.py` 25 passed. `ruff check`/`format --check` and `ty check` clean on changed files.

### Shared search defaults, single-source constants, dead SDK surface, test core factory
- Search defaults: `DEFAULT_IGNORE_PATTERNS` is now one table plus `is_default_ignored` in `capabilities/files/_common.py`, with one documented semantic: exact directory names skipped at any depth, and an explicit `path` naming such a directory is still searched. Both `glob` and `grep` use it, and both descriptions state the default. Behavior change: `grep` no longer enters `target/`, `vendor/`, `.venv/`, `venv/`, `.idea/`, `.vscode/`, `tmp/`, `temp/`, `logs/`, `coverage/`, `.cache/`; `glob` no longer hides a regular file whose name matches an entry (only directory components are skipped). Regression coverage in `test_file_search.py` pins the shared default set and the explicit-path override.
- Constants: `RASTER_IMAGE_MIMES` moved to `sdk/tools.py`; `PAGE_BYTES` to `sdk/services.py` (core history renderer imports it); `MAX_PAGE_BYTES` has one definition in `core/artifacts.py` (`processes` imports it); provider `DEFAULT_TIMEOUT_SECONDS`/`OUTPUT_CAP_WHEN_UNKNOWN`/`PLACEHOLDER_API_KEY` moved to `native/_wire_common.py`; the unread `WEB_URI_PREFIX` copy in `web_reader.py` is deleted. Per-plugin `_MAX_EVENT_PAGES`/`_EVENT_PAGE_SIZE` stay local by the recorded cross-plugin isolation decision.
- SDK: the four never-implemented `ArtifactServices` resource discovery/enumeration/search Protocol methods (`resource_schemes`/`resource_capabilities`/`enumerate_resources`/`search_resources`) are deleted with their `FakeServices` stubs; the `resources.py` DTOs and `ResourceReader` slots remain for the accepted-but-unimplemented design.
- Tests: new `tests/fixtures/core_factory.py` (`loopback_server`, `open_core_for_test`, `write_loopback_config`, `close_cores`) and an autouse conftest teardown; six files migrated off their private copies (`test_artifacts`, `test_background_processes`, `test_post_tool_hooks`, `test_services_s3`, `test_window_projection`, `test_delegation`). Remaining copies are recorded in `docs/TODO.md`.
- Verification: `test_file_search.py` 33 passed; the six migrated files 27 passed with `-n0`; `test_resource_caps.py` + `test_sdk_direction.py` 11 passed; provider/media/files/web/MCP/history/coverage batch 169 passed (10 pre-existing `test_media_projection` failures from a concurrent `store.py` edit were not part of this change); `ruff check`/`ruff format --check`/`ty check` green on all changed files.

### Liquidation (zero backward compatibility)
- Storage/identity (`core/storage`): `kernel_identity` table, `_verify_existing_file` probe ritual, and `READABLE_SCHEMA_VERSIONS` deleted; identity is the native SQLite file header (`PRAGMA application_id` + `user_version = 6`) checked on the single open connection (`store.py:537-548`). `wakeups` gained real `root_id`/`root_action_budget` columns (magic `_voidcode_core_wakeup` key gone); `background_actions` is an independent table (`schema.sql:137`); checkpoint root/approval data promoted out of JSON; `json_extract` eliminated from store SQL; `session_events` carries `payload_bytes` plus a `(session_id, event_type, sequence)` index; `_session_record` length guards, the legacy inline-image branch, rootless-birth downgrade, and spawn-hash/spec legacy patches deleted (old rows fail visibly, e.g. `delegation.py:517` raises `KeyError`).
- User-visible: database files from older builds are REFUSED (`ForeignDatabaseError: unsupported identity`), never migrated — delete the state dir to start over. Admission snapshot shape changed (credential-bearing private snapshot vs credential-free public payload, hash-linked in `admit_live`; old version branches deleted). Web `?token=` URLs are ignored (token via prop or per-tab sessionStorage gate).
- SDK: ask runs a real Core park/answer loop (catch at `core/plugins.py:1183`, stage at `core/services.py:1446`, park commit at `core/engine.py:6621`, `answer_ask`/`cancel_ask` resume; event+binding persistence, no dedicated park table; proven by `tests/unit/core/test_ask.py` park/answer/cancel tests) — landed outside this liquidation's turns, taken as given. Foreground composition still unwired (open tracker: the P1 item in SDK TODO). Clone tax: `ToolDiagnostics` freeze merged to a single pass, `child_schema` wires once; full `validate_python(strict)` migration REFUTED (strict dataclasses reject dict input; cost exceeds the tax). `codec`/`services` compat shims and `gates` `compare=False` deleted; transcript reuses codec's `ToolResultWire` (single wire definition; `ToolCallWire` gone, calls ride the `ToolCall` dataclass); `ObservedChange`/`ResourceChange` merged into `Change`; `child_schema`/`result_schema` split into single-purpose validators with no copied logic; `limits.py`/`history.py`/`rpc.py` deleted (`icons.py` kept: shared `Icon` type); `normalize_default_shortcut` kept in `sdk/commands.py`; `gates.py` moved to `tui/gates.py`; `PluginServices` split into focused sub-Protocols (State/Child/ScheduledWork/History/Tool/Artifact/Suspend/Process/Budget).
- Core runtime: per-invoke 20Hz watcher thread, retry 50ms poll, `sleep(0.1)` 30-minute busy wait, and `wait_background_actions` `sleep(0.2)` race deleted (cancel subscription + shared lock); `services.wait_children` returns `ChildOutcome` directly (dict round-trip gone); `child_history.py` inlined; `activation.py` extracted from `engine.py`; fact `changes` serialize via `Change.as_payload` (unset fields omitted, no `content_hash: null` noise); `core_error_status` takes typed exceptions. NOT split (recorded open): `LeaseContext`, single-module `store.py`.
- Plugins/capabilities: offline tokenizer stack (`tokenizer.py`, `claude_tokenizer/`, `tokenizer_data/*.bz2`) deleted; `goal` `.voidcode/attachments` legacy read deleted and state fields pruned (23→19); `todo` `summary` is now derived, dual reminder machines merged into one policy parser; `subagents` `_CHILD_OPTIONAL_KEYS`/hand `_parse_*` and monitor JSON-in-choice-id deleted; workflows triple `json_wire_object(own_json_object(...))` round-trips eliminated and `_run_node` variants merged; MCP preview over-limit now raises instead of silently truncating; process-readiness poll kept as named `_READY_POLL_SECONDS` (no event to wait on); `cron`/`compaction` legacy ports kept untouched (out of scope); review keeps its local output pager; grep/glob kept per-tool ignore lists (name vs path-part matching; superseded 2026-11-20 by the shared table above).
- Transport/TUI: `http.py` dead params and hand-built openapi deleted (served `/api/openapi.json` is now registry-built, components-only; `paths` empty by design); `CoreLocalClient` passes Core objects through with zero dict round-trip; 100ms/200ms event-stream polls replaced by push; `terminal_app` gained an input thread + `SessionFollower`, arrival-stamped ESC disambiguation, kitty ack-deadline lifecycle, 1s idle park with resize wake, split `_render_frame` (`render_approval`/`render_artifact_viewer`/`render_overlay`/`render_composer`), and a data-driven composer `Keymap`; composer keeps its own width engine (coupled to paste-block display mapping, not shared with `term.py` paint code); `term.py` Win32 ctypes backend and per-call `rich.Console` deleted, Kitty probe lazy; `views.py` `view_type` if-chain restructured; local slash commands NOT unified into the catalog (12/13 have no counterpart — product decision, see TUI TODO).
- Frontend: `CoreApp.tsx` split into hooks; generated API types follow the components-only backend document (dead `ToolCall` alias deleted).
- Verification: `mise run check` green (lint, ty, 2444 Python tests, vitest 90, eslint, tsc, api:check) except 2 pre-existing HEAD-red failures (`test_todo_plugin` mutated-flag, `test_workflows_restart` approval-park — both reproduce on clean HEAD `97d890fc`) plus rare xdist-only flakes (green in isolation); full pre-commit green.
- Limits: old DBs/snapshots are refused, not migrated. `LeaseContext`/`store.py` splits, TUI config-file rewrite ban, and `cli` argv normalization remain open (see TODOs).

### SDK surface for suspendable interaction, discovery, and raw capture
- `PluginServices` gains `suspend_foreground_composition`/`suspend_for_ask` (stage-and-raise, never return), `resource_schemes`/`resource_capabilities`/`enumerate_resources`/`search_resources` (these four were later removed as unimplemented; see the top Unreleased section), and `raw_capture`/`raw_media_type` on both process runners; `ProcessResult` gains `raw: tuple[RawStreamCapture, ...]` (empty in text mode, exactly the stdout/stderr pair in raw mode). `resources.py` gains `ResourceSchemeCaps` (unconditional non-empty `detail`), enum/search request/page/match shapes, `ResourceUnsupported`, and defaulted `ResourceReader` slots. `gates.py` gains `AskGate`/`AskRequested` with arrival-ordered `pending_gates` and activation drop of stale asks. `client.py` gains `RunSpec`/`ResumeSpec.interaction` and `RunResult.pending_ask` (omitted-when-None, existing flows byte-identical); generated `frontend/.../api.d.ts` refreshed for the new wire field (+7, `pending_ask` only). `FakeServices` carried raising stubs for the six new Protocol methods (the four resource stubs were removed 2026-11-20).
- Verification: 5 new SDK test files, 169 nodes (`test_suspend` 21, `test_foreground` 14, `test_ask` 86 incl. the full validator matrix, `test_resource_caps` 36, `test_process_capture_shapes` 12); full unit 2198 passed + 1 skipped; `test_sdk_direction.py` green; `mise run lint` + `mise run typecheck` green.
- Limits: Core does NOT implement any of this yet — no `SuspendPark` catch site, no park rows/checkpoint bindings, no resume/answer/cancel entries, no enum/search dispatch, no raw spill path; calling the new services on a real runtime is unhandled and the `FakeServices` stubs raise `NotImplementedError`. Transport `RunRequest`/`ResumeRequest` models are untouched (no `interaction` on the wire yet). D1/D2/D3 enforcement (park refusal, nested refusal, unattended gate) is Core-side future work; the SDK only declares the errors and fields.

### Reference-backed queued follow-up images
- `engine._queue_followup` no longer inlines image bytes into the continuation payload: each image is spilled to a kernel-owned artifact and the payload carries only a `{media_type, sha256, bytes}` reference through the existing `ArtifactStore` spill path — no second blob store. The claim path (`_drive_pending` → `_rehydrate_followup_images`) reads each reference back through `read_artifact_content` with digest+size verification and rebuilds the same base64 bytes the idle direct path commits, so delivery still lands as an inline `USER_MESSAGE` with identical provider-visible content. Legacy inline entries still decode in place; text-only follow-up payloads are byte-identical (no `images` key); owner/source/role/root lineage is untouched and no new MAX is added — size discipline stays with the continuation/event bounds.
- Verification: new `tests/unit/core/test_followup_image_refs.py` 4 passed (over-bound image commits via refs, claim rehydrates byte-identical to direct, text-only unchanged, missing bytes fail visibly); full unit 2029 passed + 1 skipped; integration `test_core_governance` + `test_core_transport` 50 passed, `test_subagents_monitor` 13 passed; `mise run lint` + `mise run typecheck` green.
- Limits: invalid base64 is now refused visibly at queue time (previously accepted inline while small, then failed at the provider anyway). A rehydrated delivery that would breach the 4 MiB event bound completes the continuation as failed and raises instead of committing — visible, never text-only. The rehydrated `artifact_id` is normalized to the content digest; provider-visible `media_type` + `data` are identical to the direct path.

### Monitor integration migration to green
- Test-only migration of the 6 pre-existing `tests/integration/test_subagents_monitor.py` failures; no production code touched. Group A: the three census/parked/disarm nodes drive their fence-gated racing runs through the internal `core._run` with the parent's captured birth authorization (`prompt_max_bytes=CHILD_PROMPT_MAX_BYTES`, `_root_id=_captured_child_root_id`), exactly as the child driver does — a fenced `send_child` would be refused by design. The two fence nodes (`test_cancelled_sdk_invocation_cannot_register_work_after_the_fence`, spawn/send params) move to `send_child` + `join_child` with join vocabulary (`cancelled` / `owner_cancel` instead of `interrupted`), plus a passthrough for the outer parent-authorized send in the registration gate. Group B: the BIG detail marker drops from 4000 to 2000 reps (38,004 bytes of marker, 44,211 encoded) — still multi-page (~76 KiB of history across the 40 KiB page) yet under the 50 KiB tool-result commit ceiling, so it commits verbatim.
- Verification: `test_subagents_monitor.py` 13/13; full unit 2029 passed + 1 skipped; `mise run lint` + `mise run typecheck` green.
- Limits: none on behavior — the file only exercises previously-unrunnable assertions through paths the fenced gates admit.

### task_batch top-level shared context
- `task_batch` spawns accept an optional top-level `context: string`, declared once per group: the parser is strict (unknown top-level fields refused), and `context` on `operation=output` is refused as spawn-only. Each item's spawn prompt becomes the fixed template `Shared context:\n{context}\n\nTask:\n{prompt}`, merged before any profile prefix; an absent or blank context leaves item prompts byte-identical. The context is never persisted (`DelegationState`/`ChildRecord` unchanged), never inherited across calls, and never widened on output reads. Fingerprint analysis: batch items have no keyed retry (fresh uuid group per spawn, no `idempotency_key`), and the prompt is a Core `_spawn_spec_hash` field (`core/delegation.py:387`), so a changed context yields a different effective spec and can never reuse another context's settled result — the same class as the schema-fingerprint refusal. Plugin-only; no Core/SDK, permission, lineage, or scope change.
- Verification: 7 new unit tests (merge, verbatim template, empty no-op ×3, validation, fingerprint separation, profile-prefix order, no-inheritance); `tests/unit/plugins/test_subagents_plugin.py` 80 passed; new real-Core e2e where the child observably receives the merged prompt and `wait` keeps its exact run/output identity (integration `test_subagents_plugin` 8 passed); full unit 2025 passed + 1 skipped; `mise run lint` + `mise run typecheck` green.
- Limits: the context is group-wide (no per-item override or opt-out); an over-long merged prompt surfaces as the Core child-prompt bound refusal on that item (partial spawn), with no plugin-side cap.

### Monitor detail-page consistency via content version
- The monitor detail character cursor now rides a content stamp: `_detail_version` hashes the exact rendered detail text (16 hex chars of SHA-256); same-window page turns carry `detail_version` while history-window advances address fresh text and carry none (stamped on arrival). A page turn whose text changed since rendering returns an explicit stale notice (Back to roster / Re-open detail) instead of shifted content. `detail_version` joins the command schema as an optional string; versionless entry renders unchanged.
- Verification: new `tests/unit/plugins/test_monitor_consistency.py` 6 passed (stale notice on change, full-text paging without change, same-window cursors, versionless advance); `test_monitor_labels.py` 4 passed; full unit 2025 passed + 1 skipped; `mise run lint` + `mise run typecheck` green.
- Limits: no immutable snapshot — a concurrent state change pauses paging with a notice rather than showing a frozen copy. `tests/integration/test_subagents_monitor.py` carries 6 failures (detail marker paging + 5 cancel/disarm/fence gate nodes) that reproduce identically on pristine HEAD `8df074f1` (worktree comparison, same nodes and messages) — pre-existing and unrelated to this change. (Migrated green by 'Monitor integration migration to green' above.)

### Write-time bounds on continuation/wakeup payloads and child-birth labels
- Closes the residual multi-MB-row class left by the committed-event guard: `MAX_CONTINUATION_PAYLOAD_BYTES = 1 MiB`, `MAX_WAKEUP_PAYLOAD_BYTES = 64 KiB`, `MAX_CHILD_LABEL_BYTES = 1024` (all `store.py` module constants). The services layer (`enqueue_continuation`/`enqueue_background_action`/`schedule_wakeup`/`spawn_child`) validates arguments with `ValueError`; the store (`enqueue_continuation`/`schedule_wakeup`/both `commit_staged` staged paths/`create_child_session`) refuses before writing any row (payloads with `StoreConflict` naming the bound and the offending size, labels with `ValueError` per the birth-record convention); an oversized staged row fails the whole `commit_staged` transaction. Checks run after idempotency-dedupe returns, so keyed retries still name their existing row. Rationale is storage/integrity (claim paths re-embed payloads verbatim into `CONTINUATION_STARTED`/`WAKEUP_FIRED` events), never silent drop/truncate.
- The bounds are measured, not from thin air: throwaway instrumentation over the full unit suite recorded max canonical payloads of 930 bytes (continuation), 61 bytes (wakeup), and 23 bytes (label); the continuation worst case is exact rather than sampled — a child follow-up at the max child prompt stores the prompt twice (`text` + `prompt`), 524,462 bytes, so 1 MiB doubles the proven max. Wakeups carry one future turn's steering text (the same class as a client prompt), hence 64 KiB (~1000x observed); labels are short human tags, hence 1 KiB (44x). Write-time invariant: every durable row satisfies canonical(payload) <= bound, so worst-case claim events measure 1,048,657 bytes (~25% of the 4 MiB ceiling) and 66,456 bytes (~1.6%) — the claim sites needed no change.
- Verification: 18 new boundary tests (reject-over/accept-at both sides per bound, `commit_staged` atomicity, keyed-retry contract); full unit 2010 passed + 1 skipped; integration `test_core_governance` + `test_wakeup_facts` + `test_cron_plugin` 41 passed; `mise run lint` + `mise run typecheck` green.
- Limits: `complete_background_action` failed-settle error text and the background-claim identity rewrite are UPDATE-only (no events, no new rows) and stay uncapped — exception-message class, optional follow-up. Queued follow-ups carrying past ~500 KiB of inline images are now refused visibly by the continuation bound (idle sends still take the 4 MiB event path); reference-backed follow-up images would be the structural fix. (Closed by 'Reference-backed queued follow-up images' above.)

### Long-paste folding in the TUI composer
- Multi-line pastes taller than the visible input height now collapse into single-row badges instead of pushing the composer out of its region: pure `_PasteBlock` span model (exact true-text offsets plus collapsed flag), single-row badge derived from the block's exact text, viewport-derived fold trigger (no new PASTE_MAX), and bidirectional display/true cursor mapping (inside a badge the cursor snaps to an edge). Submit/copy/edit/delete always operate on exact original bytes (alt+e expand, alt+c copy block, alt+x delete block); drafts, cursor, and the queued-follow-up/original distinction are preserved.
- `terminal_app.py` now honors real ingress limits: oversize pre-check on enter against `MAX_PROMPT_CHARS`/`MAX_PROMPT_BYTES` (over-limit drafts are kept with an explicit status line, nothing sent), and `ComposerAction.COPY` wired through `copy_to_clipboard` (OSC52 caps) with explicit failure/over-limit statuses.
- Verification: new `tests/unit/tui/test_paste_folding.py` 18 passed (block model, badge, viewport fold, cursor mapping, exact-byte submit/copy/edit/delete, oversize pre-check, COPY wiring); `tests/unit/tui/` 152 passed + 1 skipped; full unit 2010 passed + 1 skipped; `mise run lint` + `mise run typecheck` green.
- Limits: unit-only proof, no PTY or physical-terminal verification.

### Committed-event size guard in `commit_staged`
- `SqliteStore.commit_staged` now refuses any staged event whose canonical payload exceeds `MAX_COMMITTED_EVENT_BYTES = 4 MiB` with a visible `StoreConflict` naming the bound and the offending size; the whole commit rolls back (no partial events or checkpoint), never a silent drop or truncate. `commit` inherits the guard through delegation. Rationale is storage/integrity (append-only rows read back wholesale), not UX; no new config knobs, storage layer only.
- The bound is measurement-driven, not from thin air: throwaway instrumentation over the full unit suite recorded a max canonical payload of 204,835 bytes (a synthetic 200 KiB bounds-test prompt; realistic tool projections top out near 52 KiB), so 4 MiB carries ~20x headroom while still catching pathological multi-MB inline rows from producers that bypass the TextPart/TablePart/JsonPart convergence loop (MediaPart/table presentations).
- Verification: new `test_commit_staged_rejects_oversized_event_payload_atomically` + `test_commit_accepts_event_payload_at_bound`; full unit 1974 passed + 1 skipped; integration `test_sdk_facts` 1 + `test_subagents_plugin` 7 + `test_review_plugin` 10 + `test_core_first_boot` 5 (23 passed); `mise run lint` + `mise run typecheck` green.
- Limits: `continuations`/`wakeups` payloads are still uncapped at enqueue/schedule time and are re-embedded verbatim into `CONTINUATION_STARTED`/`WAKEUP_FIRED` claim events, so the multi-MB-row class is not fully closed; the child-birth `label` is likewise uncapped. Different tables and write paths — follow-up work, tracked in the Core TODO. (Closed by 'Write-time bounds on continuation/wakeup payloads and child-birth labels' above.)

### Observer-spawn regression fix: recorded root threaded into fact-observer leases
- Regression from `ba950ed9` ("Add governed budgets and artifact APIs"): `notify_fact` opened observer leases without the run's captured root authorization, so observer-spawned work failed its spawn/background/wakeup guards and surfaced as `core.observer_error` rows.
- Fix threads the recorded root through, never minting a fresh identity: `Core._observer_root_authorization` reads the run's own durable root (birth record for child sessions, checkpoint cursor otherwise — the same sources `_capture_root_authorization` uses); `PluginRuntime.notify_fact` accepts `root_action_id`/`initial_root_budget` and forwards them to `_open_lease`. Legacy rows without a recorded root stay rootless and the services-side guards fail closed; those guards are untouched.
- Verification: `tests/integration/test_sdk_facts.py::test_live_history_and_restart_preserve_original_declaration_and_observations` now passes with a new no-`core.observer_error` lock assertion; full unit 1974 passed + 1 skipped; `mise run lint` + `mise run typecheck` green.
- Limits: the child-session (birth-record) branch composition is untested end-to-end; it fails closed by construction (invalid/missing roots return `(None, None)`), and coverage is the root-session path through the facts integration node.

### TUI semantic diff result cards
- The generic success card now consumes single-file edit semantics: `_render_diff_body` dispatches on the declared body shape only (`path`/`diff`/`additions`/`deletions` with strict types, bool-safe) — no tool-name guessing, no plugin imports — and renders `Diff: <file> (+A -D)` plus hunk lines styled through the `DiffViewData` slots (`diff_added`/`diff_removed`/`accent`/`diff_context`), with terminal control sequences escaped. Width reuses the existing `render_lines` viewport derivation; no new bounds.
- Success path only: failures and partial shapes keep output-only rendering. Complete structured data stays on the existing `result_reference`/artifact entries (`Artifacts: Ctrl+O / /tui output`); no second full-text copy. Tables/JSON/media keep the existing TSV/preview + URI + `artifact_sources` presentation, now locked by tests.
- Verification: new `tests/unit/tui/test_diff_cards.py` 12 passed (stats+hunks, output/artifact ordering, failure/partial fallback, escaping, tool-name independence, 50-hunk preservation with resource identity, table/JSON hierarchy and references, media CLI fallback, transcript-harness flow); `tests/unit/tui/` 134 passed + 1 skipped; full unit 1972 passed + 1 skipped; `mise run lint` + `mise run typecheck` (ty 0.0.104) green.
- Limits: multi-file bodies (`apply_workspace_edit`/ast_grep file lists) and stat-less single diffs still render output-only; single-file-with-stats only, per the `edit_tool` focus.

### ty typechecker upgrade (0.0.81 → 0.0.104)
- Dev pin `ty>=0.0.33` → `ty>=0.0.104` in `pyproject.toml`; lockfile resolved to ty 0.0.104 (latest release, 2026-11-13; PyPI registry URLs verified). Invocation unchanged: `uv run ty check src` via `mise run typecheck` and the pre-commit `ty` hook.
- The upgrade surfaced exactly 7 new warnings (0 errors), all dispositioned as correct, typing-only fixes: 5× deprecated `@contextmanager` + `-> Iterator[X]` overload → `-> Generator[X]` (`bootstrap.py` 2, `core/engine.py` 3, imports swapped — `Iterator` had no other uses in either file); 2× `unresolved-attribute` → `missing-attribute` in `ty: ignore` comments (`plugins/web/web_fetch.py`). No behavior change, no new suppressions, no `Any`-erosion.
- Verification: pre-upgrade baseline green; post-upgrade `ty check src` + `ruff check` + `ruff format --check` green; `tests/unit/sdk` + `tests/unit/core` + web-fetch/bundled-sources selector 431 passed; full unit 1972 passed + 1 skipped. `tests/integration/test_sdk_facts.py::test_live_history_and_restart_preserve_original_declaration_and_observations` fails identically at pristine HEAD (`c6b20c2e`, `assert 0 == 1`) — pre-existing, unrelated to either stream.

### Composite ordered tool content with bounded declarative views
- `ToolOutput` gains `CompositeOutput`: ordered `TextPart`/`MediaPart`/`TablePart`/`JsonPart` with `composite_ordered_text` for the model page; `ResourcePage` accepts composite output too. `views.py` gains pure-data `TableViewData`/`JsonViewData`/`MediaViewData` (previews bounded by `MAX_VIEW_DATA_BYTES`, no renderer); codec wire round-trips parts on a `kind` discriminator while legacy payloads stay byte-identical; transport registers the new views and the generated `api.d.ts` is regenerated.
- Core projection renders parts in order to `text` with `parts`/`output_uris` complete-data identities and omits the body exactly like `TextOutput`; the commit path converges oversized parts through kernel-spilled references instead of dropping data; history and compaction render the same ordered text. `read` widens `_ReadOutcome` to `ToolOutput`; composite URI reads grant no coverage.
- MCP pilots the union: mixed text/image/audio/resource/structured content becomes ordered parts (full result JSON plus structured JSON spilled to artifacts with bounded previews); projection failures surface as explicit part text — the single-small-image attachment special case is removed, never a silent fallback.
- OpenAI decision: tool-result images are retained as native tool messages; because the Chat Completions tool role cannot carry images, one labelled user feedback message follows the tool batch with deduplicated images. Assistant tool-call turns are retained rather than dropped. The e2e artifact scene asserts the PNG scene now completes instead of asserting refusal.
- Clients render parts in order with complete-data entries: TUI result blocks plus the artifact viewer; Web `ToolResultCard` parts blocks with new `TableView`/`JsonView`/`MediaView` and shared `toolOutput` parsing.
- The three `tests/integration/test_subagents_plugin.py` failures are fixed test-side: the two stale first-line body parses now read the transcript projection plus the complete body from its `result_uri` artifact, asserting the same spawn/scope facts.
- Verification: new 29 passed (`test_composite_output` 9, `test_composite_projection` 7, `test_composite_views` 13); `test_mcp_tool` 18 + `test_media_projection` 22; frontend composite 22 (full vitest 85); full unit 1960 passed + 1 skipped; subagents integration 7; e2e artifact scene 1 passed/14.2s; `mise run lint` + `typecheck` + `frontend:api:check` green.
- Limits: committed events now carry a `commit_staged` size guard (see 'Committed-event size guard in `commit_staged`' above); the `schema.sql` CHECK itself remains validity-only, and continuation/wakeup payloads re-embedded at claim time are now write-time bounded (see 'Write-time bounds on continuation/wakeup payloads and child-birth labels' above). OpenAI image-carrying tool results use the labelled user-feedback path after the retained tool batch, even for models outside the configured list.

### Declared child output schemas with structured delivery
- `spawn_child` accepts an optional `result_schema` (JSON Schema for one JSON object), validated before any spawn; the core carries the canonical schema on the birth record and spawn payload and appends one fixed delivery instruction to the child prompt. No product `yield` builtin, no fixed reminder/retry counts, no accepted-yield marker on `CHILD_FINISHED`.
- `StructuredChildResult` (`data`/`parse_error`/`unavailable`) is built consumer-side only by `validate_child_text`: `task`/`task_batch` surface validated data plus parse causes on the result's first-line JSON, workflows read the same contract through `agent_structured` and settled-node validation. `ChildOutcome` gains no structured fields; cancelled/budget/failed outcomes carry no structured keys while partial results stay readable.
- Schema mismatch refuses keyed retries in both directions; undeclared spec hashes match the legacy eight fields. Declared schemas join the workflow effective-input fingerprint, so a changed contract never reuses another contract's settled result.
- Verification: 43 passed across 5 new files (`test_child_schema` 11, `test_child_structured` 6, `test_task_structured` 13, `test_workflows_structured` 12, `test_child_structured_e2e` 1); 4 `test_subagents_plugin.py` assertions migrated to first-line structured JSON; phase-1 selector 260 passed; `mise run lint` + `mise run typecheck` green.
- Limits: validation never gates the commit path — an invalid child result is reported invalid at read time, never silently successful and never lost work. The three `tests/integration/test_subagents_plugin.py` failures (`test_parent_spawns_a_real_child_and_receives_its_output` KeyError 'operation'; `test_profile_child_inherits_parent_scope_or_uses_explicit_narrowing[None]` and `[scope1]` KeyError 'subagent_type') are fixed by the test-side migration to the projection contract — see 'Composite ordered tool content with bounded declarative views' above.

### Behavioral find: prescreen, judge, validate
- New `find` tool (`READ`): a natural-language behavior description plus optional path scope returns ranked locations with path, real line range, evidence excerpt, why-matched rationale, coverage, and cost. Bounded lexical prescreen (one shared-`grep` call per keyword, total matches capped at grep's own `MAX_MATCHES`), then exactly one structured judge call over prescreened candidates only, then line validation plus evidence excerpts through the shared `read` tool. Every line is checked against a real file read; verdict path/line/rationale violations are rejected visibly in `coverage.rejected`.
- Strictly distinct typed statuses: `ok`/`no_hit`/`partial` arrive as tool success (`ok` never ships empty; `partial` covers any truncation while keeping verified hits); `timeout`/`judge_unavailable`/`judge_error` arrive as typed tool failures with the same body plus diagnostics. Literal queries keep working with zero model calls (`mode: "literal"`, plus auto-mode grep fallback).
- Verification: `tests/unit/plugins/test_find_plugin.py` 17 passed, including read-verified evidence, hallucinated-line rejection, per-branch status tests, and a real-Core loopback judge round-trip.
- Limits: judge-prompt snippet caps (12 matches/file, 500 chars/line) are signaled per file in `coverage.snippet_cuts`, not silent. No vector DB, no daemon index, no background threads; model access only through `model_query_structured` with an explicit per-call budget. Symbol navigation stays with LSP.

### Structured tool-result contracts and model queries
- `ToolDefinition.output_schema` declares a tool's success-body JSON Schema contract (`None` = undeclared/unknown); catalog admission validates the schema and refuses invalid contracts. `sdk/result_schema.py` (`resolve_output_schema`/`validate_tool_body`/`try_validate_tool_body`) lets unrelated consumers validate a peer's decoded body with no peer imports, second JSON body, or parallel registry. `shell_exec` pilots the first declared schema across every capture branch.
- Definitions without a contract encode byte-identically to before; legacy payloads without the key decode to undeclared; declared schemas round-trip.
- `PluginServices.model_query_structured` runs a tool-free side turn through the same governed dispatch/abort/usage/tool-calls path as `model_query` (shared `_model_query_turn`), parsing the reply against a caller-supplied result schema. `StructuredModelResult` keeps the verbatim `raw_text` with exactly one of validated `data` or `parse_error` (`invalid_json`/`schema_violation`); cancellation, budget exhaustion, and provider errors propagate as exceptions, never as data.
- Verification: 29 passed across 4 new files (`tests/unit/sdk/test_result_schema.py` 8, `tests/unit/sdk/test_tool_definition_codec.py` 4, `tests/unit/core/test_model_query_structured.py` 7, `tests/unit/plugins/test_shell_exec_schema.py` 10); narrow refresh `tests/unit/sdk` + structured file 45 passed; full phase-1 selector 251 passed; `mise run lint` + `mise run typecheck` green.
- Limits: validation is consumer-side only — nothing on the commit path gates a producer result, so a producer schema bug surfaces at validation time, never as lost work. No fence-stripping or reply repair: fenced/verbose provider JSON yields `invalid_json` with the full verbatim reply kept in `raw_text`.

### Non-root delegation policy cleanup
- Removed the dead `DELEGATION_SPAWN_BUDGET=4` declaration and its engine re-export: a repo-wide search found zero production consumers (enforcement is `ExecutionConfig.max_root_children`). Delegation tests now pin the true quota owner. No behavior change.
- Verified the `CHILD_INLINE_OUTPUT_BYTES` (32 KiB) definition comment already states the true rationale (inline representation policy: artifact identity + bounded preview); no stale "1 MiB stdio frame" justification remains in code. Threshold untouched.
- Verification: `test_delegation.py` + `test_background_actions.py` + `test_spawn_budget_exhaustion_fails_visibly` 21 passed; `test_collaboration.py` 32 passed.

### Known-red baseline burn-down
- Product fixes: unknown child births read as absent instead of raising `KeyError` (`_birth_record` guard); reserved-child claims report `cancelled` through the claim-event fallback; `enqueue_continuation` stamps the lease's captured root action identity so plugin-staged rows drain. Legacy rows without a captured root stay undrainable and fail visibly — no migration, no backfill, no fabricated grant.
- Stale-test updates: result/process envelope unwraps (16 across artifacts, background processes, and process lease); session reads driven with real `root_action_budget` values; oversized child-history pages and shell stdout read through their artifact references; refreshed TUI terminal stub and stream session ids; agent surface expects the `wait` tool; media tests assert the small-result reference contract.
- Verification: full suite green — `python -m pytest tests/unit tests/integration/test_review_plugin.py -q -p no:cacheprovider --tb=no -rf` → 1850 passed, 1 skipped, 0 failed. The `test_p2a_durable_continuation_executes_real_governed_run_and_recovers` spec passes unmodified. The retired 33-ID baseline list lived in docs/testing.md.

### Explicit budgets and immutable result recovery (BREAKING)
- Fresh runs no longer receive an implicit 32-provider-turn cutoff. Optional `max_steps` remains a provider-turn cap; a separate finite `root_action_budget` is an operator grant shared by captured descendant/follow-up work and durable across restart. Resume extensions are explicit, idempotently keyed grants. Only committed `user_stop`/`owner_cancel` child stops map to `cancelled`; budget, shutdown, error, and unknown stops remain interrupted.
- Legacy pending schema-v6 work without a captured root authorization (child births, checkpoints, queued rows, or wakeups) is refused visibly; no migration, inferred grant, or fresh root is fabricated.
- `shell_exec` stdout/stderr now use typed artifact references even for an empty captured stream; the former inline-string/alias contract is removed. The reference preserves captured text, not byte-identical raw subprocess data.
- Core persists complete canonical tool results before omitting machine bodies. `TextOutput.text` is the selected model page; redundant structured bodies remain available through the canonical `result_reference`. Structured-only `EmptyOutput` bodies stay inline, while explicit textual artifact references (including JSON/XML) use bounded paging. Shell/web captured text and file/raster originals retain typed artifact identities.
- Core and local/authenticated RPC clients expose strict byte-offset artifact pages (base64 on the wire, bytes in Python). This does not claim raw binary fidelity for shell subprocess capture or adaptive per-dispatch model-window sizing; those exact SDK gaps remain documented in the Core/SDK TODOs. Viewer and live-progress work is tracked separately from this Core/API foundation.
- Verification recorded in the Core/SDK TODOs: uncapped real CLI drain beyond 32 dispatches, explicit/shared/restart budgets including independent children, valid decoded PNGs through real Core/native provider SDK routes, full >4 MiB captured-text readback, canonical result reopen, selected-file coverage/read→edit, and JSON web content in the real Core/provider projection (targeted proof: 2 passed in 5.56s). No blanket “all MAX” or all-plugin-audit claim.

### Typed child budget outcomes
- Optional `ChildOutcome.budget_exhaustion` carries committed dimension/source/counters through child joins. Recoverable budget pauses are read from the exact run's `RUN_INTERRUPTED` event, remain `interrupted`, and publish no terminal `CHILD_FINISHED`; the observed public budget-stop resume starts a distinct run id, whose later terminal fact does not inherit the old pause's budget data or current root counters.
- `task`/`task_batch`, review, and workflow consumers preserve the typed state; workflows park the node as `interrupted`, not completed or cancelled. Read-only child snapshots remain separate and do not consume notices.
- Focused verification: the Core exact-stop/reopen/resume selector passed (1 passed, 7.60s) after anchoring the terminal fact to the public resumed run id; review, workflow, and real-Core task-output selectors passed in the preceding narrow batch (3 passed; its sole failure was the superseded same-run assertion).

### First-settled child waits and batch result delivery
- `PluginServices.wait_children(child_session_ids)` now waits on the existing Core condition/event cursors for the first durable result of selected owned children, draining older undelivered runs before binding outstanding reservations/current runs. It preserves exact `(child, run)` identities even when a newer run is active; descendant current/pending status is separate.
- The Subagents plugin exposes no-argument `wait` over its parent-owned child IDs. `task_batch.output` checks reportable current-run outcomes without blocking, otherwise waits first-settled; both surfaces return actual result/output references plus separate pending states. Long/inline pages continue through the immutable output URI and byte cursor. `notify_on_completion=False` does not hide a durable result.
- The shared artifact pager depends only on `read_artifact`, so resource readers and ordinary plugin tools share the same UTF-8-safe cursor path without widening either service contract.
- Exact source-stream event receipts and pending-notice cancellation commit atomically with a valid tool result. Read-only snapshots do not consume. A callback-returned valid `ToolFailure` (`status="error"`) commits explicitly staged delivery; thrown exceptions, invalid results, abort, revocation, or shutdown discard it. User steering interrupts without consuming a racing result; approval parking is never success or autoapproval.
- Verification: fresh-process real-Core proof exited 0 with three gated children, 52,000 exact UTF-8 output bytes, visible immutable URI/page/read/reread, no duplicate result, and empty reopen state. Focused Core tests passed for parent/child ledger races, reservation binding, failed-child delivery, approval resume, steering, cancellation, shutdown, foreign-owner refusal, and exact pause receipts. `tests/unit/plugins/test_subagents_plugin.py`: 68 passed.
- Limits: this is not a generic peer/process wait or a full job manager; top-level `task_batch` shared context and accepted-yield semantics remain open. Single-current-run `join_child` polling is fixed by the 'Event-driven single-run child join' subsection below; producer `output_error`/`history_error` exposure is recorded in the following subsection.

### Typed child output/history capture errors
- `ChildOutcome` gains optional `output_error`/`history_error`: the exact run's verbatim committed capture cause, or `None` for no committed failure (including historical facts). `output_preview` is now emitted independently of `output_sha256`, so preview-only outcomes survive joins and waits; completion notices carry the same cause hints.
- Review derives its data from the outcome, pages long output through the shared artifact pager with exact run + immutable `artifact://` URI, and fails visibly while keeping status `completed` when full capture is unavailable. `task`/`task_batch`/`wait` propagate both causes without inventing URIs or relabeling the run; `agent://` shows only the publication run's own errors; workflow nodes persist preview-only facts and persist terminal state before raising failure.
- Verification: `tests/unit/core/test_child_capture_errors.py` 6 passed; `tests/unit/plugins/test_review_plugin.py` 49 passed; `tests/unit/plugins/test_subagents_plugin.py` 71 passed; `tests/integration/test_review_plugin.py` 10 passed, including real-Core long-review full-byte reassembly and old-URI immutability across a follow-up.
- Limits: `ChildSessionSnapshot` still pairs only the latest eligible publication with current status; a current run's capture failure has no snapshot representation and is never attached to a prior publication. Single-run `join_child` polling is fixed by the 'Event-driven single-run child join' subsection below. The three failures formerly listed here are fixed (park expectation corrected; notice root stamped — see below).

### Child-completion notice root identity
- Terminal publication stamps each notice continuation with the birth-captured chain-shared root (`_publish_child_terminal` resolves it via `_captured_child_root_id`); rootless notices could never drain, which surfaced as restart-recovery notice-delivery timeouts and `failed` notice statuses.
- Legacy rule: a birth without captured root identity raises `StoreConflict` at resolution, so the fact publishes with notify off and no `notice_id` while the wake-up is suppressed for that publication only; the result stays readable via join/wait. No migration, no fresh budget, no retry.
- Verification: 184 passed across `tests/unit/core/test_collaboration.py` (30), `tests/unit/core/test_child_capture_errors.py` (6), `tests/unit/plugins/test_workflows_nodes.py` (18), `tests/unit/plugins/test_review_plugin.py` (49), `tests/unit/plugins/test_subagents_plugin.py` (71), `tests/integration/test_review_plugin.py` (10).

### Event-driven single-run child join
- Single-current-run `Core.join_child` no longer polls: it waits on the existing child condition with generation discipline (a notify landing before the wait is never slept through) plus a parent-fact cursor (past the first scan, only new parent events trigger a rescan), sleeping until a state notify or the deadline instead of `Condition.wait(min(remaining, 0.2))`.
- Same observable semantics: identical return shapes at identical decision points; timeout still returns the live running/waiting outcome, never an error; waiting still returns immediately; terminal-without-fact still waits (deadline reports running, not completed/output=None); current-run-only answers; close/revision still unchecked mid-wait.
- New wake sites preserve promptness where the old poll quantum used to discover silent transitions: `drain_continuations` notifies when the drained session is a child (parked follow-up runs commit no fact), reserved-child claims notify, and `cancel_child` re-notifies after its follow-up sweep.
- Verification: `tests/unit/core/test_collaboration.py` 32 passed (incl. 2 new: gated child completing mid-timeout returns promptly with generous upper bound; 3s-timeout expiry returns live running then completes after release); `tests/unit/core/test_child_capture_errors.py` 6 passed; join consumers `tests/unit/plugins/test_workflows_nodes.py` + `tests/unit/plugins/test_subagents_plugin.py` 89 passed combined.

### Adaptive per-dispatch projection headroom
- Tool-text projection is now adaptive per dispatch: engine `_messages` renders at the `TOOL_OUTPUT_BYTES` ceiling, measures, and re-projects within the allocated budget; per-tool floor fallback keeps the ceiling render and counts `ineffective_tools`; the intent records `projection_allocation` and `RequestWindow` measures the final messages including images. Complete-resource identities survive shrinking; dispatch is never refused.
- The `coverage.py` allocator derives `effective_input_limit_tokens` and `measured_tokens_per_character` from committed same-model zero-image dispatch history (reopen-safe pairing) and shrink-only `allocate_tool_text_budget` under the ceiling. Limits come from the new neutral `ModelContextLimits` DTO + `ModelLimitsProvider` probe (openai/anthropic/google adapters + routing + `RegisteredProvider` delegation via `catalog_model_limits`); window image inventory is `None`-poisoned (`None` = unknown, never zero) with a transcript wire mirror. No schema migration, no adapter wire changes, no tokenizer fallback.
- Unknown matrix: unknown limits, unknown usage, or any present/unknown image inventory keeps bytes identical to the fixed ceiling render — never inferred from base64 or JSON byte counts.
- Verification: `tests/unit/core/test_projection_headroom.py` 15 passed (A–G: adaptive shrink with intact URIs + full recovery, unknown-limits/usage byte-identical, images fixed + intact base64, same-model pairing with polluted/legacy skip, floor fallback).
- Limits: even-split unfairness across tools; newest-only measured rate (drifts with model behavior); images force fixed projection; cold sessions without committed same-model zero-image history report unknown. The image-test failures and 33-failure baseline formerly noted here are resolved by the burn-down above.


### Full artifact viewers and live tool progress
- TUI and Web clients page immutable workspace-scoped artifacts without preview-as-full fallback. A real 346,073-byte, 384×300 decoded PNG passed Kitty PTY protocol/reflow/reopen proof; unsupported-terminal explicit open/export used mode 0600 and cleaned its temporary copy. Kitty proof is headless, so physical terminal pixels are not claimed; no Sixel/JPEG/WebP/GIF terminal support is claimed. Authenticated Chromium artifact/image surface: 1 passed/14.1s; Kitty CLI surface group: 6 passed/17.70s.
- A real CLI PTY ran Core with a loopback provider and a socket-gated `shell_exec`: tool identity and independent stdout/stderr markers appeared before gate release; a narrow-viewport draft survived completion; the settled screen showed the provider result and artifact summary. Durable history contained exactly one tool intent and one completion; `Core.read_artifact` returned the exact full stdout/stderr bytes, and the draft did not create an extra provider request. The temporary smoke script was removed.

### Governed background tool waits
- Background actions can now await their own staged `ToolInvocationReceipt` through `BackgroundContext.wait_tool` after the short callback lease returns. The exact owner/action/request/session/revision identity gates a typed `ToolAwaitResult`; completed calls return the actual canonical-hydrated `ToolResult`, while never-executed or lost requests carry no invented result.
- Ordinary dispatch, captured origin visibility/stance/root authorization, current narrowing, schema and approval gates remain authoritative. Approval waits release the session lock; queued same-action requests are notified after earlier approvals settle. Active leased callbacks are refused rather than allowed to self-deadlock. Stale or legacy missing authority fails visibly. Close and safe-boundary retirement wake affected waits; public activation remains refused while its session/claimed-work blockers are present. Exact action cancellation and lost-driver recovery disarm only the bound request/action and never replay a completed mutation.
- The SDK still has no foreground-suspend API for ordinary callbacks, and full `eval`/remote-resource product work remains P1; typed child budget propagation is recorded above.
- Verification: `uv run pytest -q tests/unit/core/test_background_tool_wait.py` — 12 passed in 44.88s, including a real external SDK read→branch→edit with a >65,536-byte canonical result and a genuinely killed subprocess with no pending-edit replay. Existing nested approval/native pairing compatibility: 9 passed in 21.08s.

### Effectiveness plugin removed (BREAKING)
- The bundled plugin and `/effectiveness` command are removed. Before upgrading from a build that bundled it, set `plugins.effectiveness.enabled` to `false` and run `/core reload` while still on the old build; restart restores the recorded revision, and no ledger/config conversion is performed.

### Subagent monitor (TUI Alt+A + web action)
- Hidden live view over the bound session's descendant subtree: searchable roster with stable selection and viewport, scrollable detail with Back/Refresh/Cancel actions, and explicit subtree cancellation through the durable confirmation gate. Browsing and refresh are read-only `command.input` polls only while the view is open; duplicate chords bind nobody with a visible conflict; disabled delegation removes the binding and drops open views without retry.
- Proven on real PTY (80x24, 40x18, embedded and remote) and real Chromium against served cores with loopback providers: gated live child/grandchild/sibling plus running root, deny preserving work, allow settling `interrupted`/`owner_cancel` with requested wording, draft/caret restoration, and reload/disabled invalidation.
- Cancellation is run-bound through active signals, parked commits, and queued-work disarming. Old SDK invocations cannot register late child work after cancellation returns; completion notices do not automatically revive interrupted parents. Later explicit work remains legal.

### Model-only compaction (BREAKING)
- The deterministic rendering path is deleted: every projection's replacement is the model's summary text, and a failed, blank, or unshrinkable summary fails loudly instead of falling back. The `summary_enabled` config key is removed (strict parsers refuse it); old stored `deterministic` rows still validate but nothing writes that kind again. (Superseded: current state v2 refuses `deterministic`; see the Unreleased compaction entry.) `CompactionConfig` parsing is now pydantic (`strict=True`, `extra="forbid"`).

### Extensible resource readers (BREAKING)
- The `tool://`, `artifact://`, `transcript://` renderers moved out of `read_tool.py` into shared capability modules registered by the files plugin (`capabilities/files/resource_readers.py`, sharing one bounded stored-artifact pager in `capabilities/resource_pages.py`); `read` imports no reader and holds no scheme table. Admission rejects duplicate schemes naming both owners; disabling a provider removes its scheme with no fallback.
- Error taxonomy: unregistered scheme raises `ResourceUnavailable` (`read` maps it to `unsupported resource URI` — wording preserved); provider `None` is unknown-resource; malformed pages raise `ResourceContractError`; handler bugs and backend failures (including handler-raised `QueryUnavailable`) propagate visibly. `read_artifact` raises `FileNotFoundError` only for genuinely absent digests; permission/storage failures propagate.
- `ResourceReaderServices` exposes caller-scoped child snapshots and owner/session-scoped process status/log reads without general `PluginServices`; process projections bypass service-read cancellation/effect staging.
- Exec's `proc://` projection exposes caller-visible process status/output without private spool paths or process controls; a resource read does not bind cancellation or stage effects. Disabled providers remove their schemes without fallback.
- `agent://<child_session_id>` is registered by `subagents`, is emitted separately from `transcript://` in task receipts, and reads only visible descendants without joining or acknowledging notices. Current status/run and latest eligible published run stay distinct; failed/interrupted/cancelled/empty/preview-only follow-ups preserve the prior completed nonempty result.
- Child output, including previously inline publications, uses the shared immutable artifact pager. Core materializes inline committed bytes as a deduplicated `artifact://` resource on snapshot read without rewriting `CHILD_FINISHED` or changing join output. Normal line/UTF-8 byte selectors continue through the artifact URI. `agent://` has no JSON subpath/query cursor; VoidCode still lacks an OMP accepted-yield marker. Reference comparison: [OMP v18.20.2 source commit `7c49c11aa5bbaf3f418406583096168ad5b8c6dc`](https://github.com/can1357/oh-my-pi/tree/7c49c11aa5bbaf3f418406583096168ad5b8c6dc).

### `web_fetch` page snapshots and `web://` reader
- New `web_fetch` tool (`READ` + `NETWORK`, never replayed): fetches a credentialless http(s) URL (static HTML only, 5 redirects, 5 MiB cap, bounded Markdown preview) and spills the full rendered bytes to an artifact, returning a `web://<sha256>` snapshot URI plus the canonical `artifact://` link for recovery.
- New `web://` resource reader owned by the web plugin: `read` pages fetched snapshots like any stored artifact through the shared pager, with no files-plugin dependency and no network at read time. Disabling `web` removes only the alias; the canonical artifact read still works.

### Configurable Unicode TUI banner
- Empty sessions show a centered, gradient-colored V built from Unicode blocks. Replayed sessions remain quiet; settled scrollback is not rewritten.
- `tui.banner.text` and `tui.banner.colors` customize the artwork and its local palette; `tui.banner: null` disables it. Relative spacing, blank lines, narrow terminals, and `NO_COLOR` retain Unicode without restoring a theme system.

### Environment-discovered provider catalogs
- Built-in providers are discovered from their declared credential environment variables, including OpenRouter and DeepSeek, without requiring a `providers` entry or vendor `base_url`. Explicit configuration wins; disabled/replaced provider plugins do not gain hidden capabilities.
- Credentials and provider identities are resolved at live admission and stored privately. Restart, replay, and generation adoption keep the recorded values; `/core reload` explicitly picks up changed environment credentials.
- `/model openrouter` reads the configured `/models` endpoint through the existing SDK client when no shipped catalog exists. Listing makes no inference request or retry; errors stay visible and credentials stay out of public output.

### Space-separated slash subcommands (BREAKING)
- TUI and web use `/core reload`, `/goal set`, `/skills show`, and `/workflow status`; dotted slash input is no longer accepted. Completion, help, and command labels use the same catalog-derived spelling.
- The longest registered path wins and argument text keeps its dots and whitespace. Machine command IDs, RPC/CLI invocation names, captured revisions, and decision gates are unchanged.

### Minimal TUI transcript and automatic slash completion
- User prompts render verbatim without role badges; system context and internal
  scheduling metadata stay out of the chat view without changing stored history
  or provider context. Thinking and tool output stay compact, without Pi-style
  cards or an added renderer framework.
- Errors retain their reason once; deliberate cancellation is distinct from
  provider failure and limit interruption. Routine success/status labels are
  omitted, while decision gates and terminal stream failures stay visible.
- Typing `/` opens live catalog suggestions; editing filters them, arrows select,
  Tab/Enter completes, and Esc closes without cancelling. Exact selected commands
  submit with one Enter; argument entry and multiline input are left alone.

### Glyph-only tool icons (BREAKING)
- Tool icons are one Unicode glyph (`Icon(glyph)`); the ASCII `fallback` field, TUI `--icons` flag, `tui.icons` config key, and web `iconStyle` prop / `?icons=ascii` param are removed with no aliases. Strict ingress rejects the old shapes; clients render the recorded glyph (`None` = generic mark).
- The TUI is Unicode-only chrome: rounded box borders, a Unicode prompt, and a Braille working spinner (proven under a real PTY).

### WebSocket JSON-RPC transport (BREAKING)
- Remote business communication now uses JSON-RPC 2.0 on `/api/rpc` with subprotocol `voidcode.rpc.v1`; business HTTP routes and SSE are removed. HTTP remains for static assets, health, and the generated contract document.
- Remote TUI and web clients multiplex calls and event subscriptions. Per-session replay uses applied sequence cursors, acknowledgements, bounded event credit, and bounded output queues. Local TUI retains direct `SessionClient` calls.
- Disconnect does not cancel running work. Lost mutation responses are reported as unknown outcomes and never resent automatically; explicit cancellation remains available during long calls. Revision-bound commands and both durable decision gates retain their semantics.
- The schema generator derives DTOs plus typed method/notification mappings from one backend registry. RPC, cross-client conformance, and browser reconnect tests cover the cutover.

### Scripted workflows plugin
- New bundled `workflows` plugin: explicitly configured trusted `.py` scripts (`plugins.workflows.config.workflows: {name: path}`) run `async def run(ctx, task)` over core-owned children via `ctx.agent(...)`. Source is snapshotted at start and the recorded bytes execute once after a digest check; changed sources refuse resume before executing anything.
- One model tool (`workflow_run`, governed `EXECUTE+SPAWN+SESSION`, never replayed), five commands (`workflow.run/status/pause/resume/cancel` with shared `/workflow.*` client syntax), and two generic views. Terminal runs optionally hand their bounded summary back to the originating session as a durable follow-up turn; failures fail both the run and the background action so `invoke --wait-background` exits nonzero.
- CLI `invoke`/`confirm` gain `--wait-background` (`--wait-timeout` seconds): after the command commits, the same process waits for the receipt's background action (or the session's active ones) and reports settled states in the result JSON. Timeouts, stale claims, and failures are never green.
- `policy.max_root_children` (1..64, default 4) is the single governed child-session quota per chain root, replacing the fixed internal budget. Runnable reference: `examples/workflows/`.
- Restored the pending command-confirmation gate in generation adoption: a pending confirmation blocks `adopt_generation` until it is decided.

### Canonical SSE transcript cutover (BREAKING)
- Every SSE event now carries the canonical `transcript` projection (`TranscriptEntryWire | null`): the same discriminated `{kind, body}` the `/transcript` route serves. Untagged-shape adapters, `payload.result` fallbacks, and duplicate JSON decode are deleted on both clients; no compat shims. `transcript: null` means genuine bookkeeping only.
- SSE frames are SDK-owned wire types (`SseFrameWire`: kind-less head + `event`/`error`/`server_restart`), registered in OpenAPI; web consumes the generated union and narrows the head via `'events' in frame`.
- A recognized conversation event that fails projection ends the stream with a terminal `error` frame carrying sequence + event type + exception class only (never raw input/secrets). Both clients surface it once and stop — no applied-cursor advance, no hot reconnect on the corrupt cursor. Web tool rows show a one-line cue for unconfirmed stops / unknown side effects.

### Single `/status` owned by the core (BREAKING)
- Core `/status` is the one session-status entry: it keeps every existing `show` key and adds `event_counts` (one SQL aggregate), `usage`, and `budgets` for all owners. The plugin `session_status` command is deleted with no alias.
- Prune verbose plugin comments (todo/goal/delegation), no behavior change.

### Plugin-owned view colors (ComponentStyle)
- Every view data kind (`notice`, `markdown`, `fields`, `choices`, `confirmation`, `form`, `diff`, `status`) plus `ConfirmationRequest.ui_data` carries an optional `style` object: optional `tone` (`default`/`info`/`success`/`warning`/`error`, default `default`), optional nullable `foreground`/`background` as `#RRGGBB` or one of the 16 ANSI names. SDK ingress rejects unknown tones/colors/keys — no raw CSS/ANSI/markup channel. Unstyled views render the client's built-in default.
- Both clients render the same precedence (explicit colors > non-default tone > `notice.level` > built-in default), scoped to the owning component only; semantic cues (confirmation allow/deny, diff `+`/`-`, focus, error markers) stay fixed. The TUI theme catalog is deleted (no theme command/names/modes); web renders validated colors via one shared converter as a scoped inline style.

### Tool-owned display icons (Icon)
- Tools declare their own identity: `Icon(glyph, fallback)` on `ToolDefinition` (`None` = client generic). Built-in glyphs are ordinary Unicode symbols with explicit ASCII fallbacks (fallback validated printable-ASCII at construction); plugins may use NerdFont PUA glyphs. All 24 bundled tools plus `core_reload` and the tally example declare icons; the MCP proxy declares one generic icon.
- The core snapshots the birth `icon` onto tool intent/result events and `TranscriptTool.icon`; history keeps it across reloads/removals, clients never map names or re-resolve. Modes are explicit (`glyph | ascii`, default glyph): TUI `--icons glyph|ascii`, web `iconStyle` prop / `?icons=ascii`. The TUI tool-name→glyph map is deleted. No font detection: UTF-8 proves bytes, not coverage.

### Transparent sandbox exec backend
- New optional top-level `sandbox` section in `voidcode.json` (`mode`, `network`, `writable_roots`): when present, every registry child (shell, background, user-shell, LSP services) runs under OS-enforced confinement via the native `voidcode-sandbox-helper` (public `mxc-sdk` engine: bubblewrap/Seatbelt/ProcessContainer). Absent section means unconfined host exec, byte-identical to today.
- Confinement is transparent: plugins make zero sandbox changes. `SandboxPolicy` follows the `ExecutionPolicy` neutral pattern; `core/sandbox.py` builds helper argv + explicit env + protected paths; spool-only logs under `state_dir/process-spool/`; no silent degrade (missing backend refuses open loudly).
- Observed true effects: the confined supervisor snapshot-diffs writable roots and reports creates/updates/deletes/moves; `RuntimeServices` stages them onto the lease and the engine merges them into `result.changes` for success AND failure (prefix rule), deduped by `(path, operation, old_path)`, capped at 256 per result. Background reads/cancels stage the cumulative sidecar; services never stage.
- Honest V1 boundary: hooks executor, review git, and MCP stdio stay host-side with zero plugin changes and are never claimed confined. File tools stay host-side and self-report. No reload gate (new spawns use current policy; old jobs keep birth enforcement). `danger-full-access` observations are labeled best-effort. No seccomp filter on the bubblewrap path (namespace+mount isolation only).

### Streaming turns end-to-end (P1)
- The engine prefers `stream_turn` when the selected provider offers it, aggregating text/reasoning/tool deltas into the same turn shape `propose_turn` returns; non-streamable providers keep the `propose_turn` fallback. Single-attempt by contract: no retry once bytes flowed.
- Observational `core.provider_progress` events (dispatch-correlated text fragments) flow through the existing control-event/SSE path ahead of the committed `core.model_turn`.
- SSE follow poll tightened 1.0s -> 0.1s (measured 2026-10-26: commit-to-delivery 0.1-0.9s down to 0.007-0.09s).
- The TUI renders the in-flight token buffer as partial markdown in the live region with a semantic run spinner, settling to committed markdown on `core.model_turn`; the statusline shows spinner + run state.
- Tab completes `/-command` names from the catalog plus `/tui` controls: a single match completes inline, multiple matches open a chrome popup above the composer (Tab cycles, Enter accepts, Esc cancels).
- The statusline is segmented: short session id, run-state with spinner, plus the current notice.
- The spinner advances once per frame while a run is active and stays static when idle, reusing the existing run-active tracking.

### SDK strengthening (BREAKING)
- `voidcode.sdk` now exports the full unified surface (`Plugin`, `StateSchema`, `PluginQuery`/`PluginQueryCaller`, tools, providers, commands, `PluginServices` + value types, views including `ComponentStyle`, hooks/facts, `ToolContext`, codec, `json_values`, `limits`, and history/transcript types). Submodule paths keep working; no circular imports; the SDK direction guard stays green.
- `PluginServices.get_state_schema_version` and `clear_window_projection` are deleted (zero in-repo consumers; test-only references migrated). The orphaned `store.plugin_state_meta` and `store.clear_window_projection` go with them. All other 40 protocol members keep at least one caller in `capabilities/**` or `plugins/**`.
- `QueryContractError` moves from `voidcode.sdk.queries` into `voidcode.sdk.services` beside `QueryUnavailable` and the `query()` transport; `sdk/queries.py` is deleted. The Unavailable-vs-ContractError distinction is documented once on the error: `QueryUnavailable` = no admitted provider (take the optional path), `None` = provider knows no matching resource, `QueryContractError` = malformed answer, a provider bug. Import sites in `workspace_queries`, `read_tool`, and `apply_workspace_edit` are migrated.

### Runtime-owned provider retry (tenacity)
- `PluginRuntime.propose_turn` now retries adapter-approved transient failures in-process: an explicit `retryable is True`, or a `rate_limit` the adapter left undecided. Structured `retry_after` is honored (over-long waits refuse the retry); otherwise a jittered exponential backoff. Bounded at 4 attempts; backoff polls the run's abort signal and raises `cancelled` on it. Each call carries its 1-based `request.attempt`.
- New dependency `tenacity>=9.1.4` (already in the lockfile via `google-genai`).

### Minimal core cutover, outer product layer layout, schema v6 (BREAKING)
- **Minimal core decoupling**: Core now takes neutral `ExecutionConfig` and `ExecutionPolicy` (`approval_mode` and `read_only`), removing `CoreConfig` and product responsibilities. Product configuration schema, `voidcode.json` validation, bundled plugin discovery, and provider credential resolution live in the outer layer (`src/voidcode/config.py` and `src/voidcode/bootstrap.py`).
- **Plugin-only runtime**: `PluginRuntime._register_builtins` and builtin providers are deleted. Core no longer imports `capabilities`; files, execution, and providers are ordinary plugins with zero fallback. A zero-plugin core manages sessions and SQLite persistence only.
- **Outer product layer & CLI cutover**: Outer adapters are organized as `src/voidcode/cli.py`, `src/voidcode/config.py`, `src/voidcode/bootstrap.py`, `src/voidcode/transport/`, and `src/voidcode/tui/`. Entry points `python -m voidcode` and console script `voidcode` point to `voidcode.cli:main`; `voidcode.core.__main__`, `voidcode.core.bootstrap`, and `voidcode.sdk.config` are removed.
- **Storage schema v6**: `chain_step` is removed from checkpoints and engine cursor; `action_budget_remaining` is renamed to `initial_root_budget` preserving seed semantics. Storage schema is bumped to v6; legacy v5 databases are refused read-only with no automatic migration or silent deletion.
- **Removal of `migrated_owners`**: `StateCopyPlan.migrated_owners` and event passthrough are deleted. Plugin state schema mismatches are explicitly rejected.
- **Transport & TUI improvements**: Uvicorn server dynamically binds via `Config.bind_socket()` with bracketed IPv6 URLs; manual socket creation is eliminated. TUI SSE streaming uses `httpx.AsyncClient` with asyncio task cancellation, and `InvokeRequest`/`ConfirmRequest` strictly forbid extra fields.
- **Typed history services**: raw `read_child_events` is deleted; plugins read bounded Markdown pages via `read_child_history` / `read_session_history`. Config parser `hide_input_in_errors` prevents credential echo.
### Web tools: `web_fetch` removed, `web_search` fixed provider order (BREAKING)
- The `web_fetch` tool is gone: there is no bundled page fetcher anymore. Ask the model to search instead, or fetch pages through your own command or script.
- `web_search` tries its search backends in a fixed order (Exa first) and uses the first one with a credential set — one attempt, no silent hop to the next backend on failure. Set any one of the search keys below and search works; with none set it fails with a visible message naming the credentials instead of silently falling back to a weaker engine. The search-engine scraping fallbacks are deleted, so results come from a real search API or the call fails explicitly.
- The `research` and `plan` agent profiles no longer offer `web_fetch`; their web access is `web_search` only. The agents→delegation migration guidance in this file still applies: delete stale `plugins.agents` sections, profile discovery roots are unchanged.

### Plugin deactivation lifecycle, agents→delegation merge, stable compaction fact (BREAKING)
- Every state-owning bundled plugin now declares `prepare_deactivate`: compaction, cron,
  delegation, exec, plan, skills, todo join goal. Disabling a used owner no longer refuses the
  reload: cron schedules park disabled with no armed wakeup, plan mode parks off, todo keeps
  its list with reminder counters zeroed, and compaction/skills/delegation/exec keep their
  history untouched for re-enable. Live work still refuses first through the core's session
  blockers, naming the session, before any transform runs.
- The activation transaction now cancels a dropped owner's pending wakeups and narrows overlay,
  projection, continuation, and budget cleanup to the switching workspace; claimed wakeups keep
  settling through their own run. Budget clearing covers cancelled owners plus still-enabled
  owners the caller explicitly names.
- The `agents` plugin id is removed: its profile registry (`/agents`, `/agents.show`) now ships
  inside `delegation`, which also owns `task`/`task_batch`. Delete stale `plugins.agents`
  sections (they fail closed); profile discovery roots (`.voidcode/agents/`, user agents dir)
  are unchanged. `subagent_type` resolves through the one registry, so workspace custom
  profiles execute via `task`/`task_batch`; unknown ids fail at ingress, and a batch with any
  bad id is refused whole with zero spawns. Builtin read-only stance lives on the profile
  record; custom profiles run writable unless the parent lease is read-only.
- `plugin.compaction.context_compacted` is the stable cumulative compaction fact (one event per
  applied projection); `/effectiveness` counts it plus the legacy `runtime.context_compacted`
  history. Compaction no longer drops `todo` results by tool name: every covered result keeps
  its bounded preview.

### Product rename: kernel → core; formatter hook deleted (BREAKING)
- The runtime package is `src/voidcode/core/` (`Core`, `open_core`, `CoreResult`, `CoreConfig`,
  `create_core_app*`, `python -m voidcode.core`, console script `voidcode.core.__main__:main`); the
  web client is `frontend/src/core/` (`CoreApp`, `CoreClient`, `CoreApiError`, `core.*` i18n keys,
  `core-app` testid) with `e2e/core.spec.ts`; docs and scripts follow (`core-upgrade.md`,
  `feat(core):` scope). The reserved names are `core.reload`/`core_reload`, health reports
  `core_version`, new revision pins record `core_version`, stdout reads
  `core endpoint:`/`core bearer token:`/`core ready:`, and the 503 drain message is `core is
  draining…`. No aliases or compatibility importer: old names are refused visibly, never mapped.
- Deliberately unchanged so sessions survive: `kernel.*` event types, the `kernel`
  `source`/`actor`/`owner` values, `/api/kernel/*` control routes, `kernel-v1/`,
  `kernel-v1.sqlite3`, `kernel-images/`, the schema magic, `launch_protocol`, and old stored
  pins. Children launch through the root facade (`-m voidcode`), so a new supervisor serves
  the elected old image; an old supervisor cannot launch a new image and fails preflight
  visibly — stop it first, restart under the new build, then `upgrade run` (procedure and the
  formatter-config recovery in `docs/contracts/core-upgrade.md`).
- The `formatter` bundled plugin (post-write formatting hook only — never a tool, command, view,
  or state owner) is deleted with its `format_on_write`/`languages` configuration; writes, edits,
  and patches now commit exactly the bytes the tool produced. Run the project's own formatters
  (`mise run format`, Ruff, frontend Prettier) explicitly. A workspace that still configures
  `plugins.formatter` is refused with guidance until the entry is removed or disabled.

### Trusted in-process plugins without manifests, pins, or host RPC (BREAKING)
- A plugin is now a Python package directory whose `__init__.py` exports
  `create_plugin(config) -> Plugin`. `voidcode-plugin.json` is gone, and with
  it the identity generator (`scripts/generate_plugin_identities.py`, the
  `plugins:identities:*` tasks, and the pre-commit hook), `--trust-plugin`,
  `capabilities` grants, hash pinning, artifact copies, and declaration-drift
  checks. Plugins are trusted code equal to the application; there is no
  replacement sandbox or marketplace. No compatibility importer: old pinned
  state is refused with guidance, never silently converted.
- `Plugin` carries the runtime metadata directly: `observed_facts`,
  `pre_tool_match`/`pre_tool_mutating`, `post_tool_match`/`post_tool_mutating`,
  and `state=StateSchema(version, schema)`. `sdk/manifest.py` and the
  `tool_definition`/`command_definition` helpers are deleted;
  `ToolContext.capabilities`, `CommandDefinition.capabilities`, and the codec
  `capabilities` field are gone, as is the `direct_user` command trust
  classification: all commands follow the same effects/read-only rules with no per-command exemption.
- The out-of-process plugin host is gone with the RPC: `core/host.py` and
  the whole `plugin_host` package are deleted, with the host-only wire codecs
  (`encode/decode_context`, provider-error/command/view codecs) and the
  `sdk_protocol` health field. `core/plugins.py:PluginRuntime` loads each
  plugin package in-process under a unique namespace per generation (bytecode
  caches bypassed, so reloads never read stale `.pyc`) and dispatches every
  call by direct synchronous invocation: cancellation is cooperative, and the
  engine error surface is plain `ValueError`/`RuntimeError` instead of
  `HostUnavailable`/`HostTimeout`. `Core.plugin_runtime` replaces
  `Core.host`. There is no generic outer runtime-timeout API
  (`RuntimeToolTimeoutError`, `RuntimeTimeoutAwareTool`,
  `invoke_with_runtime_timeout` are deleted with the retired execution
  backend): a non-cooperative callback that never returns blocks its dispatch
  until the core restarts. Native child-process, provider-IO, MCP/LSP
  request, child-join, and supervisor/drain timeouts keep their real consumers.
- The core injects the resolved providers map into every factory as the
  reserved `config["providers"]` key, which plugin-owned config must never
  use. A restart imports the current source with the recorded configuration;
  a revision is an opaque UUID naming the recorded config/composition, with
  the private snapshot digest remaining for config integrity. A plain start
  against a schema-changed source refuses instead of reinterpreting stored
  state; a dead core's orphan `running` session is interrupted only inside
  the controlled adoption holding the exclusive workspace lease
  (`kernel.run_interrupted` at the last committed boundary, cursor kept, still
  explicitly resumable, never replayed). Kept: lifecycle/cancellation,
  `core.reload`, state migration/deactivation, stale-revision checks, durable
  events, private credentials, and the core-image upgrade path. Runnable
  reference: `examples/tally-counter/` (now a package).

### Agent collaboration: steering, notices, and readable transcripts
- Delegated children are core-owned. `kernel.child_spawned` now persists
  `notify_on_completion`, so a restart rebuilds a queued completion request from durable facts
  instead of a child thread's local argument. `kernel.child_finished` carries the run id, status,
  stop cause, inline-or-spilled output (bounded preview plus `output_sha256`), and the immutable
  history snapshot, exactly once per `(child, run)`.
- `task(operation="send")` adds an attributed follow-up in the same child session (queued behind
  running or parked work, consumed at a committed batch boundary) and `task(operation="history")`
  pages the readable transcript through an `(after_sequence, history_offset)` cursor. Joins are
  run-scoped: a follow-up can never be satisfied by an older terminal fact. Only the direct
  parent may steer, and a read-only parent cannot steer a child that is not durably read-only.
- Completion notices are staged atomically with the child fact and keyed per run.
  `acknowledge_child_completion` stages consumption on the invocation lease, so it commits with
  the tool result that carried the outcome (a crash cannot lose or duplicate the notice). Startup
  recovery republishes a terminal child run whose parent fact a crash never committed, without
  rerunning the child, and delivers its notice.
- `transcript://<child>` and `task(operation="history")` render readable payloads
  (user, assistant with tool calls, tool results, child facts, progress, plugin events) instead of
  a payload-stripped skeleton. Pages are bounded by 40 KiB, split oversized blocks on UTF-8
  boundaries without clipping, and stay under the core's 256 KiB context bound; output pages
  remain reachable through the saved artifact. Contract: `docs/contracts/agent-collaboration.md`.

### Providerless first boot without `voidcode.json`
- A truly fresh state directory (no database, no adopted revision, no legacy file) now opens with
  empty in-memory defaults instead of failing `core configuration is required`: bundled plugins,
  commands, tools, sessions, `/help`, and `/status` work, and no `voidcode.json` is created. The
  human `/status` output reports `model: not configured`; model turns and governed model queries
  fail with one actionable message naming `model.model` as `<provider>/<model>`, the root
  `providers.<provider>.base_url`, and `core.reload` after a valid file is created. Only model
  execution is unavailable; no provider, key, network call, or file is synthesized.
- Every other start remains strict: an existing database (including one with no adopted workspace
  revision), a foreign schema, a legacy `.voidcode.json`, a missing config on reload, a
  trusted-plugin flag without a config, and malformed/unknown/oversized files keep their existing
  refusals. Existing revisions restore from their private snapshot without reading the live file,
  and reload after deleting the config fails without moving the active revision.

### Supervisor control socket: bounded per-user address
- Default startup no longer fails with `socket_bind_failed: ... AF_UNIX path too long` followed by
  the embedded TUI's "supervisor did not report its endpoint": the old default control path,
  `~/.local/state/voidcode/kernel-v1/<workspace-sha256>/supervisor.sock`, exceeds the fixed
  `sun_path` limit. The socket now lives at
  `/tmp/voidcode-<uid>/<sha256(canonical state dir)>.sock` in a private `0700` per-user runtime
  directory (socket `0600`), so a supervisor and a separate CLI process derive the same bounded
  address without stored metadata; live-owner refusal, stale-socket replacement, same-OS-user
  permissions, and shutdown unlink are unchanged. The durable state path and workspace identity
  are neither shortened nor moved.
- Platforms without POSIX ownership/mode semantics refuse to host the supervisor
  (`control_socket_unsupported`) instead of using a weaker, unbounded fallback.

### TUI quit closes its owned event stream
- Quitting the TUI no longer leaves an idle follow connection open while the embedded supervisor
  stops the core child, which made the server wait out its graceful-shutdown timeout and log a
  cancelled ASGI task. The TUI owns a cancellable handle to its SSE response, duplicates the
  response's public file descriptor, and shuts that connection down before joining the stream
  worker and before the embedded supervisor is stopped. Remote mode closes the same connection and
  leaves its server serving. Idle streams still need no heartbeat, timeout, or reconnect change,
  so an older core image without heartbeats keeps working.

### Bare `voidcode` entry and user-facing help
- `voidcode` and `python -m voidcode.core` with no command open the inline TUI; the `tui`
  subcommand is removed (no alias), while `serve`, `run`, `resume`, `show`, `preflight`,
  `upgrade`, and the client commands keep their grammar. Root client flags (`--server`, `--token`,
  `--session-id`) work on the bare entry, durable root options are accepted before or after a
  command, and bare-only flags combined with a command fail visibly.
- Root help groups client and workspace options and orders the commands by use; each subcommand
  explains its own scope and arguments, with copyable examples on the commands that need them, and
  the supervisor's internal `serve` flags stay hidden. Help exits 0 without reading config, state,
  or a host.

### TUI quiet startup: no automatic views, no idle hashes
- Startup, connect, reconnect, session switch, and activation never fetch or display optional plugin views. `/tui views [name]` (for example `/tui views goal.details`) fetches one revision-bound envelope: passive content renders inline and borderless, a form/choices/confirmation renders as a framed dialog.
- Idle chrome carries no session/revision/request hashes and no Attached/Created banners; explicit `/status`, `/show`, `/session_status`, and `/tui sessions` keep diagnostics and ids. Committed text wraps to terminal cell width without dropping long output; live input/dialog geometry remains bounded. Passive field values wrap rather than ellipsize (deliberate plugin-level previews/limits unchanged). No SDK, protocol, or plugin change.

### TUI views and command results
- Core `help` and `status` now return human `CommandResult.output` (structured `data` unchanged). The TUI renders core read-only receipts and plugin `kernel.command_completed` results through one formatter: multi-line output is preserved (no literal `\x0a`), data-only receipts fall back to JSON without dropping `{}` or nested falsy values, and a real completion clears the stale `Dispatching...` status without overwriting a pending gate or fenced state. Plugin and run/resume results stay event-projected, so no row is rendered twice.
- No SDK field, wire protocol, or plugin contract change.

### P5 controlled kernel upgrade: new builds install as new generations
- Kernel images are content-addressed, immutable installation snapshots (`<state>/kernel-images/<digest>/root`, bundle included); children launch only from an image with a pinned, provenance-verified environment, and the elected image digest is pinned into every revision (`image: {digest, kernel_version, launch_protocol}`), retained across later plugin-only activations.
- `voidcode upgrade run --candidate PATH [--session-id ID] [--timeout S]` asks the running supervisor for an upgrade and `upgrade status` reports it; `preflight` prints the read-only candidate check. Preflight verifies schema transition, SDK/launch protocols, recorded revision, pinned artifacts, plugin state versions, and the target generation diff, then executes admission, state migrations, and a real host load in a throwaway scratch tree — refusing unsupported generations before anything stops and without touching live state.
- The supervisor owns one loopback listener and one bearer token across replacements, fences admission and wakeup claims, drains admitted work at committed batch boundaries (pausing active runs with a durable, exactly-once resume intent when asked), and elects the candidate only after health checks and one atomic adoption transaction move the schema, the revision pointer, every session and continuation ref, every resumable checkpoint, and every state copy. Parked approvals and stored confirmations block a revision-changing upgrade before downtime instead of being rebound; a failed drain leaves streams connected and the old kernel serving.
- A hard-killed child is never silently replaced: the supervisor exits visibly, the next launch cold-starts the elected image, and an explicit `resume` reports each parked batch member as `kernel.tool_interrupted` before continuing from the durable cursor. Same session id, append-only events, and no replay of completed side effects across the handoff; `kernel.revision_adopted`, `kernel.upgrade_paused`, and the generalized `kernel.continuation_consumed` (with its real `activation`/`upgrade` cause) record the transition. `GET /api/health` reports fence, stage, revision, SDK/image pins, generation, and the active upgrade; a successful drain ends followed streams with `server_restart` plus the last delivered cursor, and fenced business writes answer `503 upgrade_pending`.
- `serve` runs the supervisor (with `--session-id` attribution for a first adoption); the bare command without `--server` spawns a supervisor child and behaves like remote mode; ordinary one-shot commands execute inside the elected image. The single supported schema transition is 4 → 5 inside the adoption transaction; anything else refuses read-only, and `show` stays a config-free rescue read on either version.

### Tool contracts: derived views, document guards, managed language servers
- `read` serves its resource URI views end to end: `tool://<name>` renders the active
  revision's dispatch definition with this session's scope/stance applied (plugin and reserved
  core tools, no second catalog); `transcript://<session>` composes a bounded,
  payload-stripped page for the caller's own session or its own descendants; discoverable
  workspace rules are not a resource scheme — the skills plugin publishes their real paths
  for ordinary file tools. URI failures return model-visible text.
- `PluginServices` gains neutral `query`/`tool_definition`/`spawn_service_process` (plus typed
  `QueryUnavailable`); `Plugin` gains host-local read-only `queries`. Child-event reads are
  narrowed to true descendants (siblings, parents, unrelated roots, foreign workspaces refused).
- `apply_workspace_edit` checks `expectedVersion` against the LSP plugin's opened-document
  record, failing closed with a visible diagnostic when nothing is open; stale version/hash and
  encoding mismatches return typed actionable diagnostics, and hash-only edits work with the LSP
  plugin disabled.
- Language servers run as supervised host-generation service processes (own session group,
  descendant-tree cancellation, stopped on graceful retirement/reload); a hard-killed core does
  not run cleanup and leaves an unconfined service running. The `lsp` tool declares
  `read`+`execute`, so read-only policy refuses it and ask/write modes approve it. SDK source
  hash changes by design (P5 controlled upgrade).

### Docs and comment corrections (no behavior change)
- Comments, docstrings, and guides no longer describe deleted pre-cutover trees or promise
  unshipped work: the SDK-hash mismatch path is documented as it behaves today (activation
  refuses a hot switch; changed SDK bytes are crossed only by the controlled 1→1 core
  upgrade described in `docs/contracts/core-upgrade.md`), `read_only` is documented as
  refusing `WRITE`/`EXECUTE` only (`SPAWN` stays available to a restricted owner because the
  child inherits the restriction), the client diagrams state that the CLI drives the core
  in-process while the TUI/web client use the HTTP/SSE transport, and the README no longer
  claims session data never leaves the machine.
- Removed the unused `configure_openai_provider` helper from `tests/provider_loopback.py` (it
  wrote a pre-cutover `.voidcode.json`) and its now-unused `pathlib` import; the loopback
  server and `openai_response` helpers are unchanged.

### Provider reasoning replay and P6 authoring
- Tool-call replay no longer hard-fails when a reasoning-locked provider (DeepSeek) returns a
  genuine zero-reasoning tool turn: authentic `reasoning_content` is replayed verbatim when the
  core persisted it, omitted (never synthesized) when the vendor produced none, and prior
  reasoning on assistant turns without tool calls is preserved whenever the request carries
  tools. The guard's old "must fail before HTTP" assumption contradicted the real wire (a
  zero-reasoning tool turn is accepted upstream) and made the vendor's own turn unreplayable.
- `scripts/generate_plugin_identities.py` accepts repeatable `--plugin-dir` with `--check`, and
  the runnable `examples/tally-counter/` plugin plus `docs/contracts/plugin-authoring.md` cover
  the author → pin → verify → reload loop. Provider plugin identity was regenerated by that
  canonical generator, never hand-edited.
- The generator forgets a deleted non-Python resource only via explicit repeatable
  `--drop-resource` (exactly one `--plugin-dir`); the unused `ast_grep.txt` was removed from the
  `ast_grep` manifest that way, with its seven `.py` pins and tool declaration unchanged.

### P4 corrections
- Internal SESSION work survives a read-only stance: a lease whose tool declares `SESSION`
  (`goal`, `todo`, `compaction`, `cron`) stages state, events, budget and continuations under
  it, exactly as `docs/contracts/README.md` documents SESSION as never refused — window
  projection and wakeup scheduling follow the same rule, since the stance forbids external
  mutation only. Spawn authority is unchanged (a read-only lease still only spawns read-only
  children), and `KernelHost.propose_turn` no longer carries a default provider name.

### P4 cutover: the kernel + plugin architecture is the product
- Removed the legacy runtime stack: `VoidCodeRuntime`/`run_loop`, `core/`, `tools/`, `provider/`,
  `common/`, `command/`, `hook/`, `formatter/`, `agent/`, `skills/`, `mcp/`, `lsp/`, `acp/`,
  `doctor/`, the legacy `cli/` and the legacy HTTP/SPA server. `voidcode` (and
  `python -m voidcode.kernel`) is now the single product CLI: `run`, `resume`, `show`,
  `create-session`, `sessions`, `catalog`, `invoke`, `confirm`, `views`, `drain`, `usage`, `tui`,
  `serve`, with `--workspace`, `--state-dir`, and `--trust-plugin`.
- Configuration is `voidcode.json` only (kernel `schema_version`, `model`, `policy`, `providers`,
  `plugins`). A legacy `.voidcode.json` is rejected explicitly; no conversion is performed, and the
  configuration CLI (`config show/schema/init`) and generated config schema are gone.
- State is per-workspace: `$XDG_STATE_HOME/voidcode/kernel-v1/<workspace-sha256>/`, holding
  `kernel-v1.sqlite3`, pinned plugin `artifacts/`, and the 0600 `private/` configuration snapshot.
  Legacy session databases are neither imported nor auto-deleted: removing historical data is a
  manual action.
- ACP and doctor are deleted with no replacement (plugin inventories `/mcp` and `/lsp` cover part
  of the capability report). The HTTP surface is the generic kernel `/api` contract: no legacy
  REST routes, no session fork/undo/checkout/import, no `sessions rewind` family.
- The human task surface is removed: delegation is agent-facing through the `task`/`task_batch`
  tools only, and `/effectiveness` is session-scoped rather than a workspace-wide rollup.
- All product behavior ships as bundled plugins (providers, files, exec, lsp, mcp,
  web, ast_grep, session_info, todo, plan, skills, agents, review, delegation, btw, cron,
  compaction, hooks, formatter, user_shell, effectiveness, goal) admitted by manifest identity and
  running in a separate plugin host process.

### P4 kernel/SDK seams (S5)
- Session facts and child tails: `PluginServices.session_info()` reads status, run/revision,
  lineage, pending approval, owner budget and root-chain accounting in one SQL row. Bounded
  `read_child_events(child_session_id, after_sequence, limit)` pages are admitted by the kernel's
  persisted own-descendant lineage (narrowed from same-root in the tool-contracts change),
  never by a plugin's claim about its children.
- Same-session tool requests: `services.invoke_tool(name, arguments, expected_revision=...)`
  returns a staged `ToolInvocationReceipt` immediately. The request commits with its caller's
  result, then runs after the callback through the ordinary scope, schema, stance, pre-tool,
  effects and durable approval pipeline. Approvals park the session instead of blocking a
  service RPC; nested depth is kernel-owned and every request spends the same root action
  budget. Hook leases cannot enqueue work, and interrupted mutations are never replayed.
  Deferred results remain attributed user-level data notes with tool, request and invocation
  identities, counted in the ordinary request window; they never fabricate provider calls or
  promote tool output to system authority.
- Committed read coverage: tools attach neutral `ReadObservation` metadata to `ToolSuccess`.
  The kernel derives `ToolContext.read_paths`, `read_lines`, `read_whole_files` and `read_hash`
  from durable, model-visible results after the shared output bound. Partial, truncated or
  clipped results grant nothing; content versions and sessions never merge, and reopening
  the host rebuilds the same coverage without an in-memory ledger.
- Provider-specific configuration stays opaque: `api_key` and `base_url` remain typed while
  unknown provider fields are delivered as private, flat vendor options. The private 0600
  snapshot restores them on restart; revisions and session events never contain them.
- Tool progress: the SDK context's `emit_tool_progress` reports over the existing host channel.
  Bounded, lease-attributed `kernel.tool_progress` events reach the existing session SSE stream
  while the invocation is still running; reporting is observational and never waits for an ack.
- Bundled admission boots the whole product set — `providers`, `files`, `exec`, `mcp`, `lsp`,
  `web`, `ast_grep`, `session_info` and every product plugin — as one generation. Package entry
  modules have per-plugin identities, so bundled `__init__` entries do not collide.
- Lease-scoped processes: `PluginServices.run_process(argv, cwd, env, stdin, timeout_seconds,
  max_output_bytes, on_output)` runs one child of the plugin host in its own process group and
  returns `ProcessResult{exit_code, stdout, stderr, duration_ms, truncated, timed_out, cancelled}`.
  No byte of a child's output crosses the kernel protocol — the host owns the process, its capture
  and its bounds — while the lease contributes stance through the new `lease_stance` reverse RPC:
  read-only and hook leases are refused outright, because neither touches the machine. Each stream
  is captured up to the caller's bound (its own default, hard ceiling 256 MiB) with the excess
  dropped and `truncated` set, `stdin` is written without losing output, a timeout or a lease
  cancellation SIGTERMs then SIGKILLs the whole group before returning, and every tracked group is
  reaped when the host shuts down (its own hard exit included), so no child outlives its generation.
- Supervised background processes: `PluginServices.spawn_process(argv, cwd, env, stdin, stdout_path,
  stderr_path, process_id)` starts a process that outlives the invocation that started it, and
  returns `ProcessHandle{process_id, pid, start_time, stdout_path, stderr_path, running, exit_code}`
  — the identity the caller persists, where `start_time` is the kernel's own start stamp for that
  pid, so a recycled pid can never impersonate a live process. `write_process` (only for a process
  started with `stdin=True` in this host), `read_process_output(stream, offset, limit)` (bounded
  pages with liveness at read time), `cancel_process` (SIGTERM group, then SIGKILL) and
  `list_processes` complete the surface; logs are real files at paths the caller names (created and
  appended, never truncated) or host spool files whose paths the handle carries. Supervised
  processes are partitioned by the session that started them, so no session can read or stop
  another's. Starting or stopping one requires a writable lease; reading does not. A start id that
  is still running is refused rather than duplicated, and reusing it after exit appends to the same
  log. A host swap keeps supervised processes running (the caller's persisted identity is what
  re-attaches them), while the kernel's own shutdown stops every tracked process by group.

### P4 kernel/SDK seams (S1-S3)
- Provider selection is opaque: `KernelProviderEntry` carries only `api_key`/`base_url`, config
  `providers.<name>` must be a provider name declared by an admitted plugin, and credentials are
  injected per plugin for exactly the names it declares (no wire vocabulary or vendor branch in the
  kernel). A model must name a configured provider. The provider turn request now carries
  `metadata={"session_id","run_id"}` for session-scoped adapter headers, and tool declarations can
  express `path_argument_keys`/`supports_parallel` (carried into the admitted definition).
- `PluginServices.get_state_schema_version(scope)` reports the stored owner state's schema version
  (`0` when nothing is stored); `InvocationFinishedFact` now carries the tool `owner` and the
  declared `effects` the kernel governed under (from the invocation's own intent record).
- Per-session run locks replace the workspace-wide lock: independent sessions (delegated children,
  wakeups, a user turn beside a background run) execute concurrently in one workspace, and `close()`
  drains them after cancelling.
- Kernel-owned delegation: `spawn_child/join_child/cancel_child` services create durable child
  sessions with lineage, depth ≤ 3, a durable spawn budget of 4 per root chain, mandatory narrowing
  of the parent's tool scope, join without polling, and cancel for both running and approval-parked
  children. `kernel.child_spawned`/`kernel.child_finished` are control facts on the parent.
- Per-session tool visibility: a session's durable `tool_allowlist` bounds both the advertised tool
  list and dispatch (out-of-scope calls are denied, never executed).
- Typed messages: `ContextContribution.role` and `enqueue_continuation(..., role=...)` let an owner
  declare a `user`-role message that the kernel renders verbatim (no system re-wrapping); role is
  persisted with the continuation and accepted as a control fact.
- Bounded reads and governed queries: `PluginServices.read_events(after_sequence, limit<=200,
  include_payload)` returns session-scoped event views with a 64 KiB payload budget;
  `PluginServices.model_query(prompt, model=None, max_output_tokens=None)` performs one tool-free,
  history-free provider turn and records `kernel.model_query` with its truthful usage.
- Durable wakeups: `schedule_wakeup(payload, due_at_ms, idempotency_key, role)` /
  `cancel_wakeup` own a workspace-scoped table; `Kernel.tick()` claims ONE due wakeup and creates its
  authentic running session in one transaction (no TTL or reaper), renders the payload with its
  declared role, drives it under the session lock and settles the row terminally. A kernel ticker
  runs alongside the activation driver when `auto_drain` is enabled.
- Direct-user command authority: a command declaration can set `direct_user` and a declarative
  `client_syntax`; both reach the catalog. The kernel itself attributes an authentic client
  invocation of such a command to `actor="user"` (agents and plugins can never supply an actor),
  and a read-only session does not block the user's own direct command, while every other command
  keeps the ordinary policy. Clients route the declared syntax; the kernel never parses it.
- Delegation bounds: the client prompt ingress guard stays 64 KiB, while a kernel-driven child
  run uses the delegated-prompt guard (`CHILD_PROMPT_MAX_BYTES`, 256 KiB) — an owner still enforces
  its own tighter product cap, and a payload in the 64-256 KiB band (a review diff) now runs
  instead of failing after the child session was created.
- Read-only stance and delegation: SPAWN is no longer treated as an external mutation for the
  restrictive gate, so a restricted owner can delegate — but the kernel enforces that a restricted
  owner may only spawn a child that stays restricted (`spawn_child(..., readonly=True)`), recorded
  as a kernel-owned overlay on the child session that no plugin can clear. Holding a read-only
  session (`plan`) can therefore run read-only reviews while still refusing every write.
- Measured request window (C8): every `kernel.provider_intent` now carries `request_window` — the
  exact per-segment character counts and digests of the literal messages handed to the provider,
  the measured size of the kernel-side neutral tool encoding, and the advertised tool count
  (`voidcode.sdk.hooks.RequestWindow` / `WindowSegment`, decodable from the event payload a client
  already reads). Token facts remain provider-reported usage only: there is no characters-per-token
  estimate anywhere in the kernel, so panels derive from measurement.
- Verified window projection (declared, kernel-checked, used by assembly): a plugin calls
  `services.project_window(covered_from_sequence=..., covered_to_sequence=..., replacement=...)`.
  The kernel verifies the coverage is a committed prefix of that session covering whole native
  batches, measures the accounting itself (covered bytes = encoded size of the replaced events,
  dropped bytes = the remainder), refuses a projection that would not shrink the window, and
  records it in `window_projections` (one row per session, owner-stamped). Assembly substitutes
  the owner's summary for that prefix, so a long session stays bounded instead of hitting the
  hard fail — with every historical event untouched. `services.window_projection()` /
  `clear_window_projection()` read and drop it, a lease that cannot stage internal work (a
  read-tier tool, a hook, a view) cannot project, and a deactivated owner's projection is
  removed in the same CAS switch as its overlays (schema version 4).
- Lifecycle hooks: `hooks: [{kind: "session_start"|"session_end"}]` with
  `Plugin.session_start/session_end(lifecycle: RunLifecycle, context, services) -> str | None`.
  `session_start` fires once per run immediately before that run's first provider dispatch and
  `session_end` fires with the run's terminal commit (completed, failed, or interrupted/stopped),
  each on a `hook=True`
  read-only lease; the owner's note (or its failure) is recorded in one durable
  `core.hook_invoked` event per owner and run, and a second run fires the pair again for its own
  run id. Firing is guarded by that same durable record, so a resume cannot duplicate it, and a
  hook failure never changes what the run decided. Context injection deliberately stays with the
  context contribution: lifecycle hooks are notifications with evidence, not context.
- Pre-tool gate: a plugin declares `hooks: [{kind: "pre_tool", match: [...], mutating: bool}]` and
  provides `Plugin.pre_tool(intent, context, services) -> str | None`. The kernel asks every
  matching gate before the invocation is admitted (and again on the approval-resume path), on a
  `hook=True` lease: a returned reason denies the call with that reason, and a gate that fails,
  times out, or vanishes also denies — fail-closed, never read as permission. Denied calls leave no
  intent and no effect. Hook leases are now read-only by construction: state/event staging,
  continuations, wakeups, spawning, budgets and overlays are refused loudly instead of silently
  dropped (a hook may only read state, events, usage and budget).
- Post-tool hooks: a plugin declares `hooks: [{kind: "post_tool", match: [...], mutating: bool}]`
  and provides `Plugin.post_tool(outcome, context, services) -> str | None`. The kernel runs them
  INSIDE the governed invocation — after a successful result, before it becomes durable — and the
  returned note is part of the result the model reads and the events record. Hooks run only for
  settled successful results, a `mutating` hook is skipped under a restrictive stance (visible
  `[hook ... skipped: read-only policy]` note), hook failure is recorded as a visible note rather
  than lost, and hook leases cannot start nested governed work (continuations/wakeups refused
  kernel-side). Declaring the hook without the callback (or vice versa) is refused at load.
- Deactivating an owner now revokes its restrictive overlays in the same CAS switch, so a disabled
  plugin can never leave a session permanently read-only; unrelated owners keep theirs.
- Restrictive overlays (plan mode): owner-owned `session_overlays` rows (single `read-only` tier)
  tighten a session durably; the effective restriction is the frozen kernel policy OR any overlay,
  and it drives admission (before intent/effects), the provider's advertised tool list, and command
  policy. An owner clears only its own row, the frozen policy is untouchable, and overlays survive
  capability reloads. Overlay mutation is the owner-scoped `PluginServices` contract; the plan
  commands are user-invoked client commands, and plugins are trusted code running with application
  authority, so there is no separate `direct_user` marker or actor check.
- Schema version 3: additive `sessions` lineage/tool-scope columns, `continuations.role`, the
  `wakeups` table and `session_overlays`; a version-2 database is refused read-only before any write.

### Capability activation (P3)
- Same-session hot update: a workspace runs one active capability generation, and a switch is a
  single SQLite transaction (`SqliteStore.commit_activation`) covering the immutable revision, the
  workspace pointer, every session ref (including the acting `running` session), migrated or
  deactivated owner state, queue/budget changes, events, projection and checkpoint. Blockers are
  re-checked inside the transaction; a refusal is recorded durably and nothing is cancelled
  implicitly.
- `Kernel` holds one immutable generation snapshot (revision, pinned SDK hash, effective config,
  admission, host, tools, commands) so configuration, catalog, schema, context and dispatch always
  describe the same generation. Each host dispatch holds a call slot until its result commits; an
  activation fence refuses new dispatches and reports foreign in-flight calls as busy instead of
  blocking them, and no lock or transaction is held across an RPC.
- Kernel-owned `kernel_reload` tool stages a durable request and returns; the reserved
  `kernel.reload` command uses the same activation service for explicit user switches. Approved
  switches activate the artifact pinned *before* the approval, so later source edits cannot change
  the approved target.
- Pure owner hooks `Plugin.migrate_state` (candidate host) and `Plugin.prepare_deactivate` (current
  host, session rows receive that row's own event tip, workspace rows `None`), validated against the
  optional `PluginManifest.state_schema`; downgrades are refused and disabled owners lose their
  queued work while keeping durable state.
- Durable automatic continuation: a model-requested switch records a resume intent in the acting
  session's checkpoint; the same run is the continuation, and a crash between commit and dispatch is
  finished once by the kernel's startup driver. A user-issued reload records no intent and bills
  nothing.
- Restart restores the persisted revision and its immutable private configuration snapshot (0600,
  `<state>/private/<revision_id>.json`) instead of re-admitting changed workspace source or config;
  trust is bound to canonical source paths captured once at startup.
- Observer facts are delivered to exactly the owners their *source* revision registered; receipts
  are one per `(event, owner)` with the misleading `generation` column removed.
- Kernel schema version 2: an existing v1 database is refused read-only before any write, and new
  `workspace_state` records the workspace's active revision. Mutating client invokes and
  confirmations now require `expected_revision` (the displayed catalog/view revision), and command
  catalogs and rendered views return the revision they were captured under.
- Pending plugin confirmations are durable facts: `kernel.confirmation_requested` commits atomically
  with the confirmation row, and every decision (allow/deny/stale) emits one
  `kernel.confirmation_decided`, so clients can restore pending requests after a reload and reduce
  them from the event stream instead of the live command result.

### Goal plugin (P2)
- New self-contained official plugin at `src/voidcode/plugins/goal/` (`__init__.py` +
  `goal_plugin.py`) speaking only the public SDK: tools (`create_goal`, `update_goal`,
  `get_goal`), commands (`goal`, `goal.set`, `goal.edit`, `goal.pause`, `goal.resume`,
  `goal.clear`, `goal.load_objective`), declarative views (`goal`, `goal.details`,
  `goal.form`), a context contributor, and a fact observer.
- Strongly typed JSON state with strict parsing: schema version, identity, status,
  objective, token budget, per-metric nullable token counters, measured elapsed time,
  cost, allowance windows, and blocked-audit counters. Unknown extra fields, missing
  required fields, and coerced booleans/numbers are rejected instead of silently
  repaired.
- Window-scoped budget enforcement: each work window opens with an explicit kernel
  constraint (`since_sequence` + allowance) computed from the truthful spend of closed
  windows; unknown spend is never treated as zero, so a finite budget raise or a budgeted
  resume is refused with a visible error until the user uncaps or creates a new goal.
  Unreported usage makes budgeted metrics unknown and fails closed (`usage-limited`),
  while the plugin cancels only its own automatic queue and keeps the constraint in place.
- Truthful accounting: unreported dispatches set token metrics to unknown rather than
  zero, known values cannot rewrite an unknown total into a partial number, unknown cost
  does not poison known tokens, and measured work time comes from provider dispatch
  facts instead of fabricated zeros.
- 3-turn genuine-block discipline: `update_goal(status="blocked")` stages an audit count
  once per distinct logical turn, fails intentionally for the first two turns, and only
  permits `blocked` after three consecutive distinct turns.
- Prompt parity restored: the model-facing text is the legacy goal prompt (`runtime/goal.py`)
  migrated verbatim — active continuation, budget limit and objective-edited variants keep
  their original wording, section order and `<objective>`/`<untrusted_objective>` markers,
  adapted only for nullable counters (`unknown`, never `0`) and the new `usage-limited`
  statuses. Tool descriptions are the legacy `tools/goal.py` text.
- State-bound presentation: `goal.form` is a create form (`goal.set`) with no goal and an
  edit form (`goal.edit`) with an existing goal, so a consumer edit preserves goal
  identity, creation time, charged usage and budget. `goal.pause` also escapes
  blocked/limited states, and `user_stop` applies the full pause policy (close window,
  release constraint, cancel queue).
- Long user objectives spill to unique, exclusively created workspace attachments
  (`.voidcode/attachments/<uuid>/goal-objective.md`) with a required SHA256 digest and
  workspace containment checks; attachment files are immutable history and are never
  overwritten or deleted. `goal.load_objective` reads the full text back.

### Kernel durability corrections (P2)
- Checkpoint references (`batch_sequence`, `intent_sequence`, `approval_sequence`) are
  now bound to the actual appended event sequence inside the same transaction that
  appends the source event (`SqliteStore.commit_staged(..., checkpoint_bindings=...)`),
  replacing the previous two-commit fix-up. A SIGKILL between the source append and the
  caller is covered by executable crash tests for both a native tool batch and a native
  approval ask: the fresh process resumes the authentic prefix, re-bills nothing, and
  cannot bypass the ask.
- Observer fact delivery is restricted at the host boundary to exactly the subscribed
  owners that still miss a receipt for that source event, so two-owner partial receipt
  state no longer re-fires the already-delivered owner.
- Keyed continuation identity is deterministic (`sha256(session, owner, key)`), so two
  concurrent leases that stage before either commits return one id that names exactly one
  durable row.
- Explicit user/owner cancellation settles recoverable parked work, not only approval
  waits; one shared fresh-work admission predicate (idle/finished/failed or terminally
  interrupted) now also gates command-queued auto-drive and confirmation re-invocation,
  and `confirm_action` routes owner cancellations like an ordinary invocation.
- Policy admission classifies external mutation (`WRITE`/`EXECUTE`/`SPAWN`) through the shared
  `has_external_mutations` predicate instead of requiring exactly `{read}`: internal `SESSION`
  state operations (native goal `create_goal`/`update_goal`, `goal.pause`/`goal.resume`/`goal.clear`)
  are no longer denied under `read_only` and no longer wait for approval under `ask`, restoring the
  legacy goal vertical; `WRITE` still waits under `ask` and is still refused under `read_only`
  (checked before approval, so `read_only` remains stronger than `yolo`), and external mutation
  combinations stay denied even alongside `READ`/`SESSION`.
- Unsettled dispatches settle before context assembly, every capped metric (tokens, cost,
  elapsed) fails closed on unknown, run-finished elapsed is measured at origin and
  persisted with the event instead of re-measured on replay, a missing stop cause on an
  interrupted run is an error rather than an invented `user_stop`, and a pre-existing
  same-version database missing the root action-chain columns (`continuations.root_id`,
  `root_budgets`) is rejected byte-unchanged by the read-only preflight.
- Verification pins, kept distinct on purpose: the Goal 27-case suite and its paid
  `deepseek-flash` **yolo** smoke (goal complete, 7331 tokens, 6.356 s, `cost_usd` `None`,
  restart with no extra spend) are recorded above at engine `95e72163…`, which already included
  the native-cancellation owner scope; the later engine revision `8f1bdb6045ff0efb…` adds the
  read-only/ask effect classification and was verified only by generic non-paid loopback runs
  (182 passed: governance/vertical/unit kernel+plugins+SDK, Goal 27 re-confirmed by the goal
  owner on that pin, kernel transport, kernel TUI) — no paid call is repeated for an engine hash
  change, and the read-only/ask branches are proven by
  `test_internal_session_effects_need_no_read_only_waiver_or_approval` plus the native-scope
  cases in `test_native_tool_cancellation_is_scoped_to_its_owner`.

### Documentation
- `docs/contracts/goal-plugin.md`: author/user contract for the goal plugin (state model,
  windowed accounting, command/view surface, spill and containment rules).

### Verification

**Full P2 is verified** (not P3). Run these from the repository root; each command is the
check itself.

```
uv run pytest tests/unit/plugins/test_goal_plugin.py tests/integration/test_goal_plugin.py -q
uv run pytest tests/integration/test_kernel_governance.py tests/integration/test_kernel_vertical.py \
  tests/unit/kernel tests/unit/plugins tests/unit/sdk \
  tests/integration/test_goal_plugin.py tests/unit/plugins/test_goal_plugin.py \
  tests/integration/test_kernel_transport.py tests/unit/test_kernel_tui.py -q
uv run ruff check src/voidcode/plugins/goal tests/unit/plugins/test_goal_plugin.py tests/integration/test_goal_plugin.py
uv run ty check src/voidcode/plugins/goal
uv run python scripts/generate_plugin_identities.py --check
```

- Exercised on the approved frozen stack (`kernel/engine.py 8f1bdb60…` — the paid-evidence
  `95e72163…` plus the SESSION read-only/ask classification only — `kernel/host.py 4b4c8453…`,
  `kernel/storage/store.py 8947131f…`, SDK directory input `b15172ef…`, plugin
  `goal_plugin.py 4ee8a848…` / manifest `5556ecdf…`): **182 passed** inclusive — governance +
  vertical + unit kernel/plugins/SDK (150), Goal 27 (19 unit + 8 integration), kernel transport,
  kernel TUI. Goal coverage: strict state parsing, windowed accounting, unknown metrics, budget
  refusal/uncap, the three-turn blocked audit including "one native batch = one turn", long
  objective single-frame transport with tamper detection, second-plugin isolation and
  process-restart persistence.
- Live smoke on the paid-evidence stack: `deepseek/deepseek-flash` with an **idle `goal.set`**
  (no user prompt, no manual drain) — the goal context alone drove read `17 25` → write `42` →
  read back → explicit complete; goal `complete`, tokens 7331, measured elapsed 6.356 s,
  `cost_usd` preserved as `None`, and a fresh kernel showed the same state without extra work.
  Paid evidence stays at `engine 95e72163…`; the later hash adds only the SESSION
  read-only/ask classification and is covered by generic non-paid loopback tests, so no paid
  call is repeated for it.
- Startup acceptance (throwaway script, deleted): a genuine goal persisted through production
  commands, ordinary base chat working with the plugin config-disabled and no goal context in
  the request, then the exact config restored with the original session intact, no unintended
  provider work and no leftover continuation. Same-session live activation belongs to P3.
- Client-side proof (CLI/HTTP/Web/TUI, GenericSurfaces, accepted): `KernelApp 8ebf0d06…` and
  `Forma fe0d460…` frozen; the real full-bundle browser run with `KERNEL_SMOKE_GOAL=1` passed in
  1.3 min (cold start yields exactly one auto session; same-SID trailing-slash client flip;
  parked native approval page reload keeps the same id; native allow/deny; stored confirms;
  real first `goal.edit` POST with budget 5000 returning status ok; null POST status ok; same
  goal id / created_at / exact 4503-char text), the full-goal PTY run is green (31 commits /
  4618 paints, no settled replay or duplicates), frontend 169 cases + typecheck/eslint,
  transport+TUI 24, and API/identity checks all pass.

### Kernel and SDK (earlier P1/P2 milestones)
- Isolated plugin host with per-call leases, strict capability admission, and
  persist-before-activate revisions.
- Scoped plugin services: optimistic state replacement, namespaced events, durable
  continuations with idempotency keys, windowed usage reports, owner budgets, and typed
  context/observer callbacks.
- Generic CLI and HTTP clients over one kernel transport surface, including command
  catalogs, view rendering, confirmations, and continuation draining.
