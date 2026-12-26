# Tally counter: a runnable third-party plugin

An ordinary external plugin — one model tool (`tally_add`), one user command
(`tally`), one view (`tally`) — over shared per-session state. No bundled
privileges, no core imports, no new dependencies. Plugins are trusted code
equal to the application: there is no manifest, no pinning, and no sandbox.

## Layout

- `__init__.py` — tool, command, view, state schema, and `create_plugin`.

## Setup

Copy this directory anywhere outside the repo (or reference it in place), then
point a workspace at it. The command and view need neither a model nor provider
credentials:

```toml
# <workspace>/voidcode.toml
schema_version = 1

[policy]
approval_mode = "ask"

[plugins.tally-counter]
path = "/abs/path/to/tally-counter"
```

## Run

With VoidCode installed (see the [quickstart](../../README.md#quickstart)), set
`WS` to that workspace and `STATE` to a fresh state directory **outside** it.
The following bash commands create a named session, invoke the plugin twice
under its admitted catalog revision, and inspect its view:

```bash
voidcode --workspace "$WS" --state-dir "$STATE" --json session new --session demo
REV=$(voidcode --workspace "$WS" --state-dir "$STATE" --json rpc catalog |
  python -c "import json,sys; print(json.load(sys.stdin)['revision_id'])")
voidcode --workspace "$WS" --state-dir "$STATE" --json rpc invoke demo tally \
  --arguments '{"delta": 3}' --expected-revision "$REV"
voidcode --workspace "$WS" --state-dir "$STATE" --json rpc invoke demo tally \
  --arguments '{"delta": 2}' --expected-revision "$REV"
voidcode --workspace "$WS" --state-dir "$STATE" --json rpc views demo
```

Expected: the two invocations return `status: ok` with data
`{"total": 3, "updates": 1}` and `{"total": 5, "updates": 2}`; the view named
`tally` displays `5 (2 update(s))`. These are separate CLI processes sharing
the same optimistic-versioned state.

To inspect the durable events, run
`voidcode --workspace "$WS" --state-dir "$STATE" session show demo --events`.

The model-tool smoke (`run` with a loopback provider driving `tally_add`) is
covered by `tests/integration/test_tally_example.py`, which needs no credentials.
Configure a real provider only if you also want to use the tool from a model.

## After editing the plugin

Restart the core, or run `reload` in a session: a restart imports
the current source with the recorded configuration, and `reload`
re-admits the live configuration as a new generation in-session.

## Contract notes

- Tool and command declare `SESSION`: internal state, auto-allowed in every
  approval mode, never refused by `read_only`.
- The `@tool`, `@command`, and `@view` registrations live next to their
  handlers in `__init__.py`. The view returns typed `ViewContent` with a
  `StatusViewData` value; the core supplies its registered name and plugin
  identity and encodes it for clients.
- `TALLY_STATE = ModelState(...)` declares the persisted fields once. Its
  bound store reads typed values with their real CAS version and stages writes
  using that same explicit version. An absent record gets the initial value
  without writing a row.
- Each state write must satisfy the declared model. Stored versions must match
  the declaration exactly. A mismatch refuses startup or reload and leaves the
  saved state intact. See the [plugin contract](../../docs/contracts/plugin.md).
