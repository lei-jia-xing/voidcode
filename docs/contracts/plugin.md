# Plugin contract

Read `info://plugin` for a runnable example and `info://services` for the
installed SDK signatures. This guide covers plugin configuration, activation,
execution and diagnostics.

- Registration: `src/voidcode/sdk/plugin.py` (`Plugin`); state: `src/voidcode/sdk/state.py` (`ModelState`, `JsonState`, `PluginStateStore`)
- Tool/command/services/views contracts: `src/voidcode/sdk/tools.py`,
  `src/voidcode/sdk/commands.py`, `src/voidcode/sdk/services/`,
  `src/voidcode/sdk/views.py`, `src/voidcode/sdk/invocation.py`
- Admission/activation: `src/voidcode/core/activation.py`,
  `src/voidcode/core/engine/reload.py`, `src/voidcode/bootstrap.py`, `docs/contracts/hot-activation.md`
- Runnable reference: `examples/tally-counter/` (one model tool + one user
  command + one view over shared session state)

## 1. Package layout and factory

A plugin is a Python package directory whose `__init__.py` exports
`create_plugin(config) -> Plugin`. The runtime loads it as `{id, root, config}`:
no manifest, no entrypoint string, no trust flag. Plugins are trusted code equal
to the application — not sandboxed. Bundled plugins load by default; anything
else loads because the user configured it or because it is discovered under
`.voidcode/plugins/<id>/` in the workspace (an explicit config entry, including
`enabled = false`, always overrides discovery).

An optional `plugin.json` next to `__init__.py` may carry display-only metadata
(`name`/`version`/`description`); it is recorded in the revision and shown by
`catalog`, and never participates in trust or admission decisions. A restart
imports the current source under the recorded configuration, as always.

The returned `Plugin` is the single truth about what the plugin registers:
tools, session-scoped `tool_source`, commands, providers, views, queries,
context, `FactObserver`, `run_start`/`run_end` lifecycle callbacks, grouped
`PreToolHook`, `PostToolHook`, and `ToolPolicy` registrations, state schema, migration/deactivation transforms, and
`close`.

The runtime refuses duplicate or missing tool/command/provider names, reserved
names (`reload`, the core command names, `core.*`/
`voidcode.*` command prefixes), and cross-plugin name collisions. Declare tools and commands with their handlers in the same module. The
registration creates the frozen `ToolDefinition`/`CommandDefinition` metadata
consumed by Core and clients.

## 2. Entry point and SDK-only rule

`create_plugin(config)` returns a `Plugin`. `config` is the plugin's own
configuration mapping plus one reserved key, `providers`: the core injects
the same resolved providers map (credentials, base URLs, extras) into every
factory. A plugin must accept and ignore `providers` unless it is one that
registers providers; it must never copy that map into state, events, views,
error strings, or digests. Plugins import only the SDK plus their own
third-party dependencies; anything core-shaped goes through
`PluginServices`. No private core import exists — bundled plugins use the
same public seam, so an author hits no ceiling they do not also hit.

### Model providers

Register a provider instance in `Plugin(providers=(provider,))`. Implement
`TurnProvider` (a name, explicit `configuration_mode`, and `propose_turn`);
`StreamableTurnProvider` additionally implements `stream_turn`. The
configuration mode is `"workspace"` if a provider requires an
admitted root `[providers.<name>]` entry, or `"independent"` if it
manages itself without such an entry. Native adapters still require their
configured endpoints and authentication where applicable. Independent means
no mandatory workspace provider configuration, not a waiver of adapter
authentication or Core's execution policy.

With the public typed SDK, a stream yields `ProviderDelta`,
`ProviderToolCallStarted`, `ProviderToolCallDelta`,
`ProviderToolCallCompleted`, and exactly one `ProviderDone`. Only the
completed call carries executable arguments and a stable native identity.
Raise `ProviderExecutionError` for failures (including cancellation), with
explicit retry information as appropriate; do not emit a successful terminal
receipt afterward. The Core alone settles durable state and governs tool
execution. `collect_provider_stream` and `provider_result_issue` expose
the same pure collector and terminal consistency check to provider authors
without a Core, network or private runtime imports.

When adapting `ProviderTurnRequest.messages`, preserve the given message roles
and native call identities. A `ProviderMessage` with `role="tool"` carries
Core's model-ready, projected text in `content`, not the bare
`ToolSuccess.output.text` (for example,
`{"status":"ok","tool_name":"counter","text":"7"}`). Forward this content as-is,
correlate it with the native call using `tool_call_id` and `tool_name` as the
provider protocol requires, and preserve `is_error` and image attachments when
mapping the provider's format. Projection may include clipping notices or
artifact references; do not unwrap the output or reconstruct a full
`ToolResult` from it. Deferred tool feedback may instead arrive as a labelled
user message, so respect the declared role.

For a no-credential deterministic external example, see
[echo-provider](../../examples/echo-provider/). `doctor` cannot verify a
custom adapter's own readiness offline without loading it; actual generation
admission verifies its registration and declared configuration mode.

## 3. Tools: effects, approval, read-only, schema, errors

Each tool declares `effects` (`read`, `write`, `execute`, `network`,
`spawn`, `session`), an argument contract (`args`), `replay_policy`,
`path_argument_keys`, and optionally `icon` (`Icon(glyph)` from
`voidcode.sdk.icons`). The icon is the tool's own display identity: `glyph`
is the mark clients render (plain Unicode text, NerdFont PUA allowed; empty
means "render nothing"). Omit `icon` and clients show their generic tool mark.
The core snapshots the birth icon into the tool intent/result events
and `TranscriptTool.icon`; history keeps that value across reloads and
removals, never re-resolving from the live catalog. Icons never enter
provider function schemas. The core validates the model's
arguments against the registered schema before dispatch; a schema failure is
`"tool arguments failed the admitted JSON schema"`, never a handler call.

- **Approval**: `READ` and `SESSION` never need approval in any mode.
  `WRITE`/`EXECUTE`/`SPAWN` wait under `ask`; `write` auto-allows
  `READ`+`WRITE`-only tools; `yolo` auto-allows all.
- **Read-only**: refuses `WRITE` and `EXECUTE` outright (stronger than
  `yolo`, checked first). `READ` and `SESSION` stay available;
  `SPAWN`-only stays available because a restricted owner may only spawn a
  child that inherits the restriction. A tool whose lease declares
  `SESSION` keeps staging state/events/budget/continuations under a
  read-only lease; other leases lose that staging.
- **Replay**: `safe` only for pure reads; anything mutating is `never`
  (default). A crashed-then-recovered mutation is never re-executed.
- **Whole-tool effects**: effects are declared per tool, never per operation.
  A tool that mixes operations with different external reach declares the union
  of everything any operation may do. Examples: `find` literal mode is
  model-free `READ` while auto mode also makes one `NETWORK` judge call;
  `lsp` uses Core's read-only supervised service primitive
  (`spawn_query_service_process`), so all `lsp` operations stay pure `READ`
  (`rename`/`codeAction`/`willRenameFiles` return previews only). Per-operation
  effect semantics are future SDK design, not implemented.
- **Input errors**: return `ToolFailure(tool_name, error, output)` with a
  plain message — never raise for bad input, never invent a placeholder
  success. Use the typed SDK results (`ToolSuccess`/`ToolFailure` with
  `TextOutput`/`EmptyOutput`/`AttachmentOutput`); results cross only the
  storage/HTTP boundary as strict JSON (`sdk/codec.py`), never a plugin RPC.

### Typed function registrations

A plugin declares a tool or command by decorating its handler. The argument
model is the one source for both the admitted JSON Schema and the typed input
decoder; there is no base class, duplicate definition, or imperative registry.
`Arguments` is the strict, frozen Pydantic base (`extra="forbid"`, no coercion).

```python
from pydantic import Field

from voidcode.sdk import Arguments, Plugin, TextOutput, ToolEffect, ToolSuccess, tool


class EchoArgs(Arguments):
    text: str = Field(min_length=1, description="Text to echo.")


@tool(name="echo", description="Echo one string.", args=EchoArgs, effects={ToolEffect.READ})
def echo(args: EchoArgs, *, context, services):
    return ToolSuccess("echo", output=TextOutput(args.text))


def create_plugin(config):
    return Plugin(tools=(echo,))
```

The decorator returns the immutable registration, not a callable to invoke
outside Core. Commands use `@command(name=..., description=..., args=...)`
with a handler `(args, *, invocation, services) -> CommandResult`. A stateful
factory may register a bound handler with exactly the same API:
`tool(name=..., description=..., args=Args)(runtime.handle)`. The factory
returns all registrations together in `Plugin`; it does not maintain a mutable
registry. Always declare explicit effects for mutating tools or commands.

Use `NoArguments` for an explicitly empty object, or a Pydantic
`TypeAdapter` for a discriminated union. Dynamic externally supplied JSON
schemas (for example MCP projections) use `args=JsonArguments(schema)`;
the effective schema is validated by Core before invocation and the handler
receives the owned argument mapping. For a deliberate typed contract with a
different public schema, `ModelArguments(AdapterOrModel, schema=...)` keeps
that schema and the typed decoder in one declaration. Do not create a second
schema override on the handler; the admitted definition is frozen and bound
to its argument contract.

### Session-scoped dynamic tools

`Plugin.tool_source` is a passive callback registered with the generation. Core
invokes it under a read-only, internal-work-free lease while composing each
provider dispatch. It returns `ToolContribution(tool, target_id)` values; the
tool carries an ordinary `ToolDefinition` and `invoke` handler. The callback may
read owner state/artifacts through `ToolSourceServices`, but must not perform
network/process work or mutate state. Discovery that needs external effects
belongs in an ordinary governed tool or command.

Core combines static and contributed tools, validates schemas and rejects
name collisions. Tool names must use 1–64 portable characters
(`A-Za-z0-9_-`). The model, SDK lookups and `tool://` readers share the
bindings selected for a native batch. Session scope, the caller's captured
scope and read-only restrictions all apply. Outside a batch, the first catalog
read in a callback resolves the bindings for that callback and its readers.
A child granted a tool name resolves the target in its own session.

Tool intents pin the owner, target and definition digest. An approval cannot
authorize a replacement binding under the same name. MCP uses this contract
to project remote tools after `mcp_discover`.

With `ToolDefinition.deferred=True` and an admitted `tool://` reader, the model
initially sees a stub linking to `tool://<name>`. A complete documentation
read visible to the model records the binding digest in the completion event.
Partial, truncated and requester-only results leave the stub in place. Subsequent dispatches
advertise that binding in full, including after a restart. Changing the target
or definition requires another read. Without a reader, Core advertises the
full definition immediately. All calls use the full schema and governance rules.

The model receives `TextOutput.text` as the authoritative selected page, not
another copy of its `ToolBody`. The complete structured result is recoverable
through the core-owned `result_reference`; the core publishes it before omitting
even a small machine body. A recovery `OutputBounds.reference` does not replace
selected text or reset its page cursor. For structured-only model data use
`EmptyOutput` plus the body. For intentionally out-of-line textual content use
`EmptyOutput` with a typed textual `ArtifactReference` and a separate summary in `presentation`.
Use streaming artifact publication for chunked sources; see [artifacts](artifacts.md).
The core pages explicitly referenced text, JSON, XML, and JavaScript bytes under
the existing model allocation; it does not relabel the stored media type.

The same budget distinction applies to child joins: only a committed user or
owner cancellation is `cancelled`; interrupted results retain their actual or
unknown stop cause. `ChildOutcome.budget_exhaustion` carries optional typed
`BudgetExhaustion` data from the exact run's committed stop/fact. A recoverable
budget pause remains interrupted and is not a terminal child fact; consumers
must not infer its fields from current counters or acknowledge it as completion.

### Foreground compositions

A tool can park a multi-step action with
`services.suspend_foreground_composition(CompositionDraft(action="collect", payload={"id": "a"}, tool_allowlist=("read",)))`.
Core validates the envelope and gives the plugin's foreground driver an immutable
`context.draft`. The plugin validates its own action and payload. Omit the
allowlist to inherit the caller's scope or use `()` to forbid nested calls.

Use `context.invoke` for a step that needs services. Wait for a nested tool with
`context.wait_tool` outside that step, then call `context.stage_terminal` once
with the result for the parked tool. The eval plugin owns its cell and namespace
format. MCP uses the same contract for elicitation.

### Hook registrations and run lifecycle

Hook selection and authority metadata belong to the handler registration, never a
second `Plugin` field. `match` defaults to `("*",)` (exact tool names or the
literal wildcard); `effects=None` admits every declared effect, or a nonempty
tuple filters calls sharing any of those effects. A plugin registers at most one
pre-hook, post-hook, tool policy, and fact observer. Core attaches the owner id.
These constructors accept functions, closures, or bound methods without a
separate extension class or mutable event registry.

`Plugin(run_start=handler, run_end=handler)` registers per-run notifications,
not session lifetime events. Each receives `(lifecycle, context, services)` and
returns `str | None`, a durable note rather than a control decision. `run_start`
occurs before the first provider dispatch; `run_end` is part of the terminal
commit, including failures and interruptions. `RunLifecycle.phase` is `start` or
`end`. A resumed run never executes a previously recorded phase again. The
current catalog advertises `run_start` and `run_end`; the append-only journal's
historical `core.hook_invoked.kind` values `session_start` and `session_end` are
intentionally unchanged so existing receipts retain their deduplication identity.
They are not SDK or configuration aliases.

### Tool interception: pre-tool rewrite and post-tool replacement

Declare `Plugin(pre_tool=PreToolHook(handler, match=("write",), effects=(ToolEffect.WRITE,)))`.
The handler receives `(intent, context, services)` and decides whether a call may run:
return `None` to allow, a string to deny with that reason, or — only when the
registration declares `mutating=True` —
`ToolRewrite(arguments)` to replace the call arguments (never the tool). Gates chain
in registration order; later gates observe earlier rewrites (earlier gates are not
re-asked after a later rewrite — a gate whose invariant a later rewrite could break
should re-check it in its own decision). A rewritten call is
re-governed before it may execute: input-schema validation, read-only policy, and
approval resolution all run on the effective arguments, and the approval dialog asks
about the effective call. The durable intent event records the original call, the
effective call, and each rewriting owner; result events keep `call` as the original
request (the identity batch validators match) with `effective_call` alongside.
Rewrites must be idempotent: after approval the gate is re-asked deny-only over the
already-rewritten call, where a rewrite returning the current arguments is a no-op
and any different result denies the call. A non-mutating gate returning a rewrite, and
any gate failure, denies fail-closed. Mutating gates are skipped under read-only/plan
(recorded as `core.hook_skipped`).

Declare `Plugin(post_tool=PostToolHook(handler, match=("read",)))` to observe a
successful result before it becomes durable. The handler receives `(outcome, context, services)`. Returning a
string appends a note; returning `ToolOutputReplacement(output)` replaces the output
the model reads. Hooks chain: each observes the current output, including earlier
replacements. The replacement type structurally cannot carry the tool body, `changes`,
`result_reference`, or output bounds — those audit fields stay exactly as produced —
and the core additionally rejects a replacement whose bounds differ from the produced
result; a rejection is recorded as a visible note on the result and the produced output
stands. When a replacement is applied, result `coverage` is marked clipped (coverage
claims the model saw those bytes; a replacement may have withheld them). Applied
replacements are attributed durably in the result event's `hook_transforms`.

`Plugin.context_transform(segments, context, services)` may rewrite the dynamic
context window: it receives only the `cache_scope="dynamic"` contributed segments
(`DynamicContextSegment` values) and returns their replacement tuple, or `None` to
leave them unchanged. Transforms chain in registration order, each seeing the previous
replacement. The static system prefix is unreachable by construction — it is assembled
separately and never enters the transform input — so prompt-cache stability cannot
regress. A transform failure (or malformed return) falls back fail-closed to the
untransformed window, records one durable `core.hook_invoked` event (kind
`context_transform`, attributed to the failing owner) per logical turn, and tells the
model via steering that the window was sent untransformed. Durable history and
continuation/wakeup messages are never transform inputs.

### Tool policy: replacing the approval decision

A plugin may declare `Plugin(tool_policy=ToolPolicy(handler, match=("write",)))` — the
generation's single tool policy (admission refuses a second one). It receives a
`ToolPolicyIntent` (effective call arguments, the admitted `ToolDefinition`, the
tool's owner, the restrictive stance, and `phase` — `"initial"` or the
post-approval `"resume"` re-ask) under a hook lease, and returns exactly one
`ToolPolicyAllow`, `ToolPolicyDeny(reason)`, or `ToolPolicyAsk(question,
preview=None)`. The registration owns `match` and optional `effects` like a
pre-tool gate. A failure or malformed return denies fail-closed.

Order per call: schema validation and restrictive-stance denial (core) →
pre-tool gates → tool policy → execution. The policy replaces only the core
*approval* decision for matching tools: `Allow` runs without the approval park
even under `ask` mode; `Deny` reports the reason to the model; `Ask` parks
through the same durable approval machinery (payload carries `policy_owner`,
`policy_question`, and `policy_preview`) — a core session grant never
short-circuits a policy `Ask`; it is offered to the ruling as
`intent.grant_satisfied`, and only the policy itself may allow on its basis.
An unattended run refuses it with the typed unsupported failure. Native tools
(such as `reload`) are exempt: the policy never rules on them, so their core
approval and candidate pinning always apply. On resume after the user allows, the policy is re-asked
deny-only (`phase="resume"`): `Deny` — or another `Ask` — refuses the call.
With no tool policy admitted, the configured `approval_mode` decides as before.
The policy lease observes only (`get_state` reads included); it cannot stage
state, start work, or park anything itself — parking is the core's.

## 4. Commands: revision binding, busy gate

Commands declare `entry`, `default_shortcut`, `effects`, and `busy_gate`. A
`SlashEntry` with an empty path derives its slash tokens by splitting the
canonical ID on dots; set `path=("goal", "set")` to declare a different path.
Its optional `argument` binds natural trailing slash text to a string field,
and `hint` overrides the help suffix. A `PrefixEntry` uses one printable ASCII
punctuation character other than `/` or `@`, a semantic `label`, and a required
string `argument`. Prefixes are exclusive across admitted commands. Set
`entry=None` for commands without a public text route.

Commands declare their argument contract with `args` on the same
`@command(...)` registration as their entry and effects. The model or explicit
JSON argument contract supplies the admitted schema. CLI/RPC
invocation and persisted facts retain the canonical ID (`goal.set`), while
clients render declared slash paths such as `/goal set`. There is no client-side
command table or dotted slash alias.

- `expected_revision` is REQUIRED and must equal the catalog revision the
  client displayed; a mismatch is a visible stale error with no side
  effect. An omitted revision is an error, never "current".
- `busy_gate: true` refuses while the session is busy.
- Unknown command names raise `Unknown command`; schema failures return a
  `CommandResult(status="error")` naming the schema violation.
- `default_shortcut`, such as `alt+a`, is declarative catalog metadata, not a
  keyboard callback. The TUI binds a uniquely claimed, non-reserved chord;
  conflicts bind nobody and name every claimant.

All commands follow the same effects/read-only rules: there is no command
trust classification and no read-only exemption for particular commands.
Commands have no approval-mode, pre-tool-hook, or tool-allowlist gate; a client
invoking a command is the consent boundary. A command may set
`preserve_cancelled_result=True` to keep its own explicit cancelled error result
and staged events; the default discards a cancelled command's partial/paid body.
A command whose external side effects are idempotent may set
`retry_state_conflict=True`: a lost owner-state CAS re-runs the handler from a
fresh state read (bounded), instead of returning a commit failure to the client.
Do not declare it for a handler that cannot safely repeat its calls.
`actor="client"` is the ordinary command provenance; `actor="user"` appears
only on an accepted confirmation's re-execution, as explicit-decision provenance.

## 5. State: scopes, CAS versioning, schemas, migration

`get_state(scope)` returns `(payload | None, version)` for `session`
(default) or `workspace` scope; `replace_state(payload,
expected_version, scope)` stages an optimistic replacement and returns the
new local version. Exactly one future version per lease: a second write in
the same lease must target the version the first published, and a version
that no longer matches the store is a `state CAS conflict`. Staged state
commits atomically with the invocation's events and receipts.

Conventions that keep state debuggable:

- For ordinary typed state, declare its persisted fields once as a Pydantic
  model and register `state=ModelState(version=1, model=Counter, empty=...)`.
  Use strict, frozen models with complete persisted fields. The same codec
  validates staged writes, startup/reload state, and fork transforms. A
  missing row (`None`) is the legitimate first-run case; only then is the
  explicit `empty` factory used. Reading the default never stages a write.
- Bind the declared state to one scope with
  `store = COUNTER.bind(services, scope="session")`, then
  `record, version = store.load()` and
  `store.save(new_record, expected_version=version)`. The row's CAS version
  comes from disk, not the model's schema version; it is never fabricated or
  retried by `save`. An explicit `store.update(pure_transform)` retries a pure
  state change on CAS conflict, not a command, tool, or external action.
- For existing raw or dynamically shaped records use
  `state=JsonState(version=1, schema=...)` and optionally the same
  `PluginStateStore` with explicit `parse`, `serialize`, `empty`, and `scope`.
  The default is `JsonState(version=1)` with no schema. Startup, reload,
  adoption and rewind check stored rows against the admitted owner's version
  and its declared contract. A mismatch in either direction refuses the
  operation and leaves stored rows intact. No implicit state migration occurs.
- Deactivation is pure: `prepare_deactivate(payload, scope, scope_key, tip)`
  (arity 4) runs in the current runtime for owners the candidate drops. A
  dropped owner that declares no transform has no state contract: its
  historic rows are preserved unchanged and ignored, never read by the
  dropped plugin. A declared transform that fails refuses the switch
  visibly. See `docs/contracts/hot-activation.md` for the full transaction.
- Root-session fork state preparation is also pure:
  `prepare_fork(payload_at_cut, fork_context) -> Mapping | None` (arity 2)
  runs during `rewind_plan` / `rewind_session` against each session-scoped
  owner's `session_state_history` snapshot at `fork_context.through_sequence`.
  Returning a mapping installs the transformed state on the derived fork
  (version `1`); returning `None` omits the state from the fork; omitting
  `prepare_fork` restores the pre-cut snapshot verbatim.
- `Plugin(observer=FactObserver(handler, kinds=("invocation_finished",)))`
  subscribes a handler and a nonempty tuple of typed fact kinds together.
  See [Facts](facts.md) for the complete list and delivery contract.
- Hook leases observe only (`get_state`, event reads, usage, budget,
  `tool_definition`, artifact reads): staging anything is refused loudly.

## 6. Configuration, revisions, activation

- External sources are configured per plugin id in `voidcode.toml`
  (`plugins.<id>.path`, resolved relative to the workspace). Bundled ids
  need no entry: they are enabled with an empty configuration by default.
- Validate `config` in `create_plugin`. The SDK helper `strict_plugin_config`
  rejects unknown keys and strips the injected `providers` and `model_roles`
  keys unless the factory explicitly requests them. Parse field values before
  returning the registration. A factory exception refuses admission.
- The admitted generation is the revision: an opaque UUID names the recorded
  config/composition, with the private snapshot digest remaining for config
  integrity. A restart imports the *current* source with the *recorded*
  configuration.
- The user command `reload` switches an idle session without starting a model
  turn. The native tool `reload` stages a request and the same run continues
  after the current batch. A crash requires explicit `resume`. See
  [reload and recovery](hot-activation.md) for approval and transaction details.
- To remove a plugin, disable it via `reload` on the old running
  core first so its real `prepare_deactivate` runs, then adopt the new
  generation; a disabled owner's historic state rows may remain.

## 7. SDK service scopes and contracts

Loaded plugin Python runs with the application's full authority — not a sandbox.
`PluginServices` is the scoped API surface the core passes into each callback:
state, events, continuations, delegation (`spawn_child`/`join_child`),
window projection, scoped restrictive overlays (an owner-scoped active read plus
tighten/revoke), reads,
budgets, usage, `model_query` (one tool-free turn), processes, and
artifacts. Callbacks receive lease-scoped services only — never arbitrary
core access, never a sibling plugin's state, never an unrestricted store
scan. Own state stays owner/scope-bound; session or descendant history reads through typed
`read_session_history` / `read_child_history` return bounded Markdown `HistoryPage` (parent,
sibling, and unrelated sessions are refused).
`read_session_history(..., page_bytes=8192)` requests a smaller page than the
default 40 KiB bound; continue with the returned sequence/UTF-8 offset cursor,
never reconstruct a cursor from trimmed display text.
- `services.session_info().fork_origin` returns a `SessionForkOrigin` for a
  rewound session, or `None` if it has no rewind source. Its `source_session_id`
  identifies the immediate source and `through_sequence` is the inclusive cut.
  Zero means the branch kept no source events. Delegation is tracked separately
  by `parent_session_id`.
- `services.read_events(include_payload=False)` reads up to 200 event headers
  without fetching their JSON bodies. With payloads enabled, the page shares
  a 64 KiB budget. Events too large for the remaining budget carry
  `payload_truncated=True` and the original size. Smaller subsequent events
  can still fit.
- Cross-plugin descendant monitoring uses `list_descendants()` and the typed
  `DescendantNode` projection, not a concrete delegation-plugin import.
  `cancel_descendant_subtree(target, expected_run_id=...)` is a mutating,
  run-bound operation; use a durable confirmation for a user-facing cancel.
  Scope, race receipts, and explicit-null unstarted nodes are defined in
  [agent collaboration](agent-collaboration.md#subagent-monitor).
- `services.query(name, arguments)` asks another plugin a read-only question.
  A handler may return `None` for a missing resource. An absent handler raises
  `QueryUnavailable`. Catch only that exception when provider absence is expected.
  Query handlers must be read-only.
- `services.list_tools()` returns full definitions of visible tools, including
  dynamic and deferred tools. `tool_definition(name)` and `tool_owner(name)`
  return the same binding's definition and owner. The owner is the plugin id
  or `"core"` for reserved tools. Both methods return `None` for hidden or unknown
  names. `tool_definition_status(name)` distinguishes `"visible"`, `"invisible"`
  (admitted but hidden) and `"unknown"`.
- `list_commands()`, `list_providers()`, `list_views()` and `list_queries()`
  enumerate the other admitted capabilities. `list_observers()` and
  `list_hooks()` report fact subscriptions and hook declarations by owner.
  `config_summary()` returns the revision's effective execution configuration
  with secrets excluded. `services.trace()` returns the calling session's spans.
- To install a new plugin, write its package and use the native `reload`
  tool or client command. Check the resulting catalog through `tool://`.
- **Resource readers** each register one scheme through `Plugin.resource_readers`.
  For example, `ResourceReader("memo", read_memo, detail="Read a session note.", enumerate=list_memos)`
  registers read and enumeration. `resource_capabilities()` includes every
  admitted reader, even one with only a read handler. Supplying `enumerate`
  or `search` advertises that operation. Declare `line_paging` and
  `byte_paging` when supported. Set `inventory_uri` to a readable starting
  point in the same scheme when one exists.
  - Handlers receive `ResourceReaderServices` on a read-only lease that binds
    the registering owner to the caller's session, workspace, revision,
    visible tools and cancellation. `get_state` reads the owner's state.
  - Unknown schemes raise `ResourceUnavailable`. An admitted reader with a missing
    package, executable or grammar raises its subclass `ResourceDependencyUnavailable`
    with an actionable message. The files tools surface it as an environment
    diagnostic with reason `resource_dependency_unavailable`. Unsupported operations raise
    `ResourceUnsupported`. Return `None` for a missing resource or scope and
    an empty page for an existing scope with no results. Malformed responses
    raise `ResourceContractError`. Backend failures propagate to the caller.
  - `read_child_snapshot(child_session_id)` exposes only a visible descendant's current `DescendantNode`, its latest eligible committed output, and the newest committed terminal fact's exact `TerminalRunCapture` (run id, the fact's event sequence, status, capture kind, reference/preview, and capture causes). `terminal_run` is not filtered by eligibility and may name a different run than `latest_outcome`; its diagnostics are never attached to a prior publication. Nonexistent and out-of-scope ids both return `None`; reads never join, acknowledge completion notices, send, cancel, or replay work. Inline committed output is materialized as a deduplicated immutable text artifact for normal resource paging; the child fact and join result remain unchanged.
  - `list_processes()` and `read_process_output()` are scoped to both the reader owner and caller session. `ResourceProcessStatus` omits backing paths; output is a bounded `ProcessOutput` whose captured-file `eof` is independent of `running`. The resource view has no process-control method and does not bind a service to read cancellation or stage process effects.
  - Agent output pages continue through immutable `artifact://` references. Process output is a bounded page of currently captured bytes; its offset is relative to the captured stream and `eof` means the current captured end, independent of process liveness. Readers never return private writable spool paths.
- Enumeration/search callbacks use bounded typed request/page contracts:
  request `limit` is at most `MAX_RESOURCE_PAGE_ITEMS` (200), each result page
  has at most 200 entries/matches, and aggregate UTF-8 bytes across URI,
  label, and match-text fields must not exceed `MAX_RESOURCE_PAGE_BYTES`
  (`TOOL_OUTPUT_BYTES - 4096`, currently 47,104 bytes). Request URI/pattern
  strings share that byte cap. Honor smaller request limits; when more results
  remain, return a `next_offset` strictly greater than the request's offset.
  Core rejects oversized pages and non-advancing cursors.
  - `enumeration_page(request, entries, apply_pattern=True)` filters URI suffixes
    before paging. A sequence reports the filtered count by default. A lazy
    iterable consumes at most one additional match and leaves the count unknown.
    Use `ResourceEnumRequest.matches(uri)` to filter earlier during discovery.
  - A reader that skipped part of its scope can supply `partial_reason` on
    enumeration or search pages and in `render_text_resource_page` or
    `render_text_window_page` (up to 512 UTF-8 bytes). The files tools show
    that reason even with zero matches. Keep `next_offset` for an actual next
    page. The `search_page` helper marks partial searches as truncated.
  - `ResourceSearchRequest.matching_lines(text, caller, uri=..., start=1)`
    accepts a string or an iterable of lines without terminators. It respects
    literal, regex and case options and checks cancellation. Pass the combined
    iterator to `search_page` once per scope. Use `request.compile_pattern()`
    to apply the same matching rules to index entries.
  - Readers with `search_path_filter=True` accept `include` and `exclude` glob
    tuples on `ResourceSearchRequest`. Match workspace-relative paths before
    discovery limits and pagination. Exclusions win. The patterns share the
    request byte cap. Other readers reject filters with `ResourceUnsupported`.
- Managed service processes (`spawn_service_process` + `write_process` /
  `read_process_output` / `cancel_process` / `list_processes`) run in their own
  foster-owned session group (never the core's group) and stop at runtime
  retirement/swap or owner shutdown —
  the shape for a language server or other interactive helper. Detached
  `spawn_process` jobs keep their own groups and are owned by the
  Core-lifetime `ProcessHost`, which every runtime generation shares: a reload
  keeps them listable, readable, writable, and stoppable, while `Core.close()`
  is the owner shutdown that stops them. Their logs use the stable
  `state_dir/process-spool` root, and exited entries are retained only up to a
  small per-owner/session cap.
  `live_stdio=True` enables `open_service_process_transport(process_id)` and
  copies stdout to the private log by default. Set `persist_stdout=False`
  with live stdio to receive bytes only through the transport. Stderr stays
  available through `read_process_output`. Opening the transport binds the
  service to the current invocation's cancellation lease. `read(size)` blocks
  until data, EOF or close. `read(size, timeout_seconds=seconds)` accepts a
  finite nonnegative timeout. Zero polls immediately. Timeout raises
  `TimeoutError` and leaves the stream open. Lease cancellation during a timed
  read raises `concurrent.futures.CancelledError`. EOF and close return `b""`.
  Closing unblocks live readers and closes stdin. Core continues draining stdout.
  Poll `ToolContext.abort_signal` and cancel explicitly; never retain a
  `PluginServices` object past its invocation.
  Use `spawn_query_service_process` for a generation-owned service that
  can operate with a read-only filesystem profile. When a sandbox is
  configured, the extension prepares a read-only policy without extra writable
  roots for both `run_query_process` and `spawn_query_service_process`. Keep user-visible
  effects on the invoking tool. For example, the [browser plugin](../../src/voidcode/plugins/browser/README.md)
  declares `EXECUTE` and `NETWORK` for page interactions.
- Sessions retain append-only facts. Rewind creates a derived branch and
  preserves the original session. The `read_only` and approval rules apply
  to declared effects. Operating-system isolation requires a sandbox.

## 8. Executable diagnostics

Run these in order; each step's failure names the layer at fault.

1. **Factory smoke** — import the package and call
   `create_plugin({"providers": {}})` directly: leftover imports,
   definition errors, and strict parsers rejecting the reserved key all
   surface here with no core. Hook registration shapes and subscriptions are
   validated by their constructors; callback arity and duplicate policy
   ownership are checked when the runtime loads the registration catalog.
2. **Catalog** — `voidcode rpc catalog` (plus `--workspace`/`--state-dir` as
   needed). Admission failures print the exact refusal: missing source,
   factory error, unknown config key, reserved-name or cross-plugin
   collision.
3. **Command smoke** — `voidcode session new`, then `voidcode rpc invoke <sid> <cmd>
   --arguments '{...}' --expected-revision <rev from catalog>`. Stale
   revision, busy session, missing client capability, schema failure, and
   read-only denial each return their own message; handler input errors
   come back as `status: error` with the plugin's own text.
4. **Model-tool smoke (no paid call)** — point the workspace `model` at the
   loopback provider (`tests/provider_loopback.py:
   OpenAILoopbackServer` + `openai_response`) and `run` a prompt that
   drives the tool; assert durable behavior (committed state, completion
   event, second dispatch billed), not message wording
   (`tests/integration/test_tally_example.py` is the working template).
5. **Views** — `voidcode rpc views <sid>` renders every contributed view under one
   captured revision; a failing view degrades to a `notice` naming the
   view, never a missing payload. Register with `@view(name="status")`;
   the handler receives `session_id, services` and returns typed
   `ViewContent("Count", StatusViewData("Count", "2"), placement="statusline")`.
   Core stamps owner and name from the admitted registration, including on a
   render failure. A view selector is its owner-qualified name (an explicitly
   qualified registration such as `goal.details` is not prefixed again). The same typed
   data can be used for command presentations with `present(title, data)`.
   Clients decode the wire with strict `from_payload` constructors
   (`NoticeViewData` … `StatusViewData`, `PluginViewDescriptor`,
   `ViewsSnapshot`, `CommandCatalog`, `CommandDescriptor`,
   `ConfirmationRequest`) or `parse_view_data(view_type, descriptor.data)`.
   Use an optional typed `ComponentStyle` on the data, e.g.
   `StatusViewData("Count", "2", style=ComponentStyle(foreground="#12ab34"))`.
   Highlight names map to the client's theme; explicit #RRGGBB / ANSI-16 colors
   override the group; no raw CSS/ANSI/markup. For composable declarative layouts,
   build `UiViewData(ui.col(...))` using `voidcode.sdk.ui` (`col`, `row`, `panel`,
   `text`, `span`, `badge`, `key_hint`, `progress`, `spinner`, `kv`, `bullets`,
   `table`, `markdown`, `code`, `diff`, `when`). The existing bounded,
   JSON-safe presentation contract applies. `ViewContent(placement="statusline", ...)`
   targets the statusline. Dispatch semantics live in `choices_dispatch`,
   `validate_form_submission` (native numeric prefill accepted; typed strings validated strictly), and
   `is_read_only_load` (load runs only when the catalog command declares exactly the `read` effect).
6. **Durable truth** — `voidcode session show <sid> --events` (no config/runtime/revision
   needed) and the SQLite store (`plugin_state`, `core.tool_completed`,
   `core.command_completed`) confirm what actually committed.

Common refusals and their fixes:

| Message | Meaning | Fix |
|---|---|---|
| `displayed catalog revision ... is stale` | catalog from an older generation | refetch catalog, retry |
| `read-only policy denies` | WRITE/EXECUTE under restriction | lift policy or fix the declared effects to match what the tool does |
| `state CAS conflict` | concurrent writers / stale version | re-read, re-apply, retry |
| `state copy failed <id> state_schema` | stored state vs declared schema | migrate or fix schema |
| `downgrades are not supported` | candidate below stored version | ship a forward migration |
| `hook leases cannot ...` | hook tried to stage/start work | move the write to a tool/command/observer |
| `FactObserver must subscribe to at least one fact kind` | empty observer subscription | supply a nonempty `kinds` tuple, or omit the observer |
| `invalid observed fact kind` | typo in `FactObserver.kinds` | use a kind from the typed [facts contract](facts.md) |

### Interactive command results

A successful `CommandResult` may include `presentation=present(title, data)` using the same bounded, typed view data as plugin views. Use `ChoicesViewData`
for selectable lists, `FormViewData` for editing, and `MarkdownViewData`, `FieldsViewData`, or `StatusViewData` for readable details. The discriminator is derived from the payload type. `view_data_bytes(data)` reports canonical encoded size for paginated views. Keep `output` as the human receipt for CLI/history consumers.
Presentations cannot carry confirmations: governed confirmation still uses
`ConfirmationRequest` and its durable request id.

The TUI mounts interactive presentations only from a direct command reply,
bound to the revision used for that invocation. Historical events retain the
presentation as a fact but must never reopen an interactive dialog on replay.
An unavailable or stale action is a visible failure, never an automatic retry
under a new revision. Rendering a form does not execute its action; submission
uses the normal command validation, effects, and confirmation path.

### Prepare command input without executing it

A command may provide an optional `prepare_input` callback on its registration:
`prepare_input(invocation, services) -> CommandPresentation`. The admitted catalog
sets `has_input` only when this callback is present. Bare slash input requests `command.input`
and mounts the returned presentation; explicit arguments continue directly to
normal invocation. CLI/RPC `command.invoke` still requires valid arguments.

Preparation runs under a fresh read-only lease with the caller's workspace,
session, and captured revision. It cannot stage state, events, continuations,
processes, or other service mutations. It produces no command-completed event.
A form/choices presentation must target the preparing command itself. A missing
capability, malformed result, handler error, and an empty candidate set remain
distinct. Empty choices are valid, including a mounted live roster waiting for
new work; use a notice when no interaction is needed. Failures surface.
Every presentation remains bounded by the existing view-data byte limit.
`command.input` can carry partial `arguments`. Supplied keys and types are
validated against the command schema, with only its top-level `required`
removed; normal invocation still requires the complete schema.
`CommandPresentation.refresh_after_ms` (250..60000) requests advisory refresh
only while that view remains open. Refresh must preserve its captured revision,
navigation arguments, filter, stable selected id, and viewport; it must not
invoke the command, consume notices, or replace an active approval/form.

Text form fields may declare `options` as a sequence of `ChoiceOption(id, label)`.
`None` means free text; an explicit option list restricts the submitted value to
one of its ids. Required fields still require a selection, optional untouched
fields remain absent, and labels never become submitted values. The TUI supports
Left/Right/Space selection. The final action still
passes through the command schema, effects, busy policy, and confirmation gate.

`SlashEntry.argument` names a declared string property. Clients map natural
slash trailing text to that field, with requiredness taken from the schema.
`hint` overrides the displayed suffix, and `hint=""` hides schema fields from
the usage line. A tail beginning with `{` remains structured slash input.

`PrefixEntry.argument` receives the entire remaining input literally after its
single punctuation prefix. A `dialect` may select client completion behavior;
the SDK does not parse shell syntax. Admission rejects an undeclared or
non-string argument binding.

For example, a slash command can bind `SlashEntry(argument="objective")`, while
a shell surface can declare `PrefixEntry(prefix="!", argument="command",
label="Shell command", dialect="posix")`.
Markdown details may declare `actions` as `ViewAction(label, action, arguments)`.
Clients show these controls only for live presentations. Set `prepare_input=True`
to pass those arguments to the target command's declared input without invoking
it (for example a history cursor or selected session id). Choices may likewise
set `prepare_input=True` to route selections through preparation. Normal actions
retain the producing revision and pass through governed command invocation.

Forms may provide fixed `arguments` alongside editable fields, for identifiers
and concurrency tokens. Field names cannot shadow those arguments. Submission
merges validated fields into the fixed arguments; identifiers are not editors.
Set `entry=None` for implementation helpers that remain callable by canonical
ID, forms, or shortcuts but should not appear in command discovery or help.
