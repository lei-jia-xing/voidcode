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
- **One runtime and client contract**: the product CLI and inline terminal UI share the core with your Python application. Use the async `Client` SDK locally or over WebSocket/JSON-RPC, with one command catalog, one set of declarative views, and one event stream.
- **Agent-facing delegation**: the primary agent delegates focused work through the `task`/`task_batch` tools; there is no separate human task console.
- **Explicit execution budgets**: fresh runs have no implicit 32-turn lifetime. Optional provider-turn caps and operator-granted root-action budgets are separate; finite root authorization is shared by descendants and survives restart without refilling.
- **Immutable result recovery**: selected tool text is projected once; complete machine results and captured resources remain byte-page readable through local or authenticated RPC clients. Viewer/image-terminal presentation is a separate surface; current open work is tracked in the [project](./src/voidcode/TODO.md), [plugins](./src/voidcode/plugins/TODO.md), and [TUI](./src/voidcode/tui/TODO.md) TODOs.

## Quickstart

### Install the CLI

From a checkout, install VoidCode in an isolated Python 3.14 environment with
[`uv tool`](https://docs.astral.sh/uv/guides/tools/). Run the installed command
from the project you want to work on.

```bash
uv tool install --python 3.14 .
voidcode --help
```

Alternatively, activate a Python 3.14 [virtual environment](https://packaging.python.org/en/latest/guides/installing-using-pip-and-virtual-environments/)
and run `python -m pip install .`. For development, use `uv sync --extra dev`
and `uv run voidcode` in the checkout.

The Python package builds without Rust or Cargo. Approvals and read-only
checks apply to tool declarations. Child processes run on the host unless you
configure [system isolation](./docs/configuration.md#sandbox), which requires
a separately installed helper.

Ordinary edits work without a parser. Enable [repo_map](./src/voidcode/plugins/repo_map/README.md)
for local `sym://` outlines, [forge](./src/voidcode/plugins/forge/README.md)
for pull requests, issues and CI logs, or [browser](./src/voidcode/plugins/browser/README.md)
for governed Playwright actions and screenshots. These plugins are disabled
by default.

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
# Start a fresh interactive session (optional initial instruction)
voidcode
voidcode "Summarize this repository"

# Restore the latest active session or an explicit ID/prefix
voidcode -c
voidcode --session SESSION_ID

# One headless agent turn; prints the result as JSON when piped
voidcode run "Summarize this repository"

# WebSocket/HTTP RPC server on loopback
voidcode serve --port 8000

# Every command documents itself
voidcode --help
voidcode run --help
```

In a source checkout without the console script installed, use `uv run python -m voidcode` with the same subcommands. Every command accepts `--workspace PATH` (default: current directory) and `--state-dir PATH`.

An initial instruction runs once when the interactive session is ready. If setup is required, the text remains in the composer. An initial slash/prefix command is kept for explicit submission, rather than executed automatically. Reserved CLI commands remain explicit; use `voidcode -- run` to launch with the literal instruction `run`. Interactive launch requires a terminal; use `run` for scripts or piped prompts.

## Command Reference

### Core subcommands

| Command | Purpose |
|---|---|
| `voidcode [PROMPT]` | Start a fresh inline TUI session, optionally with an initial instruction. Use `-c` / `--continue` for the latest active session, or `-s` / `--session ID` to restore explicitly; `--server` / `--token` attaches to a remote core. |
| `voidcode run "<prompt>"` | Execute an agent turn in a new or existing session (`-c`/`--continue`, `-s`/`--session`, `-i`/`--image`, `--stream-jsonl`, optional `--max-steps`, optional `--root-action-budget`, `--output-schema FILE`). |
| `voidcode resume <session_id>` | Continue a session, optionally resolving approval (`--approval-request-id`, `--decision allow\|deny`, `--reason`, `--grant-policy`), replacing `--max-steps`, or `--extend-root-actions N`. Use `--stream-jsonl` to stream only newly committed events during resume. |
| `voidcode auth <login\|logout\|check\|status\|list>` | Manage machine-global provider credentials offline (API key or OAuth PKCE / device-code login, status, readiness check). |
| `voidcode session list` / `search <query>` / `new` | List workspace sessions, full-text search across session events, or create an empty session (`--session`). |
| `voidcode session show <session_id>` / `export <session_id>` | Inspect or export (`md`/`jsonl`) durable session state directly from SQLite, even when configuration is broken (`latest` selects a root conversation; full IDs and unique prefixes include delegated sessions). |
| `voidcode session archive` / `unarchive` / `prune-plan` / `prune` | Archive or restore a branch, inspect prune blockers, or permanently remove an unreferenced archived branch offline (`--confirm`). |
| `voidcode session usage` / `trace` / `rewind` | Report session token/cost usage, execution trace spans, or preview/fork a causal `/rewind` branch (`--plan`, `--carry-summary`, `--restore-files`). |
| `voidcode state usage` / `compact` / `gc` / `adopt` | Inspect state-dir sizes, compact SQLite pages offline, preview/reclaim orphan scratch directories, unreachable artifacts and expired process spools (`--confirm`), or adopt the current configuration generation. |
| `voidcode rpc <catalog\|invoke\|confirm\|views\|drain\|answer-ask\|cancel-ask\|approval-policies>` | Inspect the admitted catalog, invoke commands, resolve confirmations/asks, render views, drain continuations, or inspect session approval policies. |
| `voidcode serve` | Start the loopback WebSocket/HTTP RPC server (`--host`, `--port`, `--bearer-token`). |
| `voidcode doctor [--plugins]` | Diagnose workspace configuration, state, credentials and sandbox availability offline. Add `--plugins` to check enabled plugin dependencies. |
| `voidcode completions <bash\|zsh\|fish>` | Generate shell completion scripts from the declarative CLI schema. |

Headless `run --session ID` continues an existing conversation (full ID,
unambiguous prefix, or `latest`). An unknown or ambiguous reference is an
error, not a new conversation. Omit the option for a fresh run, or create a
named session explicitly with `voidcode session new --session ID`.

A headless `run --ephemeral` uses temporary state that is removed on exit. Parked approvals or asks and exhausted budgets cannot be resumed, even with `--quiet`; use a persistent run when you need that recovery path. Ephemeral JSON and terminal JSONL results include `state_retained: false`.

Use `voidcode run --output-schema schema.json "Report the test count"` for a
headless [validated JSON result](docs/contracts/client-runs.md#request-structured-terminal-output).
The schema is a UTF-8 JSON file relative to the invocation cwd; resuming an
interrupted or parked run retains its admitted schema without rereading the file.
With `--json` or `--stream-jsonl`, inspect `status`, `output_data` and
`output_parse_error`; the original model text remains in `output`.

### In-session commands

Every client dispatches commands from the admitted catalog. `entry` declares a slash path, a punctuation prefix, or no public text route (`entry=None`); empty slash paths derive tokens by splitting dots, so `mcp.prompts` appears as `/mcp prompts`. RPC invocation keeps the canonical command ID. CLI `voidcode rpc invoke` first accepts an exact ID (including commands with `entry=None`), then resolves a quoted public slash path; ambiguous aliases are refused.

| Plugin | Public Commands / Entries |
|---|---|
| `plan` | `/plan [focus]`, `/plan list`, `/plan use <target>`, `/plan approve [note]`, `/plan off` |
| `todo` | `/todo` (overlay with Add / Edit / Clear actions) |
| `goal` | `/goal` (unified panel; `goal.set`/`edit`/`pause`/`resume`/`clear` via panel actions or canonical ID) |
| `skills` | `/skills` (`skills.show` via panel / canonical ID) |
| `snapshots` | `/diff`, `/snapshots` via `Alt+P` / canonical ID (`snapshots.diff`, `snapshots.preview`, `snapshots.restore`) |
| `providers` | `providers` / `providers.models` via canonical ID (TUI uses `/model`) |
| `subagents` | `Alt+A` subagent monitor (`subagents.monitor`, `subagents.monitor.cancel`) |
| `review` | `/review [focus]` |
| `btw` | `/btw <question>` |
| `compaction` | `/compact`, `/context`, `/handoff [next goal]` |
| `lsp` | `/lsp [server]` |
| `mcp` | `/mcp [server]`, `/mcp prompts`, `/mcp prompt <prompt>` |
| `user_shell` | `!<command>` (command ID `shell`, not a slash command) |

In the TUI, local slash controls include `/session [id|--include-archived|search <query>|archive [id]|unarchive [id]|prune-plan [id]]`, `/new`, `/rewind [turn|last]`, `/model [provider/model]`, `/effort [level|off]`, `/theme [name]`, `/trace`, `/thinking [on|off|toggle]`, `/copy`, `/export [md|markdown|jsonl] [path]`, and `/quit` (`/views`, `/permissions`, `/hotkeys`, and `/edit` live in the `Alt+P` palette and keybindings). `/thinking` toggles inline reasoning expansion or opens the session reasoning trace (use `/effort` for reasoning level). Type `/` for suggestions (including multi-argument completion for `/session`, `/export`, and `/edit`), or type `@path` for workspace completion.

Keyboard controls remain available: `Alt+P` opens the command palette, `Ctrl+G` opens `$EDITOR` on the draft, `Ctrl+O` browses session tool artifacts, `Ctrl+T` toggles inline reasoning expansion, `Alt+I` attaches local images, `Alt+V` attaches a clipboard image, and `Alt+R` removes pending images; Esc dismisses completion or cancels an active run. Live status views may render inline instead; forms and choices do not auto-mount. `voidcode rpc views` remains an explicit client operation. The status line shows progress, cost/speed, errors, and gates without full session hashes.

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
- **State**: `$XDG_STATE_HOME/voidcode/<workspace-sha256>/voidcode.db`, next to `private/` (the 0600 configuration snapshot) and `artifacts/` (content-addressed tool outputs). `--state-dir` overrides it; it must be outside the workspace. Use `voidcode state list` to locate saved history, including renamed projects.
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
- [Python SDK Client Quickstart](./examples/sdk-client/README.md): runnable local/remote integration using the public async client.
- [Core/SDK Contracts](./docs/contracts/README.md): durability, activation, client transport, and the plugin entry-doc index.
- [Contributing](./CONTRIBUTING.md): development environment and pull request workflow.

## License

VoidCode is released under the [MIT License](./LICENSE).
