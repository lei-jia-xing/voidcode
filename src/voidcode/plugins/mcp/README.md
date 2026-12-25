# mcp

Expose configured MCP servers through native remote tools, explicit resource tools, and client prompt commands.

## Surface

- `mcp_discover` performs governed discovery for every configured server. It may start stdio processes, contact remote HTTP servers, and execute server code. Successful tools/prompts are persisted as a session-scoped passive surface.
- Discovered tools are projected natively as `mcp__<server>__<tool>` with their original JSON Schema. The model calls them directly; there is no generic `mcp_call_tool` proxy and no legacy `operation` parameter.
- `mcp_list_resources(server)` and `mcp_read_resource(server, uri)` expose concrete resources. Reads accept one exact opaque URI and do not require prior listing.
- `mcp_list_resource_templates(server)` exposes URI templates. A template is a descriptor, not a readable URI; VoidCode does not expand RFC 6570 templates client-side.
- `/mcp` passively inventories configured servers and this session's known tools/prompts. `/mcp <server>` opens cached tools without connecting. Use `/mcp {"server":"demo","kind":"prompts","offset":0}` for cached prompts, or set `kind` to `tools` and adjust `offset` to page cached details.
- `/mcp prompts` discovers prompts. `/mcp prompt {"server":"demo","prompt":"review","arguments":{"text":"file.py"}}` renders one and enqueues it as a user message for the next model turn. The JSON object requires `server` and `prompt`; omit `arguments` when the prompt takes none.
- Discovery and resource operations (`mcp_discover`, `mcp_list_resources`, `mcp_list_resource_templates`, `mcp_read_resource`) declare `READ + NETWORK + EXECUTE` (no local workspace `WRITE`; `EXECUTE` reflects stdio MCP servers running as child processes and keeps approval/read-only gating intact). Projected remote tools (`mcp__*`, `tools/call`) keep conservative `WRITE + NETWORK` effects; server-provided annotation hints (such as `readOnlyHint`) remain advisory only and never lower governance effects. Prompt commands keep `WRITE + NETWORK` (`SESSION` added on `/mcp prompt`). All network MCP tools preserve `replay_policy="never"` so uncertain outcomes are never replayed.

## Configuration

Plugin-only keys (strict; `providers` accepted and ignored):

- `enabled` (bool, default `true`): `false` keeps the plugin admitted but runtime requests fail and `/mcp` reports disabled. Admit with `plugins.mcp.enabled: false` to remove the surface entirely.
- `request_timeout_seconds` (optional positive float).
- `servers`: map of non-empty server name to `{transport, command, env, url, bearer_token_env, headers}`. `stdio` (default) requires a non-empty argv `command` and rejects `url`, `bearer_token_env`, and `headers`; `remote-http` requires an absolute HTTP(S) `url` and rejects `command`/`env`.

`env` is additive: stdio servers inherit the Core process environment, with configured entries overriding it. For `remote-http` servers, `bearer_token_env` sets `Authorization: Bearer <env>` and `headers` interpolates `${ENV_VAR}` placeholders strictly from the Core process environment at connection open (cannot combine `bearer_token_env` with an `Authorization` header; missing/blank env vars fail before connecting; secret values are never persisted to state, events, digests, or views).

See [configuration](../../../../docs/configuration.md) for global config.

## Behavior and limits

- Core composes a session-scoped effective tool catalog for each provider dispatch and pins it for the whole native batch. Dynamic entries carry an exact runtime target and definition digest; approval resume refuses a changed binding.
- MCP connections and descriptor caches are scoped by `(session, server)`. `notifications/tools/list_changed` and `notifications/prompts/list_changed` synchronously invalidate only that surface; callbacks never issue nested SDK requests. Resource/template lists are always fetched fresh. Notifications are best-effort and are not replayed.
- Discovery reads every page behind fixed caps: 100 pages, 10,000 entries, 4 MiB serialized descriptor metadata, and 4,096 cursor characters. Tool schemas are capped at 1 MiB each. Duplicate identities and repeated cursors fail visibly.
- Projected tool names are portable and capped at 64 characters. Sanitization collisions receive a deterministic hash suffix; the original server/tool identity remains the dispatch target.
- Resource reads preserve the URI exactly, permit ordered text/blob contents, cap 1,024 items / 50 MiB aggregate decoded bytes, and keep inline projection to 64 items / 256 KiB. Omitted inline data is marked `truncated`, with complete ordered data in the result artifact.
- Prompt arguments are string-to-string, capped at 64 entries / 256 KiB aggregate bytes, with 256-character keys and 64 KiB values. Required arguments must be present; unknown keys are refused. Empty strings count as provided.
- Prompt results cap 1,024 messages / 50 MiB aggregate content bytes. Text, image, audio, embedded resource, and resource-link blocks retain message order. Large text uses a UTF-8-safe preview plus full-text artifact. `InputRequiredResult` fails visibly.
- The current `ClientSession.initialize()` handshake negotiates through protocol `2025-11-25` and advertises client `elicitation` (`form` and `url`) capability. During `mcp__*` calls in interactive sessions with the `ask` plugin visible (outside background jobs and nested foreground compositions), server `elicitation/create` requests suspend through `foreground_composition` to Core `ask` (`AskTool`) and resume the live MCP call with `accept`/`decline`/`cancel`. Unattended runs, missing `ask`, or nested contexts decline automatically; interrupted live calls never replay across Core restarts. Modern-only `2026-07-28` `subscriptions/listen`, sampling, and roots remain unimplemented.
- Full result JSON and embedded media spill to the artifact store. Resource raster bytes receive full Pillow container/integrity and pixel/size checks before becoming media. Raw remote names/URIs are preserved for calls; display metadata is sanitized and bounded.
- Resource URIs are sent only to the selected server and are never opened locally. Returned content URIs are data, not follow-up fetch authority. Once remote content is spilled, the artifact is content-addressed workspace state: another session that knows its digest can read it.
- stdio servers run through Core generation-owned `live_stdio`, so active sandbox/network policy applies and reload/close retires the exact process group. A Core SIGKILL bypasses cleanup; no parent-death mechanism or durable PID record exists. Stdout/stderr remain in private process spools.
