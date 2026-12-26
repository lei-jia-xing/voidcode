# Client Transport Contract

VoidCode has one public async Python client over one core authority. Both the
SDK and the terminal UI use the same private client transport operations. The
local arm calls the core directly. Remote clients use JSON-RPC 2.0 on a
persistent WebSocket; there are no business HTTP routes or SSE streams.

## Surfaces

| Surface | Transport |
|---|---|
| One-shot CLI | Direct core invocation; rescue `session show` can read SQLite without a core. |
| Local SDK/TUI | Embedded core, no socket. |
| Remote SDK/TUI | Same core contract over WebSocket. |
| HTTP | Authenticated `/api/health` and `/api/openapi.json` only. |

`serve` binds loopback only, including dynamic port 0 and bracketed IPv6 URLs.
HTTP `/api` requests use `Authorization: Bearer <token>`. Unknown paths under `/api`
return 404 JSON. Explicit `allow_origin` restrictions apply to both HTTP and WebSocket.

## Core CLI

| Subcommand | Purpose | Exit code |
|---|---|---|
| `run [PROMPT] [-c \| --session ID] [--max-steps N] [--root-action-budget N] [--output-schema FILE]` | Execute an agent turn. Read a prompt from stdin with `-` or no positional prompt, or append piped text to an explicit prompt. | `0` completed/queued, `1` failed or interrupted with `stop_cause == "limit_reached"`, `2` waiting, `130` other interruption |
| `resume <session_id> [--approval-request-id ID --decision allow\|deny] [--max-steps N] [--extend-root-actions N]` | Continue a parked session, optionally resolving approval or adding explicit finite authorization. | same as `run` |
| `session new [--session ID]` | Create an empty session. | `0` |
| `session list [--limit N]` | List this workspace's sessions. | `0` |
| `session show <session_id> [--events]` | Read durable state (and optionally the raw event history), without opening a core or loading configuration. | `0` |
| `rpc catalog` | Print the admitted command catalog (`revision_id` + commands). | `0` |
| `rpc invoke <session_id> <name> --arguments JSON --expected-revision ID` | Invoke one admitted command. | `0` ok, `2` pending confirmation, `1` error |
| `rpc confirm <session_id> <request_id> --decision allow\|deny --expected-revision ID` | Resolve a stored plugin confirmation. | `0` ok, `2` pending confirmation, `1` error |
| `rpc views <session_id>` | Print the rendered plugin views envelope. | `0` |
| `rpc drain <session_id> [--limit N]` | Execute pending durable continuations. | `0` |
| `session usage <session_id> [--since-sequence N --until-sequence N]` | Print the truthful session usage report. | `0` |
| `voidcode [PROMPT]` | Start a fresh interactive session; `-c` restores the latest active root conversation, `--session ID` restores an explicit session. `--server URL --token TOKEN` attaches remotely. | — |
| `serve [--host HOST --port N --bearer-token TOKEN]` | Run the loopback WebSocket/HTTP RPC server. | — |

Root options include `--workspace PATH` (default: current directory) and
`--state-dir PATH`. Use `--help` on any subcommand for the full current
argument schema. `rpc invoke` arguments must be a JSON object.

Ordinary commands use human text on a terminal and JSON when stdout is piped;
force JSON with `--json`, or human output with `--text`. An accepted
invocation that fails before producing a result emits
`{"status":"failed","error":"..."}` in JSON mode and exits 1. Human errors use
stderr. Argument-parser errors remain usage diagnostics on stderr at exit 2.

`run --stream-jsonl` instead emits committed event JSON lines and one terminal
`{"type":"run_result","result":{...}}` line, including an accepted invocation
that fails during setup, dispatch, or cleanup. This mode is incompatible with
`--text`. Output status and exit code have different roles: in particular a
waiting or queued receipt is not a completed turn. `run --ephemeral` removes
its temporary state on exit; valid results include `state_retained: false` in
machine output, so parked requests cannot be resumed.


`run --session ID` accepts an existing full ID, unambiguous prefix, or
`latest`. Unknown or ambiguous references are rejected before admission.
Omit the option for a fresh conversation; use `session new --session ID`
for explicit named creation.

`run --output-schema FILE` loads a regular UTF-8 JSON schema file, at most
64 KiB, relative to the invocation cwd (not `--workspace`). It uses the same
[structured terminal output contract](client-runs.md#request-structured-terminal-output)
as the public SDK, checking the declaration before state admission. Text mode
prints the original model output and returns a nonzero exit code on schema
failure. JSON and the single terminal JSONL receipt additionally carry
`output_data` on success or `output_parse_error` on structured rejection, with
`status: failed` in the latter case. A queued or parked run is not a completed
structured result. Resume preserves the admitted schema, even when the file
changes or disappears; a new `run` must opt in again. Validation failure
does not undo tool effects or implicitly retry the model.

`max_steps` caps provider dispatches only. A fresh omitted cap is unbounded;
omitting it on resume retains the checkpoint's existing total cap. An explicit
resume cap replaces that total, so it must exceed already consumed dispatches
to allow progress. `root_action_budget` is separate finite authorization shared
across descendant/continuation actions. `--extend-root-actions` appends an
explicit grant; the CLI supplies its unique grant id. SDK/RPC callers supply
both `extend_root_actions` and idempotent `root_action_grant_id`. Exhaustion is
an interrupted non-success with typed `BudgetExhaustion`, not cancellation.

## WebSocket and JSON-RPC

Connect to `/api/rpc` with subprotocol `voidcode.rpc.v1`. Within ten seconds,
send a request `connection.authenticate` with `{ "token": "..." }`; its result
is `{ "protocol_version": 1 }`. Credentials travel in this first message, never
in the WebSocket URL. Authentication failure closes with 1008, without starting
a business call.

Requests carry `jsonrpc: "2.0"`, `id`, `method`, and named-object `params`.
Responses carry the same `id` and exactly one of `result` or `error`. IDs are
correlation identifiers, not durable idempotency keys. JSON-RPC notifications
omit `id` and receive no reply, including on error. Batches contain 1..32 calls;
notification entries are omitted from the response array. Calls on a connection
execute concurrently, so a long run never blocks session cancellation.

| Method | Parameters / result |
|---|---|
| `command.catalog` | `{}` → catalog with `revision_id`. |
| `session.list` | Optional `limit` and `include_archived` → `sessions`. Delegated children carry `parent_session_id`; this is distinct from rewind provenance `forked_from_session_id`. |
| `session.set_archived` | `session_id` and `archived` → updated `SessionRow`. The ID identifies the branch root. Archived rows carry `archived_at` in Unix milliseconds. |
| `session.prune_plan` | `session_id` → archived branch counts and known prune blockers. Permanent pruning takes the offline state directory lease through the CLI. |
| `state.gc_plan` | Optional `spool_age_days` → artifact, orphan scratch and process-spool reclamation preview. The offline CLI recomputes the plan before applying it. |
| `session.create` | Optional `session_id` → session record. |
| `session.get` | `session_id` → session record. |
| `session.resolve` | `reference` (exact ID, unique prefix, or `latest`) and optional `include_archived` → session record within this workspace; ambiguous references are rejected. Archived visibility applies to latest/prefix; an exact ID can intentionally select an archived session. |
| `session.show` | `session_id`, optional `events` → durable state. |
| `session.admission_snapshot` | `session_id`, typed `receipt`, optional `include_result` (run admissions only) → matched receipt and optional exact terminal result; no projected event replay. |
| `session.run` | `session_id`, `prompt`, optional `max_steps`, `root_action_budget`, `images`, `output_schema` → run result. The schema optionally validates [terminal output](client-runs.md#request-structured-terminal-output). |
| `session.resume` | `session_id`, optional paired `approval_request_id`/`decision`, `max_steps`, paired `extend_root_actions`/`root_action_grant_id` → run result. |
| `command.input` | `session_id`, `name`, `expected_revision`, optional `arguments` → read-only prepared input with its captured revision. |
| `command.invoke` | `session_id`, `name`, `arguments`, `expected_revision` → command result. |
| `workspace.complete_paths` | `session_id`, optional `query`/`mode`/`depth`/`limit`/`include_hidden`/`respect_gitignore` → `{answer}` naming the files plugin's `workspace.path_completion` result; a null answer means the provider knows no matching resource. Missing providers surface `data.code=query_unavailable`; malformed answers `data.code=query_contract`. |
| `resource.complete` | `session_id`, `query` starting with a resource scheme, optional `limit` (1–200, default 50) → `{answer}` with the query, matching entries and a truncation flag. An empty match has zero entries. |
| `resource.preview` | `session_id`, `uri` → `{preview}` with a summary and optional excerpt, or a null preview when unavailable. |
| `action.confirm` | `session_id`, `request_id`, `decision`, `expected_revision` → command result. |
| `session.views` | `session_id` → views with `revision_id`. |
| `session.drain` | `session_id`, optional `limit` → `continuations`. |
| `session.usage` | `session_id`, optional sequence bounds → usage report. |
| `session.transcript` | `session_id`, optional `after_sequence`/`limit` → bounded transcript page. |
| `session.context` | `session_id`, optional `limit` → bounded context prefix. |
| `session.cancel` | `session_id` → cancellation receipt for active run/commands and parked work. |
| `session.subscribe` | Client-chosen `subscription_id`, `session_id`, optional `after_sequence`/`follow` → subscription receipt. |
| `session.ack` | `subscription_id`, `through_sequence` → acknowledged cursor; usually a notification. |
| `session.unsubscribe` | `subscription_id` → `removed`; never cancels the session's execution. |
| `artifact.read` | `sha256`, optional byte `offset`/`limit` → immutable `artifact`, `offset`, base64 `data`, `eof`. |

`workspace.complete_paths` is always answered against the core's workspace, so a
remote client never resolves its own filesystem. `transport/rpc.py` owns the
method registry; `transport/models.py` owns strict parameter models. Unknown fields and invalid types fail at ingress. The schema
served at `/api/openapi.json` is the method table built straight from that
registry: shared SDK DTOs, `x-rpc-methods`, and `x-rpc-notifications`.

Standard errors are -32700 (parse), -32600 (invalid request), -32601 (method),
-32602 (parameters), and -32603 (internal failure). Application refusals use
-32000 with optional `data.code` and HTTP-equivalent `data.status`; clients retain
these as `ClientError.code` and `ClientError.status_code`.
Authentication is -32001. Internal failures never expose raw inputs.

A connection accepts at most 32 ordinary pending calls, with eight additional
slots for cancellation, acknowledgements, and unsubscribe. It permits 16 active
subscriptions. Messages are limited to 4 MiB, the outgoing queue to 64 messages
and 8 MiB. Overflow closes with 1013; malformed/oversized input is refused.

`artifact.read` uses the authenticated workspace store, not a filesystem path.
Pages default to 64 KiB and permit up to 256 KiB; byte offsets at/past EOF are
empty with `eof=true`. Invalid digest/page parameters, missing objects, and
storage failures remain distinct. Python clients return `ArtifactPage.data` as
bytes, including binary data; see [artifacts](artifacts.md).

## Revision Binding

`command.catalog` and `session.views` return descriptors together with the
revision they were captured from. `command.invoke` and `action.confirm` require
that displayed `expected_revision`; missing values fail ingress and stale
values are refused before dispatch. Clients refresh the catalog/views and let
the user retry; no automatic mutation retry is permitted. Existing approval and
confirmation IDs retain their distinct durable meanings.

## Event Subscriptions and Recovery

A successful subscribe receipt is queued before any notification. Server
notification `session.frame` carries `{subscription_id, frame}`. The first frame
contains `{session, events}`; replay continues in bounded pages/events, followed
by `{kind: "event", session_id, event}` frames for newly committed events. There
is no whole-history allocation. `follow: false` replays through the captured
session tip and ends. `subscription.closed` identifies the ended subscription.

Every subscription has a 64-event credit window. Clients acknowledge only after
applying a frame successfully; acknowledgements must be monotonic and no later
than the sent cursor. Until credit is replenished the server pauses that
subscription, while other subscriptions and RPC calls remain usable. Queue and
message byte bounds apply in addition to event credit. This also bounds replay
into a slow client, independently of TCP buffering.

Clients resume using their own last applied per-session sequence, deduplicate
replayed events, and never advance from an unprocessed frame or a server's
watermark. A projection/read error sends a terminal error frame with safe
sequence/type/exception information; clients surface it and stop rather than
hot-reconnecting on a corrupt cursor. A retained `server_restart` frame shape is
reserved, with no current producer; it never authorizes skipping events.

A disconnected socket closes its subscriptions, not the core's running work.
In-flight operations finish under application ownership and persist their
results. A lost response or timeout is reported as `outcome_unknown`; clients
inspect session history instead of automatically resending the mutation.
Only event subscriptions reconnect automatically. Explicit session cancellation
continues through `session.cancel` and the core's durable interruption rules.

Current session frames contain committed facts. Future transient progress
notifications must remain distinguishable from durable history and must not
advance a session cursor or become required for recovery.

## Declarative Views

Plugins contribute presentation exclusively through eight bounded descriptors; clients never execute plugin-supplied markup or script:

1. `notice` — inline alert (`message`, `level` ∈ `info`/`warning`/`error`).
2. `markdown` — formatted markdown content.
3. `fields` — key/value rows (`FieldRow(label, value)`).
4. `choices` — option picker (`options`, `action`, `argument_name`); selection dispatches `{ "<argument_name>": <option id> }` to `action`.
5. `confirmation` — approval gate bound to a stored `request_id`; decisions go through `/confirm`, never a local claim.
6. `form` — multi-field editor (`fields`, `action`, optional `initial_values` and `load_action`); field types `text`, `multiline`, `integer`, `number`, `boolean`, with `required` validation. A `load_action` is only auto-invoked when the catalog declares that command with exactly the `read` effect.
7. `diff` — unified diff (`before`, `after`, optional `path`).
8. `status` — state badge (`label`, `value`).

Every view data kind carries an optional `style` object (`ComponentStyle`:
optional `tone` ∈ `default`/`info`/`success`/`warning`/`error` defaulting to
`default`, optional nullable `foreground`/`background` as `#RRGGBB` or one of the 16 ANSI names).
Absent or null style (or `tone: "default"` with no colors) renders the
client's built-in default; `ConfirmationRequest.ui_data` (a `confirmation`
view) styles the same way. Precedence: explicit colors > non-default tone >
`notice.level` (notice only) > client default. Colors tint only the owning
component's content and chrome accent — semantic cues (confirmation
allow/deny, diff `+`/`-`, focus, error markers) stay fixed, and unknown
tones/colors degrade to the default. RGB values render as given; ANSI-name
appearance may vary by client. SDK ingress rejects unknown tones, colors,
and keys, so clients never see raw CSS/ANSI/markup in `style`.

An unrecognized or malformed view is reported visibly; clients never simulate success.

## The Two Decision Gates

| Gate | Request fact | Resolution |
|---|---|---|
| Native tool approval | `core.approval_requested` carries the approval `request_id`, the batch/call identity, and the owner; the session parks in `waiting`. | `session.resume` with the exact `approval_request_id` and `decision`; the engine records `core.approval_decided`. |
| Plugin action confirmation | `core.confirmation_requested` carries the SDK `ConfirmationRequest` (`request_id`, `owner`, `command_name`, `arguments`, `ui_type`, `ui_data`, and optionally `expected_state_version`); `core.confirmation_decided` clears exactly that request. | `action.confirm` with the stored `request_id`, the decision, and the revision the client displayed. |

A request id from one gate is never sent to the other endpoint. Both are projected from durable facts, so a client restart or a server restart restores a pending dialog without the command being re-issued, and a replayed decided request never resurrects one.

## TUI Client

- Launched embedded against a direct in-process core (`CoreLocalClient`: no socket, same refusals and session-frame contract as the RPC arm) or remote with `--server`/`--token` (`CoreRpcClient`). Both implement the same internal transport contract; programmatic callers open either arm with the public async `voidcode.client.Client` (see the [SDK client quickstart](../../examples/sdk-client/README.md)).
- Optional arm abilities are declared, never inferred: each client
  exposes an immutable `ClientCapabilities` set. The local arm declares
  `embedded`, `model_switch`, and reasoning-effort switching; the remote arm
  declares none. Footer path shortening and `/model`/`/effort` switching use
  these abilities. Undeclared operations refuse visibly.
- Inline scrollback with a **commit-once ledger**: rows are committed to the native scrollback exactly once by the main loop, driven by a durable `last_sequence` cursor. Committed text wraps to terminal cell width without dropping long output; live input/dialog geometry remains bounded. Reconnects, follow polling, resizes, and session switches never replay or clear settled output; only the live region repaints.
- Renders conversational rows from the canonical transcript (`core.user_message`, `core.model_turn`, `core.tool_completed`/`core.tool_interrupted`) plus the direct `CommandResult` of core read-only commands such as `status` and `show`, which have no command event. Plugin and run/resume results remain event-projected; one formatter renders each result once, preserving multi-line output and falling back to JSON for data-only receipts. Every model- and plugin-provided string is escaped for terminal control bytes.
- User text is shown verbatim without role labels; thinking is muted, without a
  `Reasoning>` heading. System context, dispatch metadata, and child-session ids
  stay out of the chat view but remain in recorded history and model context.
  Explicit plugin notices and decision gates remain visible.
- Live plugin views mount and refresh automatically when available; editors
  still open only from direct live presentations, never historical replay.
  `session.views` remains an explicit CLI/RPC operation, not a TUI slash action.
- The default composer uses two horizontal rules with no vertical padding, prompt marker, or placeholder. Input grows with its content. `tui.border` also accepts `box` and `borderless`; `--no-border` selects borderless. The footer context uses the terminal default foreground for readability.
- Footer context row (server truth only): `workspace · [short session] · provider/model · effort · context · usage` (`no model` when unset; the effort segment hides when `reasoning_effort` is null — unknown, unset, non-reasoning, and numeric-budget configs show no marker). No run-state and no session id by default (`--show-session` adds the first eight id characters). The composer top border carries `<spinner> working` while a run is active (animating on the render tick; clean when idle); gates, errors, and transient notices render on separate rows below that `footer=off` never hides. Idle chrome carries no Attached/Created banners; `/status`, `/show`, and `/session` surface diagnostics and ids.
- Typing `/` opens command suggestions automatically; edits filter admitted
  catalog routes plus the exact local controls `/session`, `/new`, `/model`,
  `/effort`, and `/quit`, one namespace level at a time, without requests per
  keystroke. Suggestions show usage and description. Up/Down selects, Tab or
  Enter fills a partial command, and Enter submits an exact selected command.
  Tab on a parent enters its subcommands; Enter on a namespace without its own
  command does the same. Bare commands with required scalar arguments open a
  revision-bound form; explicit arguments retain structured parsing. Esc closes
  the popup without cancelling the run. Catalog refreshes update an open popup;
  dispatch still uses the displayed revision. Esc on confirmation submits an
  explicit deny.
- The core `help` command remains available by ID to CLI/RPC callers. The TUI uses inline command suggestions instead.
- `/session <id>` switches directly. `/session --include-archived` includes archived branches in the picker. `/session archive [id]` and `/session unarchive [id]` manage branch availability. `/session prune-plan [id]` and `/state-gc [spool-age-days]` preview offline maintenance. Local controls win exact slash-path conflicts while longer catalog paths remain available.
- `/model` in an idle embedded session opens a searchable list of shipped model IDs for configured providers. Selecting a row or entering `/model <provider/model>` updates the workspace model and invokes `reload` once. `/effort` lists admitted reasoning levels or sets one; the remote client shows admitted state and refuses switching. Numeric budgets remain valid backend configuration.
- All blocking client calls happen on worker threads; only the main loop writes rows.

### TUI footer and `health.model`

The footer reads the admitted generation DTO only — `GET /api/health` — refreshed on reconcile and on `core.activation_committed`. An edited-but-unreloaded `voidcode.toml` never displays. `health.model` is `{raw, provider, model, reasoning_effort, reasoning_levels, context_window}`: `reasoning_effort` is the supported level (clamped from config; `null` hides the segment), `reasoning_levels` the DTO's level list (`[]` when unknown, never null). Budget-backed tiers display their level name (high stays high, never `budget 16384`); wire fields and numeric budgets are not exposed. The workspace segment is the server's `health.workspace` (full path; `~`-shortening only when the arm declares the `embedded` capability), never the client cwd, so remote footers name the server workspace. Narrow widths degrade: drop usage → crop workspace → drop session → crop/drop workspace → drop context → `model · effort` → `model`.

## Typed Programmatic Clients

Start with the [runnable Python SDK client quickstart](../../examples/sdk-client/README.md) for local and remote setup, actual run receipts, explicit approval handling and transcript paging.

The public Python SDK provides `Client.local(workspace, state_dir=...)` and
`Client.remote(url, token=...)`, each an async context manager. Workspace-wide
operations live on the client; session-scoped operations live on its bound
`Session` handles, obtained by explicit creation or lookup. Results use the
same typed DTOs across arms; client refusals raise `ClientError` (including
the HTTP-equivalent status and machine-readable code; local client lifecycle
errors use status 0).

```python
from voidcode.client import Client
from voidcode.sdk import RunSpec

async with Client.local(workspace) as client:  # or Client.remote(url, token=...)
    session = await client.create_session()
    catalog = await client.command_catalog()
    result = await session.run(RunSpec(prompt="hello"))
    page = await session.transcript()
    while page.has_more:  # advance even when entries is empty
        page = await session.transcript(after_sequence=page.next_sequence)
```

Client contexts own outstanding operations and close subscriptions before
releasing their transport. Use `async with session.events(...)` even when
ending observation early; caller-owned asyncio cancellation and timeouts
propagate. Canceling an event consumer never cancels a run; canceling an
await is not a guarantee that submitted work stopped. Only an
explicit `await session.cancel()` requests that the core stop execution.
Context exit drains outstanding operations; do not blindly repeat a timed-out
mutation.

Event replay starts with a bounded head page, then ordered individual event frames.
The exact head size can differ between local and RPC clients. With `follow=False`,
replay (including a requested tail window) ends at the captured session tip;
subsequent commits are available from the last applied sequence.

History comes in one shape. Every session event carries the canonical `transcript`
projection (`TranscriptEntryWire | null`, OpenAPI `StreamEventWire`), the same
discriminated `{kind, body}` the `session.transcript` and `session.context` methods return
(`TranscriptPageWire`/`ContextHistoryWire`). `transcript: null` means genuine
bookkeeping only; a recognized conversation event that fails projection ends
the stream with a terminal `error` frame carrying sequence + event type +
exception class (never raw input). Clients stop on it without advancing their
applied cursor or hot-reconnecting. SDK `StreamEvent.from_payload` +
`parse_session_frame` own all session-frame decoding.

## Tool Icons

Each tool declares its own display identity (`Icon(glyph)` on
`ToolDefinition`; `None` means generic). The core snapshots the birth icon
as an `icon` key (`{glyph} | null`) on the `core.tool_intent`
`core.tool_completed`/`core.tool_interrupted` payloads, and projects it to
`TranscriptTool.icon` (`TranscriptToolWire.icon` on the wire, same
optional value). Clients render the recorded glyph — generic mark when
absent — and never map tool names to glyphs or re-resolve history from the
live catalog. No font detection is promised: UTF-8 proves bytes travel, not
that the font has the codepoint.

## Inline TUI Rendering & Command Flows

The TUI renders committed failures/interruption from durable events only, in transcript order. Run receipts update activity state without duplicating history; transport/admission failures without a run id display a local error. Failures show their reason once in history; terminal status never lingers in the footer. Esc cancels an active run (completion popups consume Esc first); idle cancellation is silent. `Ctrl+O` opens latest tool output, `Alt+I` attaches an image file, `Alt+V` attaches a clipboard image, and `Alt+R` removes a pending image. Ctrl+C clears an idle draft without arming exit; Up restores the text and folded pastes. On empty input, Ctrl+C arms exit for 1.5 seconds; a second Ctrl+C exits, including while a dialog is open. Ctrl+C does not decide an approval or confirmation. Ctrl+D quits on empty input and otherwise deletes at the insertion point. Submitting another prompt during a run preserves it as a draft and offers Esc to interrupt.

Run failures show `Error:` with the recorded reason once. Deliberate user/owner
cancellation is `Operation aborted`, not a provider error; limits show `Stopped:`
with their reason, while other interruptions retain their details. A provider
that cancels without a user stop is still an error. Terminal stream/projection
errors remain visible and stop the reader; reconnection never resends mutations.

Tool intent uses the declared icon and name, followed by at most two physical rows of compact JSON arguments. Successful results show at most eight physical rows, without a redundant success header. Omitted rows are labeled explicitly and `/show {"events":true}` exposes the recorded arguments/results. Tool errors remain complete; source partial/truncated bounds remain visible separately from the display preview. Streaming prose shares settled markdown geometry, without an extra spinner prefix. Completion popups follow selection in a six-row window; input space is reserved on short terminals.
Empty successful tool results add no `Done` row. Tool failures keep their complete
details without repeating the tool name already present in the compact header.

### Command presentations

Successful direct command receipts may carry a bounded `presentation` using
existing declarative view kinds. Interactive choices and forms mount under the
invocation's captured revision, session, and transport scope. Historical replay
renders the receipt (or passive presentation) without reopening interactions.
A later receipt must not overwrite a pending approval, confirmation, or newer
editor. Core command invocation and governed confirmation remain the
only mutation paths; UI presentations never authorize an effect by themselves.

### Prepared command input

`command.input` takes `session_id`, `name`, `expected_revision`, and optional
`arguments` (default `{}`), and returns `CommandInputSnapshot {revision_id,
presentation}`. It is a read, not invocation: preparation runs under strictly
read-only services and creates no command event. Only catalog commands
advertising `has_input` support it. Preparation validates supplied keys/types
against the command schema with top-level `required` removed, so bare `{}` still
opens required-field forms; unknown or wrongly typed arguments are rejected
before the handler runs. The public SDK exposes
`await session.command_input(..., arguments=...)`.

`CommandPresentation` may carry advisory `refresh_after_ms` (250..60000): only
presentations carrying it refresh, and only while their view is open. `Choices`
data may set `prepare_input: true` so a selection routes back to `command.input`
instead of invoking; markdown `ViewAction` may combine `prepare_input` with
`arguments` for read-only navigation (Back/Next page/Refresh). Catalog
descriptors may carry `default_shortcut` (canonical `modifier+...+base` chord,
e.g. `alt+a`). The TUI binds non-reserved, uniquely claimed chords; a collision
visibly disables the chord for every claimant. Plugins declare catalog
metadata, not raw keyboard callbacks or a separate keybinding registry.

A bare slash command uses this optional callback before schema-generated forms.
The UI captures session/transport/generation and a request serial, refuses a
mismatching returned revision, and ignores superseded replies. Editing another
draft or closing/replacing an editor invalidates its outstanding presentation;
a late accepted action may close only the exact editor instance that submitted.
Loading failures are visible, and no prepare failure falls through to invocation.
Explicit slash arguments use the declared `SlashEntry.argument` string field;
requiredness comes from its schema, and `hint` may replace the displayed
suffix. Prefix entries deliver the full remaining tail literally. Catalog
descriptors carry a strict tagged `entry` value (`slash`, `prefix`, or `null`);
obsolete syntax metadata is rejected. `session.views` and CLI `views` remain
explicit non-TUI operations.
