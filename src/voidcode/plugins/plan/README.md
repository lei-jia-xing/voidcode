# plan

Role-routed planning overlay, file-backed `local://plan.md` draft, live status views, and one-shot approval handoff.

## Surface

- Command `/plan [focus]` (`plan`, `SESSION`): activates this plugin's `read-only` overlay routed to `[model.roles].plan` (falling back to `slow`, or inheriting the active session model when neither role is configured). While active, tools declaring `supports_local_uris=True` (`write`, `edit`, `range_edit`) remain visible and may mutate `local://plan.md` (and other `local://` scratch files) with zero approval gate, while workspace targets and non-local `WRITE`/`EXECUTE` tools are denied/hidden. When already active (without changing focus), presents `local://plan.md` as Markdown with direct **Approve Plan** and **Exit Plan Mode** actions.
- Plan document (`local://plan.md`): authored and refined directly with standard `write` / `edit` / `range_edit` / `read` file tools.
- Command `/plan approve [note]` (`plan.approve`, `SESSION`): clears this owner's `read-only` overlay (restoring the normal implementation model) and transitions `plan` into the `approved` handoff phase so the next implementation turn receives `local://plan.md` and the approval note cleanly.
- Command `/plan off` (`plan.off`, `SESSION`): revokes this plugin's `read-only` overlay and resets pending planning/handoff state to `idle`.
- Views:
  - `status`: live statusline badge displaying `PLAN` and the active planning model while the overlay is active.
  - `draft`: live summary strip / overlay Markdown preview of `local://plan.md` or pending handoff.
- Context contribution (`plan_context`, `cache_scope="dynamic"`): injects planning instructions and current `local://plan.md` contents during planning, and injects the finalized approved plan handoff after `/plan approve` (never hoisted ahead of the static system prompt prefix).
- Fact observer (`observed_facts=("run_finished",)`): consumes an active `approved` handoff into `completed` once a `completed` run finishes.
- State (`StateSchema(version=1)`): persists plan phase, focus, `plan_uri`, and approval note in session plugin state and implements `prepare_deactivate` (`prepare_plan_deactivation`) to clear the `plan` overlay when deactivated on reload.

## Configuration

Takes no plugin config; `create_plugin` ignores it (`providers` reserved for product injection). Uses `[model.roles].plan` or `[model.roles].slow` via the shared `model_roles` capability when configured. See [configuration](../../../../docs/configuration.md) for global config.

## Behavior and limits

- Effective read-only is the frozen core policy OR any owner overlay. `/plan off` and `/plan approve` cannot lift a frozen policy or another owner's overlay (for example, a read-only delegated child's core-owned overlay); if read-only remains enforced by another source, `plan` reports `READ_ONLY_AFTER_PLAN`.
- Under the plugin-owned `read-only` overlay, `Core` still executes admitted `READ` and `SESSION` tools/commands and permits `supports_local_uris=True` tools (`write`, `edit`, `range_edit`) exclusively on `local://` targets, while denying workspace writes and hiding `supports_local_uris=False` `WRITE`/`EXECUTE` tools.
- Reload behavior: disabling `plan` on hot reload runs `prepare_plan_deactivation`, removing `plan`'s overlay before admitting the new generation. Keeping `plan` enabled preserves the session overlay, metadata, and `local://plan.md` across reloads, forks, and restarts.
