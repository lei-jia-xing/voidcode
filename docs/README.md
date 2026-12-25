# VoidCode Documentation

Welcome to the VoidCode documentation. Here you will find guides on architecture, configuration, development standards, and technical contracts.

## Guides

- [`architecture.md`](./architecture.md): Core + plugin architecture, layer rules, durability model, and state layout.
- [`configuration.md`](./configuration.md): `voidcode.toml`, approval policy, providers, plugin trust, and legacy handling.
- [`coding-standards.md`](./coding-standards.md): Engineering standards, type boundaries, and Conventional Commits conventions.
- [Python SDK client quickstart](../examples/sdk-client/README.md): runnable embedded/remote client integration.
- [`testing.md`](./testing.md): Test tiers, loopback providers, offline guards, and verification commands.

## Technical Contracts

- [`contracts/README.md`](./contracts/README.md): Core durability semantics and the Core/SDK contract index.

## Plugins

Each bundled plugin documents its own surface, configuration, behavior, and limits in its package README. The Markdown agent format is canonical in the [subagents](../src/voidcode/plugins/subagents/README.md) README; goal accounting lives in the [goal](../src/voidcode/plugins/goal/README.md) README.

| Plugin | Entry doc |
|---|---|
| `ask` | [README](../src/voidcode/plugins/ask/README.md) |
| `ast_grep` | [README](../src/voidcode/plugins/ast_grep/README.md) |
| `browser` | [README](../src/voidcode/plugins/browser/README.md) |
| `btw` | [README](../src/voidcode/plugins/btw/README.md) |
| `compaction` | [README](../src/voidcode/plugins/compaction/README.md) |
| `eval` | [README](../src/voidcode/plugins/eval/README.md) |
| `exec` | [README](../src/voidcode/plugins/exec/README.md) |
| `files` | [README](../src/voidcode/plugins/files/README.md) |
| `find` | [README](../src/voidcode/plugins/find/README.md) |
| `forge` | [README](../src/voidcode/plugins/forge/README.md) |
| `goal` | [README](../src/voidcode/plugins/goal/README.md) |
| `hooks` | [README](../src/voidcode/plugins/hooks/README.md) |
| `lsp` | [README](../src/voidcode/plugins/lsp/README.md) |
| `mcp` | [README](../src/voidcode/plugins/mcp/README.md) |
| `plan` | [README](../src/voidcode/plugins/plan/README.md) |
| `providers` | [README](../src/voidcode/plugins/providers/README.md) |
| `repo_map` | [README](../src/voidcode/plugins/repo_map/README.md) |
| `review` | [README](../src/voidcode/plugins/review/README.md) |
| `skills` | [README](../src/voidcode/plugins/skills/README.md) |
| `snapshots` | [README](../src/voidcode/plugins/snapshots/README.md) |
| `subagents` | [README](../src/voidcode/plugins/subagents/README.md) |
| `todo` | [README](../src/voidcode/plugins/todo/README.md) |
| `user_shell` | [README](../src/voidcode/plugins/user_shell/README.md) |
| `web` | [README](../src/voidcode/plugins/web/README.md) |

Additional bundled plugins without standalone READMEs: `loop_guard` (default-enabled turn failure guard) and opt-in `archive` (`archive://`), `sqlite` (`sqlite://`), and `ssh` (`ssh://` + `ssh_exec`).

## Open work

- [`src/voidcode/TODO.md`](../src/voidcode/TODO.md): Product, transport, and engineering open work. Module TODOs live beside their code; see [command UX acceptance](./command-ux.md) for per-command checks.
