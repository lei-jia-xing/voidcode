# Plugin reload and recovery

A workspace runs one admitted generation. A reload creates a fresh runtime
from trusted Python packages and publishes it at a safe boundary. Changing the
SDK or the installed build requires offline `adopt`.

## Entry points

| Caller | When the change applies | What happens next |
| --- | --- | --- |
| User command `reload` | In a non-running, non-waiting session under its session lock | The command returns the new revision or a refusal. It starts no model turn. |
| Model tool `reload` | After every call in the current native tool batch has been reported | The same run continues with the result of the switch and its existing action budget. |
| Offline `adopt` | While the process owns the workspace and state directory leases | The new build uses the recorded configuration. Abandoned runs settle at their last committed boundary. |

The command and tool use the same [reload implementation](../../src/voidcode/core/engine/reload.py).
Both honor read-only restrictions. The native tool has the `EXECUTE` effect.
Plugins can expose their own tools and dynamic contributions through the SDK.
A change to plugin code or configuration goes through one of the two reload
entry points.

## Admission and approval

[Bootstrap](../../src/voidcode/bootstrap.py) resolves each plugin's directory
and factory configuration, validates the selected provider and assembles the
process sandbox. Startup and reload use the same runtime and catalog builder.
An opaque UUID identifies each revision. SQLite stores its public composition
and configuration digest. The private configuration, including credentials,
lives in `<state>/private/<revision_id>.json` with mode 0600.

When approval is required, the model tool records the proposed configuration
before parking. The approval event carries `target_revision_id`. An allowed
call carries that identity through its tool intent and reload request. Reusing
the same tool name, arguments or call ID later grants no access to that approval.
**Approval fixes configuration and composition only.** Plugin source is read
from disk when the runtime loads. Without a pending approval, reload reads the
live configuration at the batch boundary.

## Switching generations

1. The model tool records `core.activation_requested`. Its receipt acknowledges
   the request. The provider request and every tool in that batch keep the same
   catalog. Only the last staged reload in a batch takes effect.
2. Other running or waiting sessions, outstanding confirmations in other
   sessions and their pending or claimed work block live reload. A competing
   reload cannot take the first caller's lock or clear its signal.
3. Cooperative background drivers observe `BackgroundContext.activation_requested`
   and yield. The fence waits up to two seconds for dispatches to finish.
   During the swap, competing dispatches fail visibly. Plugin callbacks run
   outside the dispatch lock and the SQLite transaction.
4. The candidate runtime builds its catalog and validates registered providers.
   The old runtime flushes pending facts, deferring eligible owners that remain
   admitted. Each event retains its original eligible owners. Receipts prevent
   duplicate delivery across restarts.
5. [The revision transaction](../../src/voidcode/core/storage/revisions.py)
   checks the workspace revision, acting session, blockers and state versions.
   It publishes the revision, updates all sessions in the workspace, applies
   deactivation changes and rebinds retained work and resumable checkpoints.
   A switch preserves cursor payloads and creates no missing checkpoint.
6. Core installs the prepared generation, reconnects background drivers,
   delivers deferred facts and closes the old runtime. A failure after
   publication is logged and cannot roll back the committed generation.

A failed candidate leaves the previous runtime available. The acting session
records `core.activation_failed` with the refusal reason. Success records
`core.activation_committed` with the previous and new revisions, request
identity, source and deactivated owners. The model sees the outcome before
its next dispatch. Clients refetch catalog and views after a successful switch
and send their captured `expected_revision` on mutations and confirmations.
The TUI drops obsolete command routes as soon as it sees a new revision,
whether the model switch receipt or the event stream arrives first.

## State validation and deactivation

- `StateSchema` validates each replacement before staging. Startup, reload
  and adoption check current rows including archived sessions. A version
  mismatch or malformed payload refuses the operation. Unchanged owners
  retain their existing state and version.
- A departing owner can supply `prepare_deactivate(payload, scope, scope_key, tip)`.
  This pure transform runs once per row in the old runtime. Session state
  receives its own event tip and workspace state receives `None`. The result
  must satisfy the current schema. A missing transform preserves the original
  row. Inactive rows are checked again when the owner returns.
- Disabling an owner removes its overlays, window projections and budgets,
  cancels its queued continuations and background actions, and cancels pending
  wakeups. Claimed wakeups settle with their runs. Delegated sessions survive.
  Re-enabling a plugin never restarts cancelled work.
- Disable a state-owning plugin through `reload` on the old build before
  removing its source. Offline adoption refuses to drop a still-active owner
  with stored state. Previously disabled owners can keep their historical rows.
- Rewind validates the historical state at the cut and applies the owner's
  optional `prepare_fork(payload, fork_context)`. The derived tree receives
  the prepared snapshots atomically. See the [plugin contract](plugin.md).

## Restart and crash recovery

Restart loads the recorded configuration and current plugin source. The
private snapshot must exist and match the revision's digest. Editing the live
configuration takes effect through explicit reload.

A crash follows the ordinary [resume path](../../src/voidcode/core/engine/_resume_flow.py).
Opening the workspace after a reload does not make another model request for
that run. Use `resume <session_id>` to continue.

- **Before the switch commits**, a durable unanswered request is still pending.
  Explicit resume can apply it at the next safe boundary. If the current
  source rejects the stored state, restore compatible source first.
- **After the switch commits**, restart sees the new revision. Explicit resume
  continues from the existing checkpoint without applying the switch again.

[Process-level tests](../../tests/integration/test_core_activation.py) cover
both crash boundaries and recovery of other abandoned sessions.
