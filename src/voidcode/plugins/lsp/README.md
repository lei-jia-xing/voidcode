# lsp

Code intelligence through workspace language servers, plus the document-state query other tools rely on.

## Surface

- Tool `lsp` (effect `READ`) with `operation` `diagnostics` | `goToDefinition` | `findReferences` | `rename` | `codeAction` | `willRenameFiles` | `hover` | `documentSymbol` | `workspaceSymbol` | `goToImplementation` | `typeDefinition` | `declaration` | `incomingCalls` | `outgoingCalls`. Required: `operation`, `path` (workspace-relative, also drives server resolution). Position ops need 1-based `line` + `character`; `rename` needs `newName`, `willRenameFiles` needs `newPath`; results page with `offset`/`limit` (≤ 50).
- Command `/lsp`: selects a server resolved for this workspace. `/lsp <server>` shows status, language/extension filters, mode, configured enabled state, and last error. Empty or disabled inventories explain configuration recovery. Browsing never spawns a server. CLI/history retain readable inventory receipts.
- Query `workspace.document_version`: answers the caller's already-opened document state (path, version, content hash, position encoding) without starting a server or sending `didOpen`/`didChange`. This is what range-mode workspace edits check against.

## Configuration

Plugin-only keys (strict; `providers` accepted and ignored):

- `enabled` (bool, default `true`): `false` makes runtime requests fail and leaves `workspace.document_version` unanswered, but the plugin remains admitted and its tool/command stay registered. Admit the plugin with `plugins.lsp.enabled: false` to remove the surface entirely.
- `servers`: map of server name to override — `preset`, `command`, `extensions`, `languages`, `root_markers`, `settings`, `init_options`. Empty means derive from workspace markers; names must be non-empty.

See [configuration](../../../../docs/configuration.md) for global config.

## Behavior and limits

- The plugin owns the session-scoped connection manager: servers spawn lazily on first request over supervised host service processes, document state and one overall request deadline are tracked, and `close` stops the manager's owner thread after the host has stopped its service processes.
- Filesystem-nonmutating and read-only-admitted: `rename`, `willRenameFiles`, and `codeAction` return computed edits for the caller to apply and nothing here writes files. Supervised language servers start via Core's read-only `spawn_query_service_process` primitive (enforcing a read-only sandbox profile when sandboxing is enabled and tied to the generation lifetime), so `lsp` requires no approval in `ask`/`write` and remains available in `plan`/read-only mode. `willRenameFiles` previews file-operation edits (`create`/`rename`/`delete`) as well as text edits. Failures surface as tool errors, not exceptions.
- One owner thread per manager serializes every request and passive state read across servers and sessions: a hung server blocks other LSP work until its request deadline or cancellation. This is a deliberate simplicity tradeoff, not a per-server lock.
- Language servers inherit the core process environment; this plugin has no environment override. Interleaved notifications and server requests share one request deadline, so a chatty server cannot extend a request indefinitely.

Manager lifecycle operations serialize acquisition, local lease handoff,
retirement, and shutdown. Concurrent first use holds one registry reference per
manager/session/server/workspace root. Late failures cannot forget a newer process
entry. Graceful runtime retirement, reload, and shutdown stop the generation's
service tree; a hard-killed core does not run this cleanup and leaves an
unconfined language server running in its own session.
