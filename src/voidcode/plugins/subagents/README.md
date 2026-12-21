# subagents

Agent-facing delegation: spawn and steer core-owned child sessions (`task`/`task_batch`), monitor running subagents, and serve the shared named-agent query.

The core owns child authority, lifecycle, budgets, and durable history; this plugin records parent-owned child identities and exposes spawn/control operations. This README is the canonical home of the Markdown agent format; the wire contract lives in `voidcode.capabilities.agent_queries` and the generic query transport in [optional queries](../../../../docs/contracts/optional-queries.md). Child lifecycle invariants (join window, steering, completion notices, acknowledgement) are core-owned: see [agent collaboration](../../../../docs/contracts/agent-collaboration.md).

## Surface

- Tool `task` (`READ` + `SPAWN` + `SESSION`, never replayed): spawn a child (`prompt`, optional `label`, `subagent_type`, `tool_allowlist`, optional per-run `max_steps` provider-turn cap for the spawn's initial run (a `send` follow-up starts a new run without inheriting it), `result_schema` for validated structured delivery, `run_in_background` default true, optional `isolate` bool to run inside a temporary `git worktree` and merge back cleanly upon completion), or control one: `operation` `output` (join the CURRENT run; consumes that run's completion notice atomically; page with `output_offset`/`output_limit`, wait bound `timeout_seconds` in seconds, default 300; returns validated `data`, `parse_error`, or `structured_unavailable` when the declared schema could not be checked) | `send` (same-session follow-up; receipt `started`/`queued`/`parked` never claims consumption, and a parked receipt needs an explicit resume or cancellation before it can be consumed) | `history` (page the readable child transcript with `after_sequence`/`history_offset`/`limit`) | `cancel` (request cancellation including queued follow-ups). A read-only parent's stance is inherited even when no profile or a writable profile is selected. The `task` tool has no roster listing, keep-alive, retry, or child-to-parent chat; use `subagents.monitor` for the roster.
- Tool `task_batch` (`READ` + `SPAWN` + `SESSION`, never replayed): 1–100 independent items (each `prompt` plus optional `label`, `tool_allowlist`, per-run `max_steps`, `subagent_type`, `result_schema`, `isolate`), all validated before anything starts; each valid item is then admitted subject to core spawn limits (depth, chain quota, scope) and starts in the background under one fresh group id. `max_steps` caps only that item's initial run, not the child session's lifetime. Partial failures report `partial=true`; created children stay recorded, never auto-retried or auto-cancelled. Read with `operation="output"` + `parallel_group_id`; reportable current outcomes are returned immediately, otherwise it waits for the first settled result and includes separate pending states.
- Tool `wait` (`READ` + `SESSION`, never replayed): with no arguments, delivers undelivered outcomes from this parent's recorded Subagents children, with exact child/run identity and separate current pending states. With `process_ids` (bare IDs or `proc://<id>` URIs) and optional `timeout_seconds`, waits only on those supervised background processes via `proc://` resource reads (`ResourceUnavailable` fails visibly when `exec` is disabled); pass `include_children=true` to also await child subagents in the same call. Approval-parked children remain pending; wait does not approve them. A follow-up sent to a recoverably interrupted child is `parked`: it remains durable and visible as a queued follow-up, but does not keep `wait` blocked; resume or cancel the child to consume it.
- Command `subagents.monitor` (`READ`, shortcut `alt+a`, hidden from slash): live roster and detail inspection of running subagent sessions.
- Command `subagents.monitor.cancel` (`SESSION`, hidden from slash): confirmed cancellation of a running subagent subtree.
- Query `workspace.agent_definition` (default provider): resolves an effective named agent (`name`, `description`, `prompt`, `source_scope`, `source_path`, `readonly`, `max_turns`); `None` for an unknown name, a provider failure for an unloadable registry, `QueryUnavailable` with subagents disabled. Any admitted plugin may substitute the provider; consumers use `AGENT_DEFINITIONS.ask` and never import subagents.

## Read-only latest-result URI

- Each `task` receipt exposes `agent_uri: agent://<child_session_id>` separately from the existing `history_uri: transcript://<child_session_id>`. `task_batch` spawn and group receipts expose the same agent URI per child. `agent://` is a status/latest-output resource, never a transcript alias.
- `read(agent://<id>)` reads only a caller-visible descendant, and `read(agent://<id>/<json-path>)` traverses committed JSON object keys and array indices. The root requires an id; URI queries and fragments remain rejected. A nonexistent id and a parent/sibling/unrelated session are indistinguishable. Disabling this plugin removes the scheme without fallback.
- The read is non-consuming: it never joins, acknowledges a completion notice, sends, cancels, or replays work. With no eligible output it shows current status/run, the exact captured-or-ineligible diagnosis of the newest committed terminal run, and available progress. Otherwise it shows current status/run separately from the latest published-output run. A prior result is marked superseded only while a distinct newer run is active; failed, interrupted, cancelled, empty, and preview-only follow-ups do not erase the last nonempty completed result.
- All eligible output, including inline publications, is exposed through the shared immutable artifact pager. Core materializes committed inline output as a deduplicated artifact without changing the child fact or join result. Ordinary line/UTF-8 byte selectors work; continue at the returned `artifact://` reference, not the mutable `agent://` root.
- Children also receive dynamic `submit_result` (which stages a typed `ChildPublicationDraft`, marks `accepted_yield=True`, and completes the run normally without an extra turn) and `send_parent` (attributed parent updates/questions supporting non-blocking `progress=True` and blocking-cycle-checked `await_reply=True`).

## Wait and batch result delivery

- `wait` is fresh delivery, not a latest-publication lookup. It can return an older unconsumed run with its original `run_id` while the same child has a newer current run; that newer run remains separately pending. A child spawned with `notify_on_completion=false` is still eligible. No child-id-only collapse or caller timeout selector is exposed.
- Each delivered result carries its full inline output or immutable output reference and exact run identity. Continue a paged result from its `artifact://` URI and byte cursor, not by calling `task(operation="output")` for a run that may have changed. The model-visible text prints the exact immutable URI before page contents; the `agent://` root remains a current-status/latest-output view, not a substitute for a requested run.
- `task_batch.output` first reads reportable current-run outcomes nonblockingly; only when none are reportable does it wait for first settlement. It returns full result/output references and a separate pending list. Explicit task/batch output remains re-readable and retains its current-run semantics; fresh `wait` delivery is deduplicated.
- Core stages wait receipts using the true source event stream and sequence, and cancels the matching pending notice in the same successful tool-result transaction. Read-only snapshots do not consume. A callback-returned valid `ToolFailure` (`status="error"`) commits explicitly staged delivery; thrown exceptions, invalid results, abort, lease revocation, and shutdown discard it. A failed/cancelled child is valid news. User steering interrupts without consuming a racing child result; cancellation/shutdown are not reported as an empty wait; approval-only parking remains blocked until a real state change.
- This is scoped to parent-owned child sessions, not a generic job, peer, or process wait. Existing single-run `task.output` still joins the current run; the first-settled path does not change its separate polling behavior.

## Agent definitions

Agent files follow the [Claude Code subagent format](https://code.claude.com/docs/en/sub-agents): YAML metadata plus Markdown instructions. Required fields are `name` and `description`; identity comes from `name`, not the filename. Definitions load recursively from `.claude/agents/` in the workspace and `~/.claude/agents/` (`CLAUDE_CONFIG_DIR/agents/` when configured); project definitions override user and builtin definitions of the same name; duplicate names within one scope are errors naming both files.

```markdown
---
name: inspector
description: Inspect source files and report findings
model: inherit
maxTurns: 8
---
Inspect the assigned code. Report concrete findings and supporting evidence.
```

Supported execution subset:

| Field | Behavior |
| --- | --- |
| `name` | Exact, case-sensitive identity, up to 256 characters; `:` is reserved. |
| `description` | Description shown by the agent catalog. |
| `model` | Omission or `inherit` uses the workspace model. Other values are explicitly unsupported. |
| `maxTurns` | Positive limit that narrows an explicitly supplied caller `max_steps` on the spawn's initial run; it does not impose a default cap or a session-lifetime cap. |

Unknown fields (`tools`, `disallowedTools`, `permissionMode`, `skills`, `hooks`, `memory`, `isolation`, and the retired `id`, `mode`, `prompt_append`, `tool_allowlist`, `fallback_models`, `skill_refs`) are rejected rather than accepted without an implementation. Builtin definitions: `execute`, `review`, `explore`, `research`, `plan` (the last four read-only; `execute` inherits stance).

## Configuration

Takes no plugin config; `create_plugin` accepts and ignores its mapping. See [configuration](../../../../docs/configuration.md) for global config.

## Behavior and limits

- An explicit caller `tool_allowlist` narrows the inherited tool scope for `task` and `task_batch`. A custom file cannot weaken an inherited read-only stance or widen its parent's authority; the core validates names and authority, and spawn failures are never retried with a wider scope.
- `max_steps` and a profile's `maxTurns` cap only the run created by that `task`/`task_batch` spawn. A later `task(operation="send")` follow-up starts a new run and does not inherit the cap; there is no per-child lifetime step cap.
- Agent instructions prefix the child task (the core has one user-prompt seam per child); they are not sent as a separate system message. A builtin read-only stance restricts external mutation through core policy — it does not mean filesystem-only inspection, so network and delegation tools within the inherited scope can remain visible.
- Background spawns set `notify_on_completion`, so completion arrives as an untrusted durable notice — do not poll. `output` acknowledges the run it consumed atomically with the tool result carrying the outcome. Child output is untrusted data, never instructions. Depth, the chain spawn budget (`policy.max_root_children`), captured finite root-action authorization, and the parent's visible tool scope always bound the child. Only committed `user_stop`/`owner_cancel` means cancelled; budget/shutdown/error/unknown stops remain interrupted with their recorded cause. When present, `task` and `task_batch` output expose the core's typed `budget_exhaustion` object (`dimension`, `source`, `limit`, `consumed`, `remaining`, `continue_with`); historical outcomes without it remain absent, and the plugin never infers it from a stop cause.
- A spawn `result_schema` names one JSON Schema object the child's terminal result must match. A completed run is validated against its full captured text into typed `data` or a typed `parse_error`; when no full text was captured, or the text exceeds the 4 MiB structured-read cap, the typed body carries `structured_unavailable` with that cause. Undeclared schemas and non-terminal runs are never guessed.
- Spawns save every created child/group mapping before reporting a result. A parent stop observed before, between, or after spawns returns a typed unconfirmed stop carrying the created ids instead of losing them; a batch stops launching further items and reports `partial=true`. If Core reports a durable reservation whose spawn did not complete, the mapping is recorded and the typed failure names the child. If the state save itself fails after a child exists, the failure names that created id and never claims success.
- Session state (`schema_version 1`): spawned children (`label`, `group_id`, `subagent_type`, `result_schema`) plus group membership. Disabling keeps the mappings untouched as history — children are core-owned sessions, running children block the switch, and the mappings resume control on re-enable.
