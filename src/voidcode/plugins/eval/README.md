# `eval`

`eval` runs one model-provided Python cell in a persistent, per-session namespace. Each call first parks a first-class foreground composition; execution requires the normal `EXECUTE` approval/governance effect and is never replayed after an uncertain outcome.

Cell source runs only in Core's generation-owned service process, never in Core or the plugin-host interpreter. The process uses the configured sandbox when `[sandbox]` is present; without that configuration it runs unconfined. Use `tool(name, arguments)` inside a cell to request a tool call. Core applies the captured tool scope, current visibility/read-only stance, and optional `tool_allowlist` together; an empty allowlist permits no nested tools. Nested calls use the ordinary governed tool/event path.

Arguments:

- `cell_source` (required): non-empty Python source, at most 32 KiB in UTF-8.
- `namespace_key` (optional): namespace identity within the session; defaults to `default`.
- `tool_allowlist` (optional): exact tool-name set for nested calls. Omitted means the captured scope, still narrowed by current Core policy.

The live process retains Python values for the current generation. JSON-serializable namespace values are persisted per session and namespace; non-serializable values are reported as volatile and are not restored after a Core restart. An interrupted or recovered cell is settled without executing its source again. Captured stdout and stderr are bounded to 16 KiB each.
