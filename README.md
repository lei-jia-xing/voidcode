<p align="center">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/license-MIT-green.svg" alt="License" /></a>
  <img src="https://img.shields.io/badge/python-3.14-blue.svg" alt="Python 3.14" />
</p>

# VoidCode

VoidCode is an open-source, local-first coding agent built as a small trusted core with a Python plugin SDK and a bundled official plugin set. It lets a model inspect workspaces, edit files, run commands, search the web, coordinate delegated work, and manage long-running goals — under configurable approval policy, with every turn and tool call persisted locally in append-only SQLite.

## Key Features

- **Local-first**: sessions, events, and checkpoints are stored in per-workspace SQLite under your XDG state directory. Configured model providers receive conversation context (prompts, tool results, and attachments); trusted plugins and tools may make network requests.
- **Plugin architecture**: every product mechanism — tools, commands, providers, hooks, views, and session state — is a plugin using the same public SDK a third-party plugin gets, and the core imports no concrete plugin. The core keeps only its own reserved control surface (`resume`, `help`, `reload` commands and the `reload` tool), which a plugin can neither declare nor shadow.
- **Trusted plugins, no ceremony**: a plugin is a Python package whose `create_plugin` returns its registration — tools, commands, hooks, views, and state schema in one place. Plugins are trusted code equal to the application; revisions identify configuration and composition, never code bytes.
- **Append-only durability**: one immutable event stream per session. Views, transcripts, usage, and UI are projections; source session streams are never rewritten, while `/rewind` forks a derived session branch cleanly from a safe historical sequence.
- **Two client surfaces, one contract**: the product CLI executes commands directly, and the inline terminal UI implements one typed client contract — direct locally via `CoreLocalClient`, or over WebSocket/JSON-RPC remotely via `CoreRpcClient` — with one command catalog, one set of declarative views, and one event stream.
- **Agent-facing delegation**: the primary agent delegates focused work through the `task`/`task_batch` tools; there is no separate human task console.
- **Explicit execution budgets**: fresh runs have no implicit 32-turn lifetime. Optional provider-turn caps and operator-granted root-action budgets are separate; finite root authorization is shared by descendants and survives restart without refilling.
- **Immutable result recovery**: selected tool text is projected once; complete machine results and captured resources remain byte-page readable through local or authenticated RPC clients. Viewer/image-terminal presentation is a separate surface; current limits and SDK gaps are tracked in the [TUI](./src/voidcode/tui/TODO.md) and [SDK](./src/voidcode/sdk/TODO.md) TODOs.

## Quickstart

### Prerequisites

Python 3.14 with [`uv`](https://docs.astral.sh/uv/):

```bash
mise install
uv sync --extra dev --extra syntax
```

### Configure a workspace

The product reads exactly one file, `voidcode.toml`, from the workspace root. Write it yourself — there is no configuration CLI:

```toml
schema_version = 1

[model]
model = "openai/gpt-4o-mini"

[policy]
approval_mode = "ask"

[providers.openai]
base_url = "https://api.openai.com/v1"
```

Export the API key before starting VoidCode:

```bash
export OPENAI_API_KEY="sk-..."
```

No `.env` file is required. See [API Environment Variables](./docs/configuration.md#api-environment-variables) for credential names and search API keys, and the [Configuration Guide](./docs/configuration.md) for every field and plugin configuration.

### Run

```bash
# One agent turn; prints the result as JSON
voidcode run "Summarize this repository"

# Interactive TUI with inline scrollback (in-process local server)
voidcode

# WebSocket/HTTP RPC server on loopback
voidcode serve --port 8000

# Every command documents itself
voidcode --help
voidcode run --help
```

In a source checkout without the console script installed, use `uv run python -m voidcode` with the same subcommands. Every command accepts `--workspace PATH` (default: current directory) and `--state-dir PATH`.

## Command Reference

### Core subcommands

| Command | Purpose |
|---|---|
| `voidcode run "<prompt>"` | Execute an agent turn in a new or existing session (`--session-id`, optional `--max-steps`, optional `--root-action-budget`). |
| `voidcode resume <session_id>` | Continue a session, optionally resolving approval (`--approval-request-id`, `--decision allow\|deny`), replacing its total `--max-steps` cap, or explicitly `--extend-root-actions N`. |
| `voidcode create-session` | Create an empty session (`--session-id` to choose the id). |
| `voidcode sessions` | List this workspace's sessions (`--limit`, `--include-archived`). |
| `voidcode show <session_id>` | Inspect durable state; `--events` adds the raw event history. Works even when configuration is broken. |
| `voidcode archive <session_id>` / `voidcode unarchive <session_id>` | Archive or restore a session branch while the workspace is offline. |
| `voidcode prune-plan <session_id>` | Inspect an archived branch's event counts and known prune blockers. |
| `voidcode prune <session_id> --confirm` | Permanently remove an unreferenced archived branch while the state directory is offline. |
| `voidcode state-usage` | Report state-directory file sizes and SQLite free pages. `--artifact-references` also checks for digest mentions in SQLite. |
| `voidcode state-compact` | Reclaim SQLite pages while the entire state directory is offline. |
| `voidcode state-gc` | Preview unreachable artifacts and optionally expired process output with `--spool-age-days`. Add `--confirm` to reclaim offline. |
| `voidcode adopt` | Adopt the current build as the workspace's new generation (`--session-id` optionally checks/recovers a session). |
| `voidcode catalog` | Print the admitted command catalog and its revision. |
| `voidcode invoke <session_id> <name>` | Invoke an admitted command (`--arguments JSON`, `--expected-revision`). |
| `voidcode confirm <session_id> <request_id>` | Resolve a plugin confirmation (`--decision allow\|deny`, `--expected-revision`). |
| `voidcode views <session_id>` | Render the current plugin views. |
| `voidcode drain <session_id>` | Execute pending durable continuations. |
| `voidcode usage <session_id>` | Report session token usage. |
| `voidcode` | Start the inline TUI (in-process local server, or `--server`/`--token` for a remote one). |
| `voidcode serve` | Start the loopback WebSocket/HTTP RPC server. |

### In-session commands

Every client dispatches commands from the admitted catalog. `entry` declares a slash path, a punctuation prefix, or no public text route; empty slash paths derive tokens by splitting dots, so `goal.set` appears as `/goal set`. RPC invocation keeps the canonical command ID. CLI `invoke` first accepts an exact ID (including commands with `entry=None`), then resolves a quoted public slash path such as `voidcode invoke <session_id> "goal set" --expected-revision <revision>`; ambiguous aliases are refused.

| Plugin | Commands |
|---|---|
| `plan` | `/plan [focus]`, `/plan approve [note]`, `/plan off` |
| `todo` | `/todo`, `/todo add`, `/todo edit`, `/todo clear` |
| `goal` | `/goal` (Enter opens the panel; Tab shows actions and their usage) |
| `skills` | `/skills`, `/skills show` |
| `snapshots` | `/snapshots` (`snapshots.preview`, `snapshots.restore` canonical IDs) |
| `providers` | `/providers`, `/providers models [provider]` |
| `subagents` | alt+a (subagent monitor) |
| `review` | `/review` |
| `btw` | `/btw` |
| `cron` | `/loop`, `/loop list`, `/loop delete` |
| `compaction` | `/compact`, `/context` |
| `lsp` | `/lsp` |
| `mcp` | `/mcp` |
| `workflows` | `/workflow run`, `/workflow status` (`workflow.pause`, `workflow.resume`, `workflow.cancel` via canonical IDs / panel actions) |
| `user_shell` | `!<command>` (command ID `shell`, not a slash command) |

In the TUI, the local slash controls are `/session`, `/new`, `/model`, `/effort`, and `/quit`. `/session <id>` switches sessions; `/model` opens the configured-model catalog and `/model <provider/model>` selects a custom ID; `/effort` shows or sets reasoning effort; `/quit` exits. `/thinking` is not an alias. Type `/` for suggestions, or type a plugin command such as `/goal` and press Tab to see its subcommands and usage.

Keyboard controls remain available: `Ctrl+O` opens the latest tool output, `Alt+I` attaches local images, `Alt+V` attaches a clipboard image, and `Alt+R` removes pending images; Esc dismisses completion or cancels an active run. Live status views may render inline instead; forms and choices do not auto-mount. `voidcode views` and RPC `session.views` remain explicit client operations. The status line shows progress, errors, and gates without full session hashes; use `/status` or `/show` for diagnostics.

## Architecture

```mermaid
graph TD
    CLI["Product CLI (cli.py)"] --> Product["Product layer (config, bootstrap)"]
    TUI["Inline TUI (in-process server, or --server)"] --> Transport["Transport (WebSocket RPC, /api)"]
    Product --> Core["Core (governance, storage, activation, artifacts)"]
    Transport --> Core
    Core --> Plugins["Bundled plugins (tools, commands, providers, views)"]
    Core -.-> SDK["SDK contracts"]
    Plugins -.-> SDK
```

For an in-depth explanation, see the [Architecture Overview](./docs/architecture.md).

## Configuration & State

- **Configuration**: `voidcode.toml` only. Only `voidcode.toml` is ever read; any other filename is ignored, not detected or converted.
- **State**: `$XDG_STATE_HOME/voidcode/<workspace-sha256>/voidcode.db`, next to `private/` (the 0600 configuration snapshot) and `artifacts/` (content-addressed tool outputs). `--state-dir` overrides it; it must be outside the workspace.
- **No migration**: a database at any other schema version (including legacy v5) is refused read-only; legacy session databases from earlier architectures are neither imported nor auto-deleted.

## Development & Testing

```bash
mise run check            # lint, typecheck, Python tests
uv run pre-commit run --all-files   # the same hooks the commit gate runs

mise run test             # Python suite
```

## Documentation

- [Architecture Overview](./docs/architecture.md): core, product layer, SDK, and the bundled plugin set.
- [Configuration Guide](./docs/configuration.md): `voidcode.toml` fields and state directory.
- [Coding Standards](./docs/coding-standards.md): conventions and commit formats.
- [Testing Policy](./docs/testing.md): test tiers, loopback providers, and offline guards.
- [Core/SDK Contracts](./docs/contracts/README.md): durability, activation, client transport, and the plugin entry-doc index.
- [Contributing](./CONTRIBUTING.md): development environment and pull request workflow.

## License

VoidCode is released under the [MIT License](./LICENSE).
