# plan

Role-routed planning overlay, multi-plan `local://plans/` workspace, live status views, and one-shot approval handoff.

## Surface

- Command `/plan [focus]` (`plan`, `SESSION`): activates this plugin's `read-only` overlay routed to `[model.roles].plan` (falling back to `slow`, or inheriting the active session model when neither role is configured). Each new planning cycle allocates its own numbered file `local://plans/<NN>-<slug>.md` so earlier plans and alternative proposals coexist cleanly without overwriting one another. Tools declaring `supports_local_uris=True` (`write`, `edit`, `range_edit`) remain visible and may mutate `local://` targets with zero approval gate, while workspace targets and non-local `WRITE`/`EXECUTE` tools are denied/hidden. When already active (without changing focus), presents the active plan as Markdown with direct **Approve Plan** and **Exit Plan Mode** actions.
- Command `/plan list` (`plan.list`, `SESSION`): lists all saved `local://plans/*.md` files in the session (marking the active plan) with direct selection actions.
- Command `/plan use <target>` (`plan.use`, `SESSION`): switches the active plan (`plan_uri`) by URI, filename, or numeric prefix (e.g., `01`, `01-auth.md`, `local://plans/01-auth.md`).
- Plan documents (`local://plans/*.md`): authored and refined directly with standard `write` / `edit` / `range_edit` / `read` file tools.
- Command `/plan approve [note]` (`plan.approve`, `SESSION`): clears this owner's `read-only` overlay (restoring the normal implementation model) and transitions `plan` into the `approved` handoff phase so the next implementation turn receives the active plan file and approval note cleanly.
- Command `/plan off` (`plan.off`, `SESSION`): revokes this plugin's `read-only` overlay and resets pending planning/handoff state to `idle` without deleting saved `local://plans/*.md` files.
- Views:
  - `status`: live statusline badge displaying `PLAN` and the active planning model while the overlay is active.
  - `draft`: live summary strip / overlay Markdown preview of the active plan file or pending handoff.
- Context contribution (`plan_context`, `cache_scope="dynamic"`): injects planning instructions, the active `plan_uri`, other saved `local://plans/*.md` references (when present), and current plan contents during planning, plus the finalized approved plan handoff after `/plan approve` (never hoisted ahead of the static system prompt prefix).
- Fact observer (`FactObserver(plan_fact_observer, kinds=("run_finished",))`): consumes an active `approved` handoff into `completed` once a `completed` run finishes.
- State (`StateSchema(version=1)`): persists plan phase, focus, active `plan_uri`, and approval note in session plugin state and implements `prepare_deactivate` (`prepare_plan_deactivation`) to clear the `plan` overlay when deactivated on reload.

## Configuration

Takes no plugin config; `create_plugin` ignores it (`providers` reserved for product injection). Uses `[model.roles].plan` or `[model.roles].slow` via the shared `model_roles` capability when configured. See [configuration](../../../../docs/configuration.md) for global config.

## Behavior and limits

- Effective read-only is the frozen core policy OR any owner overlay. `/plan off` and `/plan approve` cannot lift a frozen policy or another owner's overlay (for example, a read-only delegated child's core-owned overlay); if read-only remains enforced by another source, `plan` reports `READ_ONLY_AFTER_PLAN`.
- Under the plugin-owned `read-only` overlay, `Core` still executes admitted `READ` and `SESSION` tools/commands and permits `supports_local_uris=True` tools (`write`, `edit`, `range_edit`) exclusively on `local://` targets, while denying workspace writes and hiding `supports_local_uris=False` `WRITE`/`EXECUTE` tools.
- Reload behavior: disabling `plan` on hot reload runs `prepare_plan_deactivation`, removing `plan`'s overlay before admitting the new generation. Keeping `plan` enabled preserves the session overlay, metadata, and `local://plans/*.md` files across reloads, forks, and restarts.
