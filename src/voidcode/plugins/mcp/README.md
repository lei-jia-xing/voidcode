# mcp

Call tools and list/read resources exposed by configured MCP servers through one stable, governed tool.

## Surface

- Tool `mcp` with strict `operation`: omitted or `call` accepts `server`, `tool`, and optional `arguments`; `resources/list` accepts `server`; `resources/read` accepts `server` and the exact opaque `uri`. Tool arguments are validated against the discovered input schema; a tool that was not discovered in the complete paginated `tools/list` surface is refused rather than sent unvalidated. Resource reads do not require prior listing. Every operation keeps effects `WRITE` + `NETWORK` and `replay_policy="never"`: a resource read can execute remote code, so it is not downgraded to a local read or retried after an uncertain outcome.
- Command `/mcp`: selects a configured server without connecting. `/mcp <server>` opens cached status, startup errors, and paged tool details, including enabled/disabled state and reasons. Structured arguments accept `server` and a non-negative tool `offset`; pages contain at most ten tools and preview long metadata. Unknown discovery stays distinct from a known empty tool list. When `config.enabled` is `false`, the command and context report that MCP support is disabled and do not advertise configured servers. Configuration changes require `/core reload`.
- Context contribution naming the configured servers and their known tools (bounded: 32 servers, 50 tools each, 4000 bytes). It is names-only: untrusted descriptions are not copied into model context.

## Configuration

Plugin-only keys (strict; `providers` accepted and ignored):

- `enabled` (bool, default `true`): `false` keeps the plugin admitted and its tool/command registered, but all runtime requests fail and `/mcp` reports “MCP support is disabled by configuration.” Admit the plugin with `plugins.mcp.enabled: false` to remove the surface entirely.
- `request_timeout_seconds` (optional positive float).
- `servers`: map of non-empty server name to `{transport, command, env, url}`. `stdio` (default) requires a non-empty argv `command` and rejects `url`; `remote-http` requires an absolute HTTP(S) `url` and rejects `command`/`env`.

`env` is additive: stdio servers inherit the core process environment and the configured entries override it. Remote HTTP has no header or authentication configuration; only the URL is supported. Resources are supported through the `mcp` tool; prompts and resource templates are not.

See [configuration](../../../../docs/configuration.md) for global config.

## Behavior and limits

- The plugin owns the MCP manager: connections open lazily per `(session, server)`, tool discovery reads every `tools/list` page up to fixed page/tool caps, and the complete tool surface is cached memory-only for the current plugin runtime. Server-side tool changes require a restart or `/core reload`; there is no notification refresh. Resource lists and contents are never cached across calls. `close` stops the manager.
- `resources/list` reads every page behind fixed caps (100 pages, 10,000 resources, 4 MiB serialized descriptor metadata), rejects duplicate URIs/repeated cursors, and does not expose remote cursors. `resources/read` preserves the URI exactly, permits text/blob/mixed ordered contents, caps 1,024 items / 50 MiB aggregate decoded bytes, and keeps inline projection to 64 items / 256 KiB with the complete ordered result in its artifact. Omitted inline data is marked `truncated`, not failed. Input-required multi-round reads fail visibly. Resource templates, prompts, sampling, elicitation, and roots are not implemented.
- stdio servers run through Core's generation-owned `live_stdio` service, so the active sandbox/network policy applies and reload/close retires the exact process group. A core SIGKILL bypasses that cleanup: a server can survive until manually stopped; there is no parent-death mechanism or durable PID record.
- Server stderr is retained byte-for-byte in the private Core process spool. Startup failures remain inspectable state errors; tracebacks are no longer discarded to `/dev/null`.
- An operation observes `ToolContext.abort_signal`: cancellation cancels the in-flight SDK future and returns promptly instead of waiting for the request deadline. A failure, timeout, or cancellation after the request may have reached the server returns `UnconfirmedStop`; a clear pre-send validation/startup failure returns `ConfirmedStop`. The core still settles the run's own cancellation.
- Full result JSON and embedded media spill to the artifact store; the page carries bounded rendered text. Resource text larger than 64 KiB gets a bounded UTF-8 preview plus a full-text artifact; resource raster bytes receive full Pillow container/integrity and pixel/size checks before becoming media. Display names, descriptions, disabled reasons, and errors are sanitized to single-line bounded text. Raw remote tool names and resource URIs are preserved for calls. Server names, tool names, resource metadata, content, and structured content are untrusted server-provided results; remote safety annotations stay display-only.
- Resource URIs are sent only to the selected MCP server and are never opened locally. Returned content URIs are data, not follow-up fetch authority. Once remote content is spilled, the artifact is content-addressed workspace state: another session that knows its digest can read it, so session-private remote data must be treated accordingly.
