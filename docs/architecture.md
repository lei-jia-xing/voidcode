# Architecture Overview

VoidCode is a local-first coding agent built as a small trusted **core**, a **plugin SDK**, shared product capabilities, an outer product layer, and a bundled plugin set. Execution is durable and append-only, revisions identify configuration and composition, and clients talk to the core through one generic command/view/event contract rather than product-specific routes.

## Core Design Principles

1. **Trusted Core, Trusted Plugins**:
   The core (`src/voidcode/core/`) owns governance, persistence, streaming, activation, and the in-process plugin runtime. Files, shell execution, and model providers are ordinary plugins with zero builtins and zero fallback: a zero-plugin core manages sessions and SQLite persistence only. Plugins add tools, commands, providers, hooks, views, queries, and state. Both use the SDK's scoped services. Nothing in the core imports a concrete plugin, a capability module, or any product/CLI/UI/HTTP adapter. Plugins are trusted code equal to the application: an admitted plugin is trusted Python running in the core's process, and only source code the user configured is ever loaded. This is an architecture boundary, not a sandbox.

2. **Contracts-Only SDK**:
   `src/voidcode/sdk/` is the single shared surface for the core and every plugin, and it depends on nothing from the implementation layers (standard library, `pydantic`, `jsonschema`, and the declared public `referencing` resolver API in `result_schema.py` only). It holds no configuration schema, no workspace query contracts, and no state migration hook; history paging uses the `HistoryEvent`/`HistoryPage` bounds in `sdk/history.py` and the `read_child_history`/`read_session_history` services.

3. **Revisions, Never Implicit Change**:
   A restart imports the current plugin source with the recorded configuration; changed configuration is never admitted implicitly. `reload` re-admits the live file as a new revision in-session; pointing `--state-dir` at a fresh directory adopts the current file as a first revision. A hot reload never crosses an SDK or image change.

4. **Append-Only Durability**:
   Session history is an immutable, monotonic event stream in SQLite (schema v14), accompanied by an immutable `session_state_history` audit log and a `session_search_fts` FTS5 full-text search index. Views, transcripts, usage reports, and plugin-provided UI are projections of that stream. `/rewind` copies an earlier root-session prefix into a derived idle session (leaving the source branch and its subagents/processes immutable and isolated, optionally carrying a concise abandoned-branch summary as a dynamic system note). Archive and restore atomically update branch visibility and append an audit event to the root stream. Offline pruning removes an unreferenced archived branch and records its retired IDs. This build refuses earlier schema versions without changes.

5. **Declarative Clients**:
   Clients (CLI, TUI) never hard-code product commands. They read the admitted command catalog and render bounded, typed plugin views, binding every action to the revision it was displayed under.

## Architecture Diagram

```mermaid
graph TD
    subgraph Clients["Clients"]
        CLI["Product CLI (run / resume / invoke / show / ...)"]
        TUI["Inline TUI (tui/)"]
    end

    subgraph Outer["Outer product layer (src/voidcode/)"]
        CLIImpl["cli.py · _cli_schema.py — entry point, subcommands, completions"]
        Config["config.py — voidcode.toml schema"]
        Bootstrap["bootstrap.py — admission, adoption, bundled sources"]
        Sandbox["extensions/sandbox.py — optional native helper"]
        Transport["transport/ — WebSocket RPC and health API"]
        TUIImpl["tui/ — terminal client"]
    end

    subgraph Core["Core (src/voidcode/core/)"]
        Engine["engine/ — Core facade over governed turns, approvals, budgets, continuations"]
        Activation["activation.py — admission and execution policy"]
        Runtime["plugins/ — in-process plugin runtime"]
        Services["services/ — invocation lease services"]
        Processes["processes/ — child and supervised processes"]
        Storage["storage/ — append-only SQLite store"]
        Artifacts["artifacts.py — content-addressed core artifacts"]
        Coverage["coverage.py — tool result projection"]
        Renderer["history_renderer.py — readable event projection"]
    end

    subgraph Plugins["Bundled plugins (src/voidcode/plugins/)"]
        Files["files · ast_grep · find · eval · exec"]
        Model["providers"]
        Product["ask · goal · plan · todo · skills · snapshots · review · subagents · loop_guard · btw · compaction · hooks · user_shell · mcp · lsp · web<br/><i>opt-in:</i> archive · browser · forge · repo_map · sqlite · ssh"]
    end

    SDK["SDK contracts (src/voidcode/sdk/): plugin · tools · commands · services · provider · hooks · views · invocation · history · queries"]

    CLI --> CLIImpl
    TUI --> TUIImpl
    TUIImpl --> Transport
    CLIImpl --> Bootstrap
    Bootstrap --> Engine
    Transport --> Engine
    Engine --> Runtime
    Engine --> Storage
    Bootstrap --> Activation
    Bootstrap -. configured .-> Sandbox
    Sandbox --> Processes
    Engine --> Activation
    Coverage --> Storage
    Runtime --> Services
    Runtime --> Processes
    Runtime --> Artifacts
    Runtime --> Plugins
    Plugins --> Capabilities["Shared capabilities: files · execution · providers"]
    Capabilities --> SDK
    Core --> SDK
    Plugins --> SDK
    Outer --> Core
```

## Subsystem Details

### Core (`src/voidcode/core/`)

- **`engine/` (`Core`)** assembles the managers that govern turns, approvals, budgets, cancellation and recovery. `CoreLifecycle` holds the generation pointer, dispatch fence and session locks. The commit pipeline writes events, staged state, background actions and checkpoints in one transaction. A parked action captures its root, budget, tool visibility and read-only policy at that point. Child answers and resumes validate the checkpoint against the child's birth before continuing. After publishing a child outcome under the session lock, Core delivers the notice and drains queued work outside the lock.
- **`engine/generation.py`** binds the admitted runtime to static tools, commands and redacted metadata. Reserved commands (`resume`, `help`, `reload`) and the `reload` tool use SDK descriptors. A plugin policy may allow, deny or ask about a matching plugin call. Schema checks, session restrictions and authorization of a native reload remain in Core.
- **`engine/session_reports.py`** connects the injected usage and trace projectors to sessions. Both the main loop and plugin model queries check the same owner budgets before dispatch. Each check reuses a report for budgets with the same starting event.
- **`activation.py`** defines the neutral admission and execution types. Product bootstrap owns private snapshots and sandbox construction.
- **`engine/reload.py`** handles client and model reloads. `storage/revisions.py` publishes workspace changes atomically for live reload and offline adoption. Interrupted reloads use the ordinary [resume path](contracts/hot-activation.md).
- **`plugins/` (`PluginRuntime`)** loads each configured package under a unique namespace per generation. It dispatches synchronous calls and binds invocation leases. Plugin cancellation is cooperative.
- **`services/` (`RuntimeServices`)** — scoped services bound to one invocation lease: state staging, events, child sessions, governed tool requests, process spawning, usage, bounded history pages, artifacts. The `RuntimeServices` facade is assembled from private concern mixins; read-only and hook leases are refused mutating work here, never in plugins.
- **`processes/`** owns leases, process groups, capture, timeouts and cancellation. The same `run_oneshot` handles direct and isolated launches. Each generation owns its services. Detached jobs and their logs belong to the shared `ProcessHost`, so they keep their original launch policy across reloads and stop at Core shutdown.
- **`facts.py`** projects a committed event directly into a typed SDK fact. Observer delivery, startup replay and paged history share this projection. See [public facts](contracts/facts.md).
- **`storage/` (`store.py`, `schema.sql`)** — the append-only SQLite store: sessions, events, checkpoints, revisions, confirmations, claims, and session facts. Schema v14.
- **`artifacts.py` / `coverage.py`** — content-addressed artifacts the core owns under its state directory, and bounded tool result projections and canonical resource paths.
- **`history_renderer.py`** — the readable Markdown projection of committed events (`core.*` shapes), shared by the core's immutable child-history snapshot and the bounded history services. It depends on the SDK only.

### Outer product layer (`src/voidcode/`)

- **`cli.py`** — the product CLI entry point (`voidcode` console script and `python -m voidcode`), compiled declaratively from `_cli_schema.py`: `run` (`-c`/`-i`/`--stream-jsonl`/`--output-schema`), `resume`, `serve`, `doctor`, `completions <bash|zsh|fish>`, `auth <login|logout|check|status|list>`, `session <list|search|new|show|export|archive|unarchive|prune-plan|prune|usage|trace|rewind>`, `state <usage|compact|gc|adopt>`, `rpc <catalog|invoke|confirm|views|drain|answer-ask|cancel-ask|approval-policies>`, and the interactive launch `voidcode [PROMPT]` (fresh by default; `--continue` or `--session` restores; in-process local client or `--server`/`--token`). Explicit commands auto-switch between human terminal output (`--text`) and compact JSON (`--json` / piped). `session show`/`export` are config-free SQLite readers and `state adopt` runs `adopt_generation`.
- **`config.py`** — the product `voidcode.toml` schema (`Config`), strict parser, and flat provider resolution (explicit fields plus the `<PROVIDER>_API_KEY` environment key).
- **`bootstrap.py`** — admission assembly (`admit_live`, `open_core`), generation adoption, the default and optional bundled plugin id lists (`BUNDLED_PLUGIN_IDS`, `OPTIONAL_BUNDLED_PLUGIN_IDS`), and the private-snapshot lifecycle.
- **[`extensions/sandbox.py`](../src/voidcode/extensions/sandbox.py)** probes the optional [system sandbox](configuration.md#sandbox), prepares launch arguments and decodes the helper's observation report. Bootstrap injects this extension only for a configured generation. The native helper ships separately from the Python package.
- **`projections/`** renders session details, model metrics, usage and trace reports. The CLI can read session history through a read-only SQLite connection even when startup fails. Local and remote clients use the same session and event shapes.
- **`transport/`** — `http.py` serves the core API (`/api/...`), `models.py` holds its wire models, and `server.py` binds loopback, handing endpoint+bearer token to clients through a 0600 `server.json` in the state dir (removed on shutdown; a bare `--server` client without `--token` reads it from there).
- **`tui/`** — the inline terminal client (`catalog → invoke → events → views`) with a commit-once ledger: settled rows are never replayed. Local and RPC implementations share a private synchronous transport contract; the embedded arm calls the core directly, while the remote arm uses WebSocket JSON-RPC. The public Python `voidcode.client` API (`Client`/`Session`) owns asynchronous operations over those same arms. The UI thread owns a worker loop with task cancellation and generation isolation.

### SDK (`src/voidcode/sdk/`)

The shared vocabulary: `plugin.py` (`Plugin` registration: tools, commands, providers, views, queries, resource readers, context, observers, lifecycle, pre/post tool, state schema, deactivation, close), `tools.py`, `commands.py` (command descriptors, results, confirmations, catalog), `invocation.py` (`ToolContext`), `resources.py` (`ResourceReader`: typed `scheme://` handlers answered under a provider-owner read lease, with `ResourceUnavailable` for unregistered schemes), `services.py` (`PluginServices`: state, events, child sessions, governed tool requests, process spawning, usage, bounded history, artifacts, plus the optional-query transport and its `QueryUnavailable`/`QueryContractError` errors), `provider.py` (wire-agnostic turn providers), `hooks.py` (context contributions, facts, lifecycle), `views.py` (the eight bounded UI kinds), `history.py` (`HistoryEvent`, `HistoryPage`, page bounds), `codec.py` / `json_values.py` / `limits.py` (strict JSON boundary and shared bounds).

### Bundled plugins (`src/voidcode/plugins/`)

Each plugin directory is a Python package admitted by the same rules as a third-party plugin. Each documents its own surface, configuration, behavior, and limits in its package README (indexed once in [docs](README.md#plugins)). The bundled set provides:

| Plugin | Contributes |
|---|---|
| `files` | `read`, `write`, `edit`, `range_edit`, `glob`, `grep`; `info://`, `tool://`, `artifact://`, `transcript://`, `local://` resource readers |
| `eval` | persistent session-scoped Python `eval` bridge (`EXECUTE`-governed, nested `tool(...)` bridge) |
| `ast_grep` | `ast_grep` and `ast_grep_replace` structural search/replace |
| `exec` | `shell_exec`, `background_process`, `proc://` reader |
| `web` | `web_search` (multi-backend), `web_fetch` (`local://web/` + `artifact://`) |
| `lsp` | `lsp`, `lsp_apply`, and `/lsp` command |
| `mcp` | `mcp_discover`, native `mcp__<server>__<tool>` projections, resource list/read/template tools, and `/mcp` prompt/inventory commands |
| `providers` | turn providers for OpenAI-compatible, Anthropic, and Google families, plus `providers` / `providers.models` panels |
| `todo` | `todo` tool and `/todo` overlay (`todo.add`/`edit`/`clear` via panel actions or canonical ID) |
| `plan` | `/plan [focus]`, `/plan list`, `/plan use`, `/plan approve [note]`, `/plan off`; role-routed overlay, `local://plans/` & handoff |
| `skills` | `skill://` reader (loaded through `read`), `/skills`, `.voidcode/commands/*.md` prompt templates, and workspace rule context (`AGENTS.md` hierarchy + `.voidcode/rules`) |
| `snapshots` | pre-change CAS file snapshot ledger (`snapshots` overview, `snapshots.preview`, `snapshots.restore`) paired with `/rewind` |
| `review` | `/review` and read-only `git://` resource reader |
| `subagents` | `task`, `task_batch`, `wait` (agent-facing delegation), `agent://` reader, plus `Alt+A` subagent monitor |
| `loop_guard` | configurable repeated-tool-failure guard (`before_turn` hook) |
| `btw` | `/btw` side question |
| `compaction` | `/compact` compaction, `/context` inspection command & view, `/handoff` session handoff |
| `hooks` | lifecycle and pre/post-tool hook execution |
| `user_shell` | `!` user shell escape (command id `shell`, not a slash command) |
| `goal` | thread goal tools and `/goal` panel (`goal.set`/`edit`/`pause`/`resume`/`clear` via panel actions or canonical ID) |
| `archive` | *(optional bundled, disabled by default)* read-only `archive://` zip/tar reader |
| [`browser`](../src/voidcode/plugins/browser/README.md) | *(optional)* governed Playwright actions and PNG attachments, read-only `console://` and `netlog://` |
| [`forge`](../src/voidcode/plugins/forge/README.md) | *(optional)* GitHub and GitLab readers for `pr://`, `issue://` and `ci://` |
| [`repo_map`](../src/voidcode/plugins/repo_map/README.md) | *(optional)* local `sym://` tree-sitter outlines and definition search |
| `sqlite` | *(optional bundled, disabled by default)* read-only `sqlite://` DB inspector |
| `ssh` | *(optional bundled, disabled by default)* explicit-allowlist `ssh://` reader and `ssh_exec` tool |

Which ids are admitted by default is decided in `bootstrap.py` (`BUNDLED_PLUGIN_IDS`, plus opt-in `OPTIONAL_BUNDLED_PLUGIN_IDS`); any additional id needs an explicit `plugins.<id>.path`.

### Tool boundary

Plugins supply tools through `Plugin.tools` and passive `Plugin.tool_source` contributions.
`ToolGovernance` applies the session scope, captured origin and read-only policy.
The model request and its native batch share a catalog. SDK discovery and URI readers
use these bindings under the caller's authority. Each tool intent identifies its
owner, target and definition digest. A resumed approval cannot authorize a replacement
under the same name.

`edit` applies exact single-text replacements; deferred `range_edit` applies
LSP-style 1-based line/character range edits across one or more files. File editing
uses Python filesystem operations and does not require Git; unified diffs are
output previews, not edit input. Text matching is EOL-insensitive, committed
bytes use the file's one uniform ending, mixed-ending files are refused, and
every successful edit reports the changed files' new SHA-256 hashes.

`read` accepts a file path or resource URI. A complete regular file read
reports the SHA-256 hash and coverage. Each resource reader declares the
paging modes that it supports.

The files plugin exposes the manual at `info://`. Its pages share a single
topic list and reflect the installed SDK and admitted generation. Read
`info://plugin` for an executable example and `info://resources` for the
available operations. `tool://` lists the caller's visible tools. A named
`tool://<name>` page renders the owner, effects and schema from the same
catalog used for dispatch.

`glob` lists a URI scope through `enumerate_resource`. `grep` searches
through `search_resource`. A returned URI can be passed directly to `read`.
`transcript://<session>` pages the caller's own history or a permitted
descendant's history using a continuation URI. `artifact://<sha256>`
loads immutable content through `read_artifact`. Producers return the SDK's
immutable `ArtifactReference` directly in `OutputBounds.reference`; its URI
is derived from its digest. Other resource references are URI strings. See
[artifact contracts](./contracts/artifacts.md). `range_edit` supports optional `expectedHash` and version
constraints are checked against the LSP plugin's `workspace.document_version` query — a pure
read of documents this session already opened (never a server start) — failing closed with a
visible diagnostic when nothing is open. Mutating targets must resolve inside the workspace;
`read`/`glob`/`grep` keep external read access. Language servers run as supervised runtime-generation
service processes (`spawn_service_process`, stdin piped, stdout/stderr spooled) so graceful
retirement, reload, and cancellation clean the owned tree; a hard-killed core does not run that
cleanup and leaves an unconfined service running in its own session. The `lsp` tool therefore
declares `read`+`execute` and flows through the existing approval/read-only gates.

## Execution & Durability Model

1. **One authority, append-only facts.** A run appends `core.*` events; the session view, transcript, usage report, pending confirmations, and plugin views are all derived from those rows. A client that reconnects replays the stream and commits each row at most once.
2. **Capability revisions.** The admitted plugin generation is a revision. Commands and views are read with the revision they were captured under, and actions are submitted with the revision the client displayed; a stale revision is refused rather than executed against a different generation. `reload` commits a new revision and emits `core.activation_committed`.
3. **Two distinct gates.** A *native tool approval* (`core.approval_requested`) is resolved by resuming the session with the exact approval request id. A *plugin action confirmation* (`core.confirmation_requested`) is resolved against the stored confirmation record through the confirm endpoint with the displayed revision. Clients never conflate them.
4. **Recovery is restore, not replay.** A restart restores the persisted revision and its private snapshot; interrupted mutations are never replayed, and a provider dispatch that never completed settles as unknown usage rather than a fabricated zero.

## Client Surfaces

- **Product CLI** (`python -m voidcode`, also the `voidcode` console script): `run`, `resume`, `serve`, `doctor`, `completions`, `auth`, `session`, `state`, `rpc`, and the bare command. The operational commands execute directly; `session show`/`export` and `doctor` are config-free or core-free offline readers; `state adopt` invokes generation adoption offline; `serve` serves the loopback WebSocket/HTTP RPC API; the bare command opens the TUI against an in-process local server (or a remote one with `--server`/`--token`).
- **TUI**: inline scrollback with a commit-once ledger; local slash controls `/session`, `/new`, `/model`, `/effort`, and `/quit`. Admitted plugin/core commands use their catalog paths; exact conflicts keep the local control.
- **WebSocket RPC**: the generic `/api` contract — see [`contracts/client-transport.md`](./contracts/client-transport.md).

## State Directory

`$XDG_STATE_HOME/voidcode/<sha256-of-workspace-path>/` (default `~/.local/state/...`) holds:

- `voidcode.db` — sessions, events, checkpoints, revisions, confirmations;
- `private/<revision>.json` — the 0600 configuration snapshot (credentials included), never referenced by events or revisions;
- `artifacts/` — content-addressed tool-output artifacts owned by the core.

The state directory must not live inside the workspace; `--state-dir` overrides the derived location. Legacy state from the pre-core architecture is neither read nor migrated.

## Zero-plugin operation and optional collaboration

With every bundled plugin disabled, the core still manages sessions and SQLite persistence, but file, shell, and model capabilities are genuinely absent: there are no built-in tools and no fallback providers. Provider credentials are still required when the endpoint requires authentication.

Disabling `files`, `exec`, or `providers` removes those capabilities completely; re-enabling restores them. Duplicate tool names between plugins remain errors.

Plugins collaborate through optional contracts rather than importing a concrete peer.
`voidcode.capabilities.workspace_queries` defines `workspace.document_version`
and its shared request/answer types.
Both sides use the shared `bind` / `ask` helpers rather than duplicating dictionaries and validation. Any plugin
can implement them. `QueryUnavailable` means no provider was admitted; `None` means the
provider knows no such resource. Malformed answers and provider exceptions remain visible
failures. Files can operate without skills or LSP; edits carrying only a content hash remain usable, and
version-constrained edits fail closed without a document version. Discoverable
rules advertise their source files and use ordinary file reads.
This removes duplicated contract definitions, while retaining the explicit semantic dependency
when a caller requests an optional resource. Custom query names remain available to plugins.

Bounded transcript reads use the SDK history services: `PluginServices.read_session_history`
renders a Markdown page for the bound session, and `read_child_history` renders one for an
owned child session; both return the `HistoryPage` cursor (`text`, `next_after_sequence`,
`next_offset`, `truncated`) from `sdk/history.py`.

Workflow profiles also depend on visible tool capabilities rather than a fixed plugin set.
The review command requests only the available subset of `read`, `grep`, and `glob`; an
unavailable tool never causes a retry with the broader parent scope. See
[optional query contracts](contracts/optional-queries.md) for provider authoring and failure semantics.

Plugin observers and historical projections share [public SDK facts](./contracts/facts.md). Tool names identify dispatch; governance effects declare authority and result observations record what happened. Skills consume that contract without inspecting private event payloads or depending on file/subagents/compression plugin names.
