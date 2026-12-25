# Command entry interaction acceptance

Canonical command IDs, schemas, effects, and revision checks remain authoritative.
The catalog describes each client route; clients never keep their own command
table.

## Public command entries

`CommandDefinition.entry` selects the public route:

- `SlashEntry` exposes a slash path. An empty `path` derives its tokens from the
  canonical ID by splitting dots (`goal.set` becomes `/goal set`); an explicit
  path can expose a different spelling. Dotted slash spellings are not aliases.
- `SlashEntry.argument` binds natural trailing slash text to a declared string
  field. Help derives its required/optional marker from the schema; `hint`
  overrides that suffix, and `hint=""` hides internal fields. A tail beginning
  with `{` continues to use structured parsing.
- `PrefixEntry` exposes one printable ASCII punctuation character other than
  `/` or `@`. Its label is semantic help text, its required `argument` receives
  all remaining text literally, and `dialect` selects the client shell
  completion rules.
- `entry=None` keeps the canonical command callable by ID, form, or shortcut
  without advertising a slash or prefix route. The core `help` command uses
  this form.

The dotted machine ID stays the catalog/RPC identity used by
`CommandDescriptor.name`, `command.invoke`, confirmations, and revision checks.
CLI `voidcode rpc invoke` first accepts an exact canonical ID, then resolves a
quoted public slash path (for example, `voidcode rpc invoke SESSION "goal set"`).
RPC/JSON keep the canonical ID only. If more than one descriptor declares the
same public path, the CLI refuses the ambiguous alias.
`CommandResult.presentation` provides a validated, bounded declarative view.
Only a direct successful reply may open choices or an editor. Historical replay
must render the receipt without reopening an editor or dispatching its action.
The TUI submits actions under the revision that produced the presentation.

## Bundled command inventory

The following source-based inventory tracks the interaction work. An existing
command or a readable receipt is not evidence that the acceptance scenario has
passed. Each scenario needs client behavior tests or a recorded manual check.

| Commands | Current behavior / evidence | Interaction acceptance still required |
| --- | --- | --- |
| `/goal` | `goal/commands.py`: empty state opens creation; existing goal shows bounded status/objective/usage details and applicable Edit/Pause/Resume/Clear actions. Edit prepares the prefilled form without mutation | Physical client acceptance for lifecycle actions and large-objective loading |
| `goal.set`, `goal.edit` | Prepared multiline creation and prefilled editing (`entry=None`, invoked via `/goal` actions or command ID); explicit JSON retained | Physical client acceptance for large objective loading and validation/refusal recovery |
| `goal.pause`, `goal.resume`, `goal.clear`, `goal.load_objective` | Typed lifecycle commands / exact-read form helper (`entry=None`, invoked via `/goal` actions or command ID) | Actions offered from goal details; physical client acceptance remains; replacement confirmation and exact-read helper remain governed |
| `/todo` (`todo.clear`, `todo.add`, `todo.edit`, `todo.update`) | Paged Markdown with Add/Edit actions (`entry=None` sub-commands invoked via `/todo` actions or command ID), multiline creation and state-filtered task operations; the displayed list revision rejects another todo writer and bookkeeping-only churn is retried. Mutating ops require an explicit task/phase target; task text is escaped and delimited as untrusted data in context/reminders. 80/40-column PTY coverage includes creation, selection, passive replay and readable footer | Physical acceptance of every task operation, target-omission errors, and concurrent-edit recovery |
| `/plan`, `/plan list`, `/plan use`, `/plan approve`, `/plan off` | `/plan [focus]` activates the plugin-owned overlay routed to `[model.roles].plan`/`slow` and allocates a numbered `local://plans/<NN>-<slug>.md` file (so multiple plans coexist without overwriting; file tools author `local://` without approval prompts while workspace writes remain denied); `/plan list` & `/plan use <target>` list and switch saved session plans; `/plan approve [note]` clears the overlay and arms one-shot execution handoff consumed on `run_finished`; `/plan off` exits plan mode | Physical client acceptance incl. the empty-form Ctrl+S path; overlay, restart, concurrency, malformed-legacy-state, and frozen-policy integration tests remain authoritative |
| `/skills` (`skills.show`) | Choices and paged details (`skills.show` has `entry=None`) show source/status/instructions, disabled/empty recovery, and broken entries with bounded diagnostics and recovery actions; Unicode bounds and page navigation are tested; plugin disable after reload remains an integration concern | Physical terminal acceptance of long skill details; actual enable/disable remains configuration admission |
| `/review` | Bare slash input prepares a target/focus form with default workspace changes and branch/SHA requirements; explicit natural focus and structured invocation remain available. Preparation performs no Git/provider/child work; focus survives all target types. The child is labelled `review-git`, receives only the visible `read`/`grep`/`glob` subset, and the diff is delimited as untrusted data. Plan/read-only startup is covered by integration | Physical client acceptance of target selection and missing-argument recovery |
| `/compact`, `/context`, `/handoff` | `/compact` runs explicit compaction and returns structured accounting (`covered_from_sequence`–`covered_to_sequence`, bytes covered/dropped, measured tokens). `/context` (`READ`) prepares a zero-side-effect `UiViewData` overlay (`command.input`) and `compaction.context` view showing window/cache limits, `RequestWindow` category bucket shares (`system_static`/`system_dynamic`/`user`/`assistant`/`tool_results`/`images`), top tool outputs, compaction headroom, `PrePruneSummary` savings, and live reclaimable estimates without guessing unknown tokens. `/handoff [goal]` distills current goal, modified/read files, recent context, and `local://plans/*.md` excerpts into a bounded handoff prompt with generic client `ViewAction` (`new_session`/`seed_draft`) buttons to start a fresh session cleanly | Physical client acceptance for wide/narrow table layout and long scrollback bounds |
| `/mcp`, `/lsp` | Passive service selectors open status/error details; MCP tools page through the full cached surface and distinguish undiscovered from known-empty. Unit tests verify selection, failures, disabled-configuration reporting and 61-tool Unicode pagination | Physical client acceptance of server navigation and recovery; configuration changes still require admission |
| `/btw`, `!<command>` (hidden command ID `shell`) | Separate question / supervised shell commands | Preserve natural raw text and cancellation semantics; `!` is client-invoked and has no approval/hook gate, and an idle command is cancellable from the TUI |

Source paths in the evidence column are relative to `src/voidcode/plugins/`.
TUI status, command discovery, and navigation must work with zero plugins.
Do not replace the catalog with a client-side list of plugin command names.

## Local TUI controls

The client-owned routes include `/session [id]`, `/new`, `/rewind [turn|last]`, `/model
[provider/model]`, `/effort [level|off]`, `/permissions`, `/theme [name]`,
`/palette`, `/edit [path]`, `/hotkeys`, `/trace`, `/thinking [on|off|toggle]`, `/copy`, `/export [md|markdown|jsonl] [path]`, and `/quit`. The reasoning-effort picker and completion use the admitted model's declared levels; `off` is available only when a known ladder includes it. When the ladder is unknown, an explicit named effort can still be set for a custom model.
An in-process session switch keeps each session's unsent editor draft, caret, recoverable edits, and pending image attachments separate; returning restores them. Drafts not submitted to the model are not persisted across process exit. Session references accept a full ID, an unambiguous ID prefix, or `latest` (most recently updated eligible root conversation, not a delegated child); ambiguous prefixes fail without changing the current session. Explicit delegated child IDs and unique prefixes are still usable for inspection. Use `/session archive [id]` to archive a settled branch, `/session unarchive [id]` to restore it, and `/session prune-plan [id]` to inspect pruning blockers. `/session --include-archived` includes archived branches in the picker. Multi-argument completion offers root session IDs (filtered by archive status) for `/session archive|unarchive|prune-plan <id>` and workspace paths for `/export <fmt> <path>` and `/edit <path>`.

Bare
`/rewind` lists committed user turns and forks back before the selected prompt into a new idle session (restoring that prompt and its attachments into the composer while keeping the original branch, its subagents, processes, and worktrees intact): Core reconstructs and `prepare_fork`-transforms root session plugin states from immutable `session_state_history`, drops pre-rewind `subagents` ownership so old child sessions stay isolated/read-only on the source branch, surfaces any post-cut `execute`/`network` irreversible effects, and shows a read-only reminder if the source branch still has active subagents or background processes. When state adjustments, active source-branch work, irreversible effects, or `snapshots`-tracked workspace files exist past the cut, `/rewind` previews them so the user can either undo parent-tracked workspace files safely (subagent writes stay outside tracked snapshots) or leave disk untouched; `/rewind <turn>` or `/rewind last` jumps directly to preview/fork, and CLI `voidcode session rewind --plan` previews effects as JSON without forking. Bare
`/theme` opens a live-preview colorscheme picker (`↑`/`↓` previews, `Enter`
applies and saves to `voidcode.toml`, `Esc` reverts); `/theme <name>` switches
directly, `/trace` opens a read-only span timing, TTFT, `tok/s`, cost, and
truncation-recovery overlay over `session.trace`, `/copy` browses and copies
code blocks, diffs, or replies to OSC 52 clipboard, and `/export` writes the
committed transcript as Markdown or JSONL without overwriting existing files. Artifact browsing stays on `Ctrl+O` (paging newest-first across session tool artifacts with `Tab`/`Shift+Tab`); reasoning expansion toggles on `Ctrl+T` (with `/thinking` opening the full scrollable session reasoning trace); image attachment uses
`Alt+I`/`Alt+V`, with `Alt+R` removing the last pending image, `Alt+P` opening the command palette, `Ctrl+G` editing the composer draft in `$VISUAL`/`$EDITOR`, `Alt+Up` recalling a queued text follow-up (follow-ups with images or an explicit step limit stay queued), and `Alt+L` opening a live plugin view (customizable via
`[tui.keys]`). `Ctrl+C` clears idle input; `Up` recovers it without submitting. `Ctrl+-` (or `Ctrl+_` on legacy terminals) undoes draft edits; `Ctrl+Y` redoes. Neither changes the session or workspace. `Esc` cancels active work. Any cancelled queued follow-ups have durable not-sent receipts and their text stays in prompt history. With an empty composer, `Alt+Up` recalls the most recent available cancelled follow-up, including its verified retained image bytes; it is not sent until Enter. Explicit step-capped items need to be resubmitted with their original limit. Live plugin views continue to refresh
through admitted activity; they do not need an explicit `/views` request.

### First-run model setup

An unset local model shows /model and /login in the composer. Enter on a draft opens setup, not a failed model turn: choose an existing credential's model or explicitly sign in first. Esc keeps the draft. /login opens the provider picker; /login provider [--api-key|--no-browser] uses the existing CLI credential flow in a suspended terminal. Credentials are not composer input. A successful login does not send any prompt or implicitly replace an admitted model: choose /model to adopt it, or /reload to retain the current model.

### Getting help and correcting commands

Use /help followed by the public command name (for example /help model or /help goal set). Tab completes help topics from the current slash catalog. Canonical plugin IDs remain accepted for detailed help. Commands with no arguments reject extra text; malformed command arguments remain editable rather than being dispatched. Declared command schemas remain authoritative.

## Completion acceptance

- `/` and `/sk` show one root `skills`, with its description and namespace marker.
- `/skills` opens the skill picker; selecting an entry invokes `skills.show` (`entry=None`).
- A root with subcommands but no executable command (`/core`) shows
  a derived `Subcommands: …` summary instead of an empty description. Typing
  the bare root and submitting names those subcommands; no command is invoked.
- Core help invoked by ID from CLI/RPC lists the root first and indents its
  subcommands under the full `/root subcommand` spelling.
- Tab enters child namespaces. Enter on a namespace with no command enters it;
  Enter on an exact executable selection dispatches only that command.
- Descriptions and required `<argument>` / optional `[argument]` hints come from
  catalog data. Narrow terminals retain the selected command path.
- Up/Down selects, Esc dismisses without clearing the draft, and editing reopens.
- Mid-line editing and existing arguments must never be destroyed by completion.
- `@path` suggestions come from the files plugin's `workspace.path_completion`
  query, asynchronously: typing keeps the draft and caret, only the newest
  request may open the popup, and dismissing it drops every in-flight reply.
  Paths are always relative to the server workspace (the local client queries
  the same contract), never to the client process. A disabled files plugin or
  malformed answer is named in the transcript; the TUI never falls back to
  reading its own file system. Selecting a path with spaces or other delimiters
  inserts a quoted literal; a selected directory keeps the caret inside the
  closing quote so its children can be completed immediately. The same
  literal-path insertion works for `/export` and `/edit`, while shell prefixes
  retain dialect-specific quoting. Absolute or home-relative literal paths
  stay as typed; workspace suggestions are not offered for them, and local
  command targets can still be entered manually. Explicit `@/path` continues
  to refer to the workspace root.
- Recursion is explicit: a `**` path segment (`@src/**`, `@src/**/frag`, or
  `@**/frag`) searches up to six directory levels below the named base; no
  marker keeps the existing one-directory prefix behavior. Prefix hits always
  win; when prefix matching returns nothing, one fuzzy pass over the path below
  the requested directory fills the popup (so `@**/srm` can find
  `src/deep/main.py`). Both modes keep the 50-candidate and workspace-symlink
  bounds. The popup shows when no matching existing path was found or the
  result list was limited by its bounds; @ lookups surface the recursive
  marker without adding transcript rows or preventing literal submission.
- Catalog refresh removes disabled capabilities; pending actions retain their
  displayed revision and never silently retry under another revision.

Real client acceptance is recorded in `tests/integration/test_tui_command_browsers.py`
(ANSI PTY, 80/40 columns, light/dark palette hints, create and replay).

## Subagent monitor acceptance

The monitor is a hidden, revision-bound live view (`subagents.monitor`, Alt+A
in the TUI): a searchable roster of the bound
session's whole descendant subtree plus one scrollable Markdown detail, with
explicit subtree cancellation through the durable confirmation gate. Roster and
detail refresh only from `command.input` reads carrying `refresh_after_ms`
while the view is open; no invoke receipts, no notice consumption, no history replay mounting.

Exercised on real surfaces (not mocks for the UI path):
- `tests/integration/test_tui_monitor.py`: restored persisted roster with both
  nested labels on screen at 80x24 and 40x18; empty roster stays mounted and
  Enter-safe; remote disable drops an open roster plus the chord visibly;
  remote gated live scene (cross-plugin grandchild) browses roster/detail and
  restores draft/caret by real edit; deny leaves the subtree running while
  allow settles it `interrupted`/`owner_cancel` with the requested (not
  stopped) receipt wording, sibling and root completing afterwards.
- `tests/unit/tui/test_shortcut_bindings.py`,
  `tests/unit/tui/test_live_command_input.py`, and `tests/unit/test_core_tui.py`
  choices/viewport cases cover chord conflicts, filter/selection stability, refresh cadence and
  failure recovery, gate priority, and poll/navigation non-interference.
- Native approval priority: open the monitor with a draft on an idle root,
  then start one real bundled `write` under policy ask so approval arrives while
  the monitor is open. Alt+A cannot replace the gate across refresh; deny
  restores the monitor and draft/caret.
- Conflict arbitration: when another plugin claims `alt+a` alongside subagents,
  real TUI input names both claimants, dispatches neither, and retains draft/caret.

Limits of the current proof: cancellation targets the child subtree in the
exercises above; deeper multi-level queued-followup races and the backend's
rare parked-registration races are backend-suite territory (see the subagents
monitor integration tests), not re-proven here.
