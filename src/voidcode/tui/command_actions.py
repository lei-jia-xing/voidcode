"""Command, prompt, theme, and model-switching collaborator for ``CoreTuiApp``."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from voidcode.capabilities.providers.native.oauth_flows import get_flow
from voidcode.capabilities.providers.registry import PROVIDER_TABLE
from voidcode.config import CONFIG_FILE_NAME
from voidcode.sdk._client_common import ClientError
from voidcode.sdk._client_protocol import ClientCapability
from voidcode.sdk._client_run_models import RunSpec
from voidcode.sdk.command_help import command_label, command_usage
from voidcode.sdk.commands import CommandDescriptor, SlashEntry
from voidcode.sdk.json_values import own_json_object
from voidcode.sdk.tools import ToolEffect
from voidcode.sdk.views import ChoiceOption, ChoicesViewData
from voidcode.tui.gates import ApprovalGate

from . import catalog, events, operations
from .attachments import PendingImage
from .formatting import (
    effort_segment as _effort_segment,
)
from .formatting import (
    format_cost_usd as _format_cost_usd,
)
from .formatting import format_help_rows, queue_edit_limit
from .formatting import (
    format_tokens_per_second as _format_tokens_per_second,
)
from .formatting import (
    levels_text as _levels_text,
)
from .formatting import (
    model_segment as _model_segment,
)
from .formatting import (
    safe as _safe,
)
from .input_catalog import PrefixMatch, TuiControl
from .themes import theme_entries
from .views import (
    InteractiveChoices,
    InteractiveConfirmation,
    InteractiveForm,
    InteractiveModelPicker,
    InteractiveThemePicker,
    ThemeEntry,
    TuiOverlayAction,
)

if TYPE_CHECKING:
    from .terminal_app import CoreTuiApp


class CommandCoordinator:
    """Coordinate prompt runs, slash/prefix dispatch, followups, themes, and model switches."""

    def __init__(self, app: CoreTuiApp) -> None:
        self._app = app

    def dispatch_user_prompt(self, prompt: str, *, images: Sequence[PendingImage] = ()) -> None:
        # No optimistic commit: the durable core.user_message event is the one
        # and only source of the prompt row on screen.
        app = self._app
        attachments = tuple(image.attachment for image in images)
        if app.state.upgrade is not None and app.state.upgrade.fenced:
            # Never queue a prompt behind a fence: the user re-sends after
            # reconnect. Composer._submit already cleared the draft, so restore
            # the exact text — but never overwrite a newer draft the user typed
            # while this key was being handled.
            if not app.composer.value.strip():
                app.composer.set_text(prompt)
                app._input_router.restore_attachments(attachments)
            app.set_connection_status("Core is draining for an upgrade; retry after it restarts")
            return
        if app.state.working.run_active:
            session_id, generation = app.state.session_id, app._generation

            def followup_worker() -> None:
                try:
                    res = app.client.run(session_id, RunSpec(prompt, images=attachments))
                    if res.status == "queued":
                        app.event_queue.put(events.FollowupQueuedEvent(session_id=session_id, generation=generation))
                    elif res.status in ("failed", "interrupted") and res.error:
                        app.event_queue.put(
                            events.FollowupFailedEvent(
                                prompt=prompt, error=res.error, images=attachments, session_id=session_id, generation=generation
                            )
                        )
                    else:
                        app.event_queue.put(
                            events.RunStatusEvent(
                                status=res.status,
                                error=res.error,
                                run_id=res.run_id,
                                session_id=session_id,
                                generation=generation,
                            )
                        )
                except Exception as exc:
                    app.event_queue.put(
                        events.FollowupFailedEvent(prompt=prompt, error=str(exc), images=attachments, session_id=session_id, generation=generation)
                    )

            app._work.submit("CoreFollowup", followup_worker)
            return
        app.status_line = ""
        app._streams.mark_run_active()
        session_id, generation = app.state.session_id, app._generation

        def run_worker() -> None:
            try:
                res = app.client.run(session_id, RunSpec(prompt, images=attachments))
                status = res.status
                app.event_queue.put(
                    events.RunStatusEvent(
                        status=status,
                        error=res.error,
                        run_id=res.run_id,
                        session_id=session_id,
                        generation=generation,
                    )
                )
                if status == "waiting" and res.pending_approval is not None:
                    if not res.run_id:
                        raise ValueError("waiting approval requires a run ID")
                    pending = res.pending_approval
                    gate = ApprovalGate(
                        call=pending.call,
                        request_id=pending.request_id,
                        run_id=res.run_id,
                        revision_id=res.revision_id,
                        preview=pending.approval_preview,
                        policy_context=pending.policy_context,
                    )
                    app.event_queue.put(events.RunWaitingEvent(gate=gate, session_id=session_id, generation=generation))
            except ClientError as exc:
                if exc.code == "upgrade_pending":
                    app.event_queue.put(events.RunRejectedEvent(prompt=prompt, images=attachments, session_id=session_id, generation=generation))
                    app._streams.upgrade_pending_notice("the prompt", session_id=session_id, generation=generation)
                else:
                    app.event_queue.put(events.RunStatusEvent(status="failed", error=str(exc), session_id=session_id, generation=generation))
            except Exception as exc:
                app.event_queue.put(events.RunStatusEvent(status="failed", error=str(exc), session_id=session_id, generation=generation))

        app._work.submit("CoreRun", run_worker)

    def dispatch_slash_command(self, line: str) -> bool:
        """Dispatch one slash line; False means the draft must be restored."""
        app = self._app
        rest = line[1:].strip()
        if not rest:
            return True
        head = rest.split(maxsplit=1)[0]
        catalog.get(app, retry=not app._input_catalog.is_local(head))
        routes = app._input_catalog
        match = routes.resolve(rest)
        if match is not None and match.target is not None:
            if isinstance(match.target, TuiControl):
                if match.arguments and not match.target.argument_hint:
                    app.terminal.commit_rows([app.styles.fg("error", f"Usage: /{match.target.usage} (takes no arguments; draft kept)")])
                    return False
                self._run_local_control(match.target, match.arguments)
            elif match.target.owner == "core" and match.target.name == "help" and match.arguments:
                topic = routes.help_target(match.arguments)
                if isinstance(topic, TuiControl):
                    app.terminal.commit_rows(
                        format_help_rows(
                            f"/{topic.name}\n  {topic.summary}\n  invocation: /{topic.usage}\n  owner: TUI",
                            app.terminal.content_width,
                        )
                    )
                else:
                    return app._dispatch_catalog_command(match.target, topic.name if isinstance(topic, CommandDescriptor) else match.arguments)
            else:
                return app._dispatch_catalog_command(match.target, match.arguments)
            return True
        if not routes.revision:
            catalog.unavailable(app)
            return False
        app.terminal.commit_rows([f"{app.styles.fg('error', f'Unknown command: /{_safe(rest)}')} (type / for suggestions)"])
        if match is None and (hint := routes.namespace_hint(rest)):
            app.terminal.commit_rows([app.styles.fg("muted", _safe(hint))])
        return True

    def _run_local_control(self, control: TuiControl, arg_str: str) -> None:
        app = self._app
        sessions = app._sessions
        name = control.name
        if name == "session":
            verb, _, target = arg_str.partition(" ")
            if verb in ("archive", "unarchive"):
                sessions.change_session_archive(target.strip() or None, archived=verb == "archive")
            elif verb == "prune-plan":
                sessions.show_prune_plan(target.strip() or None)
            elif verb == "search":
                query = target.strip()
                if not query:
                    app.terminal.commit_rows([app.styles.fg("error", "Usage: /session search <query>")])
                else:
                    sessions.search_sessions(query)
            elif arg_str.startswith("?"):
                query = arg_str[1:].strip()
                if not query:
                    app.terminal.commit_rows([app.styles.fg("error", "Usage: /session search <query>")])
                else:
                    sessions.search_sessions(query)
            elif arg_str == "--include-archived":
                app._show_sessions(include_archived=True)
            elif arg_str:
                sessions.request_switch(arg_str, resolve_ref=True)
            else:
                app._show_sessions()
        elif name == "new":
            sessions.create_session()
        elif name == "rewind":
            sessions.show_rewind(arg_str)
        elif name == "model":
            self.tui_model(arg_str.strip())
        elif name == "login":
            self.tui_login(arg_str.strip())
        elif name == "effort":
            self.tui_effort(arg_str.strip())
        elif name == "permissions":
            sessions.show_permissions()
        elif name == "theme":
            self.tui_theme(arg_str.strip())
        elif name == "hotkeys":
            sessions.show_hotkeys()
        elif name == "palette":
            sessions.open_palette()
        elif name == "edit":
            target = arg_str.strip()
            if target.startswith(('"', "'")):
                try:
                    words = shlex.split(target)
                except ValueError:
                    words = []
                if len(words) != 1:
                    app.status_line = "Usage: /edit [path] · close the quoted path"
                    return
                target = words[0]
            sessions.edit_in_external_editor(target)
        elif name == "views":
            sessions.show_views(arg_str.strip())
        elif name == "trace":
            sessions.show_trace()
        elif name == "usage":
            self._show_usage_summary()
        elif name == "thinking":
            sessions.handle_thinking_command(arg_str.strip())
        elif name == "output":
            app._artifacts.show_result_output(arg_str.strip())
        elif name == "copy":
            sessions.show_copy_picker()
        elif name == "export":
            sessions.export_transcript(arg_str)
        elif name == "quit":
            app.running = False

    def _show_usage_summary(self) -> None:
        """Commit a compact session token, context, cost, and speed readout from hydrated state."""
        app = self._app
        model = app.state.upgrade.model if app.state.upgrade is not None else None
        rows = [app.styles.render("accent", "=== Session Usage ===")]
        if app.state.upgrade is not None:
            rows.append(f"  model: {_safe(_model_segment(model))}")
        in_tok = app.state.cumulative_input_tokens
        out_tok = app.state.cumulative_output_tokens
        if in_tok > 0 or out_tok > 0:
            rows.append(f"  tokens: in {in_tok:,} · out {out_tok:,} · total {in_tok + out_tok:,}")
        else:
            rows.append("  tokens: none recorded yet")
        if app.state.latest_input_tokens is not None:
            used = app.state.latest_input_tokens
            window = model.context_window if model is not None else None
            if window is not None and window > 0:
                ctx_text = f"{used:,}/{window:,} ({round(used * 100 / window)}%)"
            else:
                ctx_text = f"{used:,} tokens"
            if app.state.latest_cache_read_tokens is not None and used > 0:
                cache_pct = round(min(app.state.latest_cache_read_tokens, used) * 100 / used)
                ctx_text = f"{ctx_text} · {cache_pct}% cache"
            rows.append(f"  context: {ctx_text}")
        if app.state.cumulative_cost_usd is not None:
            rows.append(f"  cost: {_format_cost_usd(app.state.cumulative_cost_usd, approx=app.state.has_unknown_cost)}")
        elif app.state.has_unknown_cost:
            rows.append("  cost: unknown")
        if app.state.latest_output_tps is not None:
            speed = _format_tokens_per_second(app.state.latest_output_tps)
            if speed:
                rows.append(f"  speed: {speed}")
        rows.append(app.styles.fg("dim", "  Use /trace for per-turn spans and latency breakdown."))
        app.terminal.commit_rows(rows)

    def local_argument_choices(self) -> dict[str, tuple[tuple[str, str], ...]]:
        """Build local argument completion options only when typing a local command's argument."""
        app = self._app
        choices: dict[str, tuple[tuple[str, str], ...]] = {}
        model = app.state.upgrade.model if app.state.upgrade is not None else None
        if model is not None and model.reasoning_levels:
            choices["effort"] = tuple(
                (level, "Disable reasoning" if level == "off" else "Reasoning effort level") for level in model.reasoning_levels
            )
        try:
            raw_themes = theme_entries(app._tui_config, themes_dir=app._themes_dir)
        except ValueError:
            raw_themes = ()
        if raw_themes:
            choices["theme"] = tuple((theme_name, f"{bg} · {src}") for theme_name, bg, src in raw_themes)
        choices["export"] = (
            ("markdown", "Export session transcript as readable Markdown"),
            ("jsonl", "Export raw transcript entries as JSONL"),
        )
        choices["rewind"] = (("last", "Fork back to before your latest prompt"),)
        choices["thinking"] = (
            ("on", "Expand reasoning on future turns"),
            ("off", "Collapse reasoning to one line"),
            ("toggle", "Toggle inline reasoning expansion"),
        )
        choices["session"] = (
            ("search", "Full-text search across session transcripts"),
            ("archive", "Archive the current branch or a root session ID"),
            ("unarchive", "Restore the current branch or a root session ID"),
            ("prune-plan", "Preview pruning and show blockers for an archived branch"),
            ("--include-archived", "Browse all sessions"),
        )
        return choices

    def _tui_theme_config_dir(self) -> Path | None:
        app = self._app
        is_embedded = app.client.capabilities.supports(ClientCapability.EMBEDDED)
        if app._tui_config_dir is not None:
            if is_embedded or (app._tui_config_dir / CONFIG_FILE_NAME).is_file():
                return app._tui_config_dir
            return None
        if is_embedded and app._workspace_dir is not None:
            return Path(app._workspace_dir)
        return None

    def tui_theme(self, arg: str) -> None:
        """Open the live theme picker or apply a named theme immediately."""
        app = self._app
        if not arg:
            if self._tui_theme_config_dir() is not None and self._configuration_busy():
                return
            try:
                raw_entries = theme_entries(app._tui_config, themes_dir=app._themes_dir)
            except ValueError as exc:
                app.terminal.commit_rows([app.styles.fg("error", f"Cannot load themes: {_safe(exc)}")])
                return
            entries = tuple(ThemeEntry(name=n, background=bg, source=src) for n, bg, src in raw_entries)
            app.state.overlays.show(InteractiveThemePicker(entries, current_theme=app.styles.theme_name))
            return
        self.commit_theme(arg)

    def commit_theme(self, name: str) -> bool:
        app = self._app
        config_dir = self._tui_theme_config_dir()
        if config_dir is not None and self._configuration_busy():
            return False
        try:
            applied = app._apply_theme(name)
        except ValueError as exc:
            app.terminal.commit_rows([app.styles.fg("error", f"Theme unavailable: {_safe(exc)}")])
            return False
        if config_dir is None:
            app.status_line = f"Theme set to {applied} (session only)"
            app.terminal.commit_rows([app.styles.fg("success", f"Theme set: {applied} (session only — no local voidcode.toml updated)")])
            return True
        self._submit_workspace_configuration("theme", f"Theme set: {applied}", lambda: operations.save_tui_theme(config_dir, theme=applied))
        return True

    def action_schema(self, name: str) -> Mapping[str, object] | None:
        """The target command's declared argument schema, the form's field authority."""
        app = self._app
        for descriptor in catalog.get(app, retry=True):
            if descriptor.name == name:
                return descriptor.argument_schema
        if not app.catalog_revision:
            catalog.unavailable(app)
        return None

    def refresh_followups(self) -> None:
        app = self._app
        session_id, generation = app.state.session_id, app._generation
        app._work.submit(
            "CoreFollowups",
            lambda: app.event_queue.put(operations.load_followups(app.client, session_id=session_id, generation=generation)),
        )

    def withdraw_last_followup(self) -> None:
        app = self._app
        if not app.state.working.queued_followups:
            cancelled = app.state.cancelled_followups.get(app.state.session_id, ())
            cancelled_target = next(
                (
                    item
                    for item in reversed(cancelled)
                    if not item.recalled and item.max_steps is None and item.image_count == len(item.images) and not item.has_output_schema
                ),
                None,
            )
            if cancelled_target is None:
                app.status_line = (
                    "Cancelled follow-up used an output schema; resend with SDK"
                    if any(not item.recalled and item.has_output_schema for item in cancelled)
                    else "No queued or cancelled follow-ups to recall"
                )
                return
            if app.composer.has_recoverable_draft or len(app.state.pending_images) or app.state.attachment_path is not None:
                app.status_line = "Current draft kept · submit or finish editing it before recalling a cancelled follow-up"
                return
            if app.state.working.followup_withdrawing:
                return
            app.state.working.followup_withdrawing = True
            app.status_line = "Recalling cancelled follow-up…"
            session_id, generation = app.state.session_id, app._generation
            app._work.submit(
                "CoreRecallCancelledFollowup",
                lambda: app.event_queue.put(
                    operations.recall_cancelled_followup(app.client, cancelled_target, session_id=session_id, generation=generation)
                ),
            )
            return
        if app.composer.value or len(app.state.pending_images) or app.state.attachment_path is not None:
            app.status_line = "Clear or submit the current draft before recalling a queued follow-up"
            return
        if app.state.working.followup_withdrawing:
            return
        target = app.state.working.queued_followups[-1]
        if limit := queue_edit_limit(target):
            app.status_line = f"Cannot recall this follow-up without losing its {limit}; left queued for delivery"
            return
        expected_revision = app.catalog_revision or target.revision_id
        if not expected_revision:
            app.status_line = "Capability revision unknown; retrying catalog"
            catalog.get(app, retry=True)
            return
        app.state.working.followup_withdrawing = True
        app.status_line = "Withdrawing queued follow-up…"
        session_id, generation = app.state.session_id, app._generation
        app._work.submit(
            "CoreWithdrawFollowup",
            lambda: app.event_queue.put(
                operations.withdraw_followup(
                    app.client,
                    session_id=session_id,
                    continuation_id=target.continuation_id,
                    expected_revision=expected_revision,
                    generation=generation,
                )
            ),
        )

    def show_model_setup(self) -> None:
        app = self._app
        if not app.client.capabilities.supports(ClientCapability.MODEL_SWITCH):
            app.status_line = "No model selected on the server. Configure the server workspace and /reload; draft kept."
            return
        app.state.overlays.show(
            InteractiveChoices(
                ChoicesViewData(
                    options=(
                        ChoiceOption("model", "Choose a model using existing credentials"),
                        ChoiceOption("login", "Sign in or store a provider API key"),
                    ),
                    action=TuiOverlayAction.MODEL_SETUP,
                ),
                title="Set up a model · Esc keeps your draft",
            )
        )

    def tui_login(self, arg: str) -> None:
        """Reuse the CLI's isolated credential prompt, never the model transcript."""
        app = self._app
        target = self._model_switch_target(ClientCapability.MODEL_SWITCH)
        if target is None:
            return
        workspace, revision = target
        if not arg:
            options: list[ChoiceOption] = []
            for row in PROVIDER_TABLE:
                if get_flow(row.id) is not None:
                    options.append(ChoiceOption(row.id, f"{row.label} · account sign-in"))
                    options.append(ChoiceOption(f"{row.id} --api-key", f"{row.label} · API key"))
                else:
                    options.append(ChoiceOption(row.id, f"{row.label} · API key"))
            app.state.overlays.show(
                InteractiveChoices(
                    ChoicesViewData(tuple(options), TuiOverlayAction.SELECT_LOGIN),
                    revision_id=revision,
                    title="Sign in to a provider",
                )
            )
            return
        parts = arg.split()
        if len(parts) > 2 or not parts or parts[0].startswith("-") or (len(parts) == 2 and parts[1] not in ("--api-key", "--no-browser")):
            app.status_line = "Usage: /login provider [--api-key|--no-browser] · never paste a key into the composer"
            return
        if not app.terminal.is_tty:
            app.status_line = "Use voidcode auth login in an interactive terminal"
            return
        try:
            with app._terminal_read_lock, app.terminal.suspend_for_child():
                result = subprocess.run([sys.executable, "-m", "voidcode", "--workspace", str(workspace), "auth", "login", *parts], check=False)
        except KeyboardInterrupt:
            app.status_line = "Login cancelled · draft kept"
            return
        except OSError:
            app.status_line = "Could not start login · run voidcode auth login in a terminal"
            return
        if result.returncode != 0:
            app.status_line = "Login did not complete · draft kept"
            return
        app.status_line = "Login saved · choose a model to adopt it, or /reload to keep the current model"
        if app.model_missing:
            self.show_model_setup()

    def tui_model(self, arg: str) -> None:
        """Choose from shipped model IDs locally; remote clients show admitted state."""
        app = self._app
        if arg:
            self.tui_switch_model("model", arg)
            return
        if not app.client.capabilities.supports(ClientCapability.MODEL_SWITCH):
            model = app.state.upgrade.model if app.state.upgrade is not None else None
            app.terminal.commit_rows(
                [
                    app.styles.render("accent", "=== Model (admitted) ==="),
                    f"  model: {_safe(_model_segment(model))}",
                    f"  effort: {_safe(_effort_segment(model) or 'unknown')}",
                    f"  supported levels: {_safe(_levels_text(model))}",
                ]
            )
            return
        target = self._model_switch_target(ClientCapability.MODEL_SWITCH)
        if target is None:
            return
        workspace, revision = target
        picker = InteractiveModelPicker(revision_id=revision)
        app.state.overlays.show(picker)
        session_id, generation = app.state.session_id, app._generation
        app._work.submit(
            "ModelCatalog",
            lambda: app.event_queue.put(operations.load_model_choices(workspace, picker=picker, session_id=session_id, generation=generation)),
        )

    def tui_effort(self, arg: str) -> None:
        """Open a picker locally when reasoning levels are declared, or show/set effort."""
        app = self._app
        model = app.state.upgrade.model if app.state.upgrade is not None else None
        if not arg:
            if app.client.capabilities.supports(ClientCapability.THINKING_SWITCH) and model is not None and model.reasoning_levels:
                target = self._model_switch_target(ClientCapability.THINKING_SWITCH)
                if target is None:
                    return
                _workspace, revision = target
                current = _effort_segment(model)
                options = tuple(
                    ChoiceOption(
                        id=level,
                        label=f"{level} [current]" if level == current else level,
                        recommended=level == current,
                    )
                    for level in model.reasoning_levels
                )
                app.state.overlays.show(
                    InteractiveChoices(
                        ChoicesViewData(options=options, action=TuiOverlayAction.SELECT_EFFORT, argument_name="level"),
                        revision_id=revision,
                        title="Select reasoning effort",
                    )
                )
                return
            app.terminal.commit_rows(
                [
                    app.styles.render("accent", "=== Effort (admitted) ==="),
                    f"  current: {_safe(_effort_segment(model) or 'unknown')}",
                    f"  supported levels: {_safe(_levels_text(model))}",
                ]
            )
            return
        if arg.lstrip("+-").isdigit():
            app.terminal.commit_rows([app.styles.fg("error", "Numeric budgets are hidden here: choose a supported level from /effort")])
            return
        self.tui_switch_model("reasoning_effort", arg)

    def _model_switch_target(self, capability: ClientCapability, *, expected_revision: str | None = None) -> tuple[Path, str] | None:
        app = self._app
        if not app.client.capabilities.supports(capability):
            app.terminal.commit_rows([app.styles.fg("error", "Model config lives with the server: switch from the server workspace")])
            return None
        if app.state.upgrade is not None and app.state.upgrade.fenced:
            app.terminal.commit_rows([app.styles.fg("error", "Core is draining for an upgrade; retry after it restarts")])
            return None
        if self._configuration_busy():
            return None
        if (
            app.state.working.run_active
            or app.state.working.commands_in_flight
            or app.state.overlays.approval is not None
            or app.state.gates.confirmations
            or app.state.gates.asks
            or isinstance(app.state.overlays.active, InteractiveConfirmation)
        ):
            app.terminal.commit_rows([app.styles.fg("error", "Session is busy: wait for current work or resolve the gate first")])
            return None
        if app._workspace_dir is None:
            app.terminal.commit_rows([app.styles.fg("error", "No workspace: cannot rewrite configuration")])
            return None
        if not app.catalog_revision:
            catalog.get(app, retry=True)
            if not app.catalog_revision:
                catalog.unavailable(app)
                return None
        if expected_revision is not None and expected_revision != app.catalog_revision:
            app.terminal.commit_rows([app.styles.fg("error", "Model catalog is stale; reopen /model")])
            return None
        return Path(app._workspace_dir), app.catalog_revision

    def tui_switch_model(self, field: Literal["model", "reasoning_effort"], value: str, *, expected_revision: str | None = None) -> None:
        """Rewrite the workspace model section and reload once, entirely off the UI thread."""
        app = self._app
        capability = ClientCapability.MODEL_SWITCH if field == "model" else ClientCapability.THINKING_SWITCH
        target = self._model_switch_target(capability, expected_revision=expected_revision)
        if target is None:
            return
        if field == "reasoning_effort":
            model = app.state.upgrade.model if app.state.upgrade is not None else None
            levels = model.reasoning_levels if model is not None else ()
            if levels and value not in levels:
                app.terminal.commit_rows([app.styles.fg("error", f"Unsupported level for this model: {_safe(value)} ({_safe(_levels_text(model))})")])
                return
        workspace, revision = target
        session_id = app.state.session_id
        client = app.client
        label = "effort" if field == "reasoning_effort" else field
        self._submit_workspace_configuration(
            "activation",
            f"Switching {label}...",
            lambda: operations.switch_model(client, workspace=workspace, field=field, value=value, revision=revision, session_id=session_id),
        )

    def _configuration_busy(self, *, keep_draft: bool = False) -> bool:
        app = self._app
        if app.state.workspace_config_in_flight is None:
            return False
        suffix = " — draft kept" if keep_draft else ""
        app.terminal.commit_rows([app.styles.fg("error", f"Configuration switch in progress: wait for it to finish, then retry{suffix}")])
        return True

    def _submit_workspace_configuration(
        self,
        kind: Literal["activation", "theme"],
        status: str,
        operation: Callable[[], events.ModelSwitchDoneEvent | events.ThemeSavedEvent],
    ) -> None:
        app = self._app
        app.status_line = status
        if kind == "activation":
            # Start a new activation: a repeated revision is not the same request.
            app.state.suppressed_reload_revision = None
        app.state.workspace_config_in_flight = kind
        submitted = app._work.submit("WorkspaceConfiguration", lambda: app.event_queue.put(operation()))
        if submitted is None:
            app.state.workspace_config_in_flight = None

    def dispatch_shortcut(self, descriptor: CommandDescriptor) -> None:
        """Run one cached catalog chord without touching the composer draft."""
        app = self._app
        if app.state.upgrade is not None and app.state.upgrade.fenced:
            app.set_connection_status("Core is draining for an upgrade; retry after it restarts")
            return
        if descriptor.has_input:
            app._prepare_command_input_async(descriptor)
            return
        app._dispatch_catalog_command(descriptor, "")

    def dispatch_catalog_command(self, cmd_desc: CommandDescriptor, arg_str: str) -> bool:
        """False when local argument parsing failed: the caller can keep the draft."""
        # The revision of the catalog this descriptor was read from.
        app = self._app
        revision = app.catalog_revision
        if cmd_desc.owner == "core" and cmd_desc.name == "reload" and self._configuration_busy(keep_draft=True):
            return False
        if not arg_str and cmd_desc.has_input:
            app._prepare_command_input_async(cmd_desc)
            return True
        # Core read commands answer through the session client; plugin commands and run/resume
        # already project through durable events. Classify by contract metadata,
        # never by a client-side command name list.
        effects = frozenset(cmd_desc.effects)
        surface_result = cmd_desc.owner == "core" and effects <= {ToolEffect.READ}

        schema = cmd_desc.argument_schema
        raw_properties = schema.get("properties")
        properties: dict[str, object] = (
            {name: value for name, value in raw_properties.items() if isinstance(name, str)} if isinstance(raw_properties, Mapping) else {}
        )
        raw_required = schema.get("required")
        required = tuple(name for name in raw_required if isinstance(name, str)) if isinstance(raw_required, (list, tuple)) else ()

        arguments: dict[str, object]
        if not arg_str and required and properties:
            from voidcode.sdk.views import ChoiceOption, FormField, FormFieldType, FormViewData

            field_types: dict[str, FormFieldType] = {"string": "text", "integer": "integer", "number": "number", "boolean": "boolean"}
            fields_built: list[FormField] = []
            can_build_form = True
            for name, spec in properties.items():
                if not isinstance(spec, Mapping):
                    can_build_form = False
                    break
                effective_spec: Mapping[str, object] = spec
                type_name = effective_spec.get("type")
                if not isinstance(type_name, str) and isinstance((any_of := effective_spec.get("anyOf")), (list, tuple)):
                    non_null = [item for item in any_of if isinstance(item, Mapping) and item.get("type") != "null"]
                    if len(non_null) == 1:
                        effective_spec = non_null[0]
                        type_name = effective_spec.get("type")
                enum_vals = effective_spec.get("enum")
                if isinstance(enum_vals, (list, tuple)) and enum_vals and all(isinstance(v, str) and v for v in enum_vals):
                    fields_built.append(
                        FormField(
                            name=name,
                            label=str(spec.get("description") or name),
                            field_type="text",
                            required=name in required,
                            options=tuple(ChoiceOption(id=v, label=v) for v in enum_vals),
                        )
                    )
                    continue
                if not isinstance(type_name, str) or type_name not in field_types:
                    can_build_form = False
                    break
                fields_built.append(
                    FormField(
                        name=name,
                        label=str(spec.get("description") or name),
                        field_type=field_types[type_name],
                        required=name in required,
                    )
                )
            if can_build_form and fields_built:
                app.state.overlays.show(
                    InteractiveForm(
                        FormViewData(fields=tuple(fields_built), action=cmd_desc.name),
                        action_schema=schema,
                        revision_id=revision,
                        title=cmd_desc.description,
                    )
                )
                return True
            path = command_label(cmd_desc)
            guidance = (
                f"Usage: {command_usage(cmd_desc)}"
                if isinstance(cmd_desc.entry, SlashEntry) and cmd_desc.entry.hint
                else f"See /help {cmd_desc.name} for usage."
            )
            app.terminal.commit_rows(
                [
                    app.styles.fg("error", f"{path} requires JSON arguments ({', '.join(required)})."),
                    app.styles.fg("dim", _safe(guidance)),
                ]
            )
            return False
        if not arg_str:
            arguments = {}
        elif isinstance(cmd_desc.entry, SlashEntry) and cmd_desc.entry.argument is not None and not arg_str.lstrip().startswith("{"):
            arg_name = cmd_desc.entry.argument
            arg_spec = properties.get(arg_name)
            arg_value: object = arg_str
            stripped = arg_str.strip()
            if isinstance(arg_spec, Mapping) and arg_spec.get("type") == "integer":
                try:
                    if not stripped.lstrip("+-").isdecimal():
                        raise ValueError("expected a decimal integer")
                    arg_value = int(stripped)
                except ValueError:
                    app.terminal.commit_rows(
                        [app.styles.fg("error", f"Invalid integer for {arg_name}: enter one decimal integer within supported range — draft kept")]
                    )
                    return False
            arguments = {arg_name: arg_value}
        else:
            try:
                parsed = json.loads(arg_str)
                if isinstance(parsed, dict):
                    # The SDK snapshot must be representable, even when Python's
                    # decoder accepts deeper containers or non-finite numbers.
                    # Keep ordinary JSON wire containers for either client arm.
                    own_json_object(parsed)
            except (ValueError, RecursionError) as exc:
                hint = f" ({', '.join(properties)})" if properties else ""
                if isinstance(exc, json.JSONDecodeError):
                    reason = f"{exc.msg} (line {exc.lineno}, column {exc.colno})"
                elif isinstance(exc, RecursionError):
                    reason = "nested JSON is too deep"
                else:
                    reason = "JSON number is too large or not finite"
                app.terminal.commit_rows([app.styles.fg("error", f"Arguments must be valid JSON{hint}: {reason} — draft kept")])
                return False
            else:
                if not isinstance(parsed, dict):
                    app.terminal.commit_rows([app.styles.fg("error", "Arguments must be a JSON object — draft kept")])
                    return False
                arguments = parsed

        if cmd_desc.owner == "core" and cmd_desc.name == "reload" and not arguments:
            session_id, client = app.state.session_id, app.client
            self._submit_workspace_configuration(
                "activation", "Reloading configuration...", lambda: operations.reload_workspace(client, revision=revision, session_id=session_id)
            )
            return True

        path = command_label(cmd_desc)
        app.status_line = f"Dispatching {path}..."
        app._invoke_async(cmd_desc.name, arguments, revision, surface_result=surface_result, display_name=path.removeprefix("/"))
        return True

    def dispatch_prefix_command(self, match: PrefixMatch) -> None:
        """Invoke the declared field with the complete raw prefix tail."""
        app = self._app
        descriptor = match.target
        entry = match.entry
        if descriptor is None or entry is None:
            return
        if match.revision != app.catalog_revision:
            app.status_line = "Prefix command is stale; submit the current draft again"
            return
        effects = frozenset(descriptor.effects)
        surface_result = descriptor.owner == "core" and effects <= {ToolEffect.READ}
        command_text = match.arguments.strip()
        if command_text:
            app.terminal.commit_rows([app.styles.fg("dim", _safe(f"{entry.prefix} {command_text}"))])
        app.status_line = f"Dispatching {entry.label}..."
        app._invoke_async(
            descriptor.name,
            {entry.argument: match.arguments},
            match.revision,
            surface_result=surface_result,
            display_name=entry.label,
        )
