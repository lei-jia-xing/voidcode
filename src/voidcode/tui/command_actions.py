"""Extracted CoreTuiApp behavior: command actions.

Methods are applied to the app through RuntimeActions mixins; the facade stays in
terminal_app.py and owns composition, not these responsibilities.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from voidcode.sdk._client_common import CoreClientError
from voidcode.sdk._client_protocol import ClientCapability
from voidcode.sdk._client_run_models import RunSpec
from voidcode.sdk.command_help import command_label
from voidcode.sdk.commands import CommandDescriptor, SlashEntry
from voidcode.sdk.tools import (
    ToolEffect,
)
from voidcode.tui.gates import (
    approval_gate_from_payload,
)

from . import catalog, events, operations
from .attachments import (
    PendingImage,
)
from .formatting import (
    effort_segment as _effort_segment,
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
    InteractiveConfirmation,
    InteractiveForm,
    InteractiveModelPicker,
    InteractiveThemePicker,
    ThemeEntry,
)

if TYPE_CHECKING:
    from .terminal_app import CoreTuiApp


class CommandActions:
    def _dispatch_user_prompt(self: CoreTuiApp, prompt: str, *, images: Sequence[PendingImage] = ()) -> None:
        # No optimistic commit: the durable core.user_message event is the one
        # and only source of the prompt row on screen.
        attachments = tuple(image.attachment for image in images)
        if self.state.upgrade is not None and self.state.upgrade.fenced:
            # Never queue a prompt behind a fence: the user re-sends after
            # reconnect. Composer._submit already cleared the draft, so restore
            # the exact text — but never overwrite a newer draft the user typed
            # while this key was being handled.
            if not self.composer.value.strip():
                self.composer.set_text(prompt)
                self._restore_attachments(attachments)
            self.status_line = "Core is draining for an upgrade; retry after it restarts"
            return
        if self.state.working.run_active:
            session_id, generation = self.state.session_id, self._generation

            def followup_worker() -> None:
                try:
                    res = self.client.run(session_id, RunSpec(prompt, images=attachments))
                    if res.status == "queued":
                        self.event_queue.put(events.FollowupQueuedEvent(session_id=session_id, generation=generation))
                    elif res.status in ("failed", "interrupted") and res.error:
                        self.event_queue.put(
                            events.FollowupFailedEvent(
                                prompt=prompt, error=res.error, images=attachments, session_id=session_id, generation=generation
                            )
                        )
                    else:
                        self.event_queue.put(
                            events.RunStatusEvent(
                                status=res.status,
                                error=res.error,
                                run_id=res.run_id,
                                session_id=session_id,
                                generation=generation,
                            )
                        )
                except Exception as exc:
                    self.event_queue.put(
                        events.FollowupFailedEvent(prompt=prompt, error=str(exc), images=attachments, session_id=session_id, generation=generation)
                    )

            self._work.submit("CoreFollowup", followup_worker)
            return
        self.status_line = ""
        self._mark_run_active()
        session_id, generation = self.state.session_id, self._generation

        def run_worker() -> None:
            try:
                res = self.client.run(session_id, RunSpec(prompt, images=attachments))
                status = res.status
                self.event_queue.put(
                    events.RunStatusEvent(
                        status=status,
                        error=res.error,
                        run_id=res.run_id,
                        session_id=session_id,
                        generation=generation,
                    )
                )
                if status == "waiting" and res.pending_approval is not None:
                    try:
                        gate = approval_gate_from_payload(res.pending_approval, run_id=res.run_id, revision_id=res.revision_id)
                    except ValueError as exc:
                        self._queue_notice(f"Approval receipt malformed: {exc}", tone="error", session_id=session_id, generation=generation)
                    else:
                        self.event_queue.put(events.RunWaitingEvent(gate=gate, session_id=session_id, generation=generation))
            except CoreClientError as exc:
                if exc.code == "upgrade_pending":
                    self.event_queue.put(events.RunRejectedEvent(prompt=prompt, images=attachments, session_id=session_id, generation=generation))
                    self._upgrade_pending_notice("the prompt", session_id=session_id, generation=generation)
                else:
                    self.event_queue.put(events.RunStatusEvent(status="failed", error=str(exc), session_id=session_id, generation=generation))
            except Exception as exc:
                self.event_queue.put(events.RunStatusEvent(status="failed", error=str(exc), session_id=session_id, generation=generation))

        self._work.submit("CoreRun", run_worker)

    def _dispatch_slash_command(self: CoreTuiApp, line: str) -> bool:
        """Dispatch one slash line; False means the draft must be restored."""
        rest = line[1:].strip()
        if not rest:
            return True
        head = rest.split(maxsplit=1)[0]
        catalog.get(self, retry=not self._input_catalog.is_local(head))
        routes = self._input_catalog
        match = routes.resolve(rest)
        if match is not None and match.target is not None:
            if isinstance(match.target, TuiControl):
                self._run_local_control(match.target, match.arguments)
            else:
                self._dispatch_catalog_command(match.target, match.arguments)
            return True
        if not routes.revision:
            catalog.unavailable(self)
            return False
        self.terminal.commit_rows([f"{self.styles.fg('error', f'Unknown command: /{_safe(rest)}')} (type / for suggestions)"])
        if match is None and (hint := routes.namespace_hint(rest)):
            self.terminal.commit_rows([self.styles.fg("muted", _safe(hint))])
        return True

    def _run_local_control(self: CoreTuiApp, control: TuiControl, arg_str: str) -> None:
        name = control.name
        if name == "session":
            verb, _, target = arg_str.partition(" ")
            if verb in ("archive", "unarchive"):
                self._change_session_archive(target.strip() or self.state.session_id, archived=verb == "archive")
            elif verb == "prune-plan":
                self._show_prune_plan(target.strip() or self.state.session_id)
            elif arg_str == "--include-archived":
                self._show_sessions(include_archived=True)
            elif arg_str:
                self._switch_session(arg_str)
            else:
                self._show_sessions()
        elif name == "new":
            self._create_session()
        elif name == "state-gc":
            self._show_state_gc_plan(arg_str)
        elif name == "rewind":
            self._show_rewind(arg_str)
        elif name == "model":
            self._tui_model(arg_str.strip())
        elif name == "effort":
            self._tui_effort(arg_str.strip())
        elif name == "permissions":
            self._show_permissions()
        elif name == "theme":
            self._tui_theme(arg_str.strip())
        elif name == "hotkeys":
            self._show_hotkeys()
        elif name == "palette":
            self._open_palette()
        elif name == "edit":
            self._edit_in_external_editor(arg_str.strip())
        elif name == "views":
            self._show_views(arg_str.strip())
        elif name == "trace":
            self._show_trace()
        elif name == "copy":
            self._show_copy_picker()
        elif name == "export":
            self._export_transcript(arg_str)
        elif name == "quit":
            self.running = False

    def _local_argument_choices(self: CoreTuiApp) -> dict[str, tuple[tuple[str, str], ...]]:
        """Build local argument completion options only when typing a local command's argument."""
        choices: dict[str, tuple[tuple[str, str], ...]] = {}
        model = self.state.upgrade.model if self.state.upgrade is not None else None
        if model is not None and model.reasoning_levels:
            levels = [(lvl, "Reasoning effort level") for lvl in model.reasoning_levels]
            levels.append(("off", "Disable reasoning"))
            choices["effort"] = tuple(levels)
        try:
            raw_themes = theme_entries(self._tui_config, themes_dir=self._themes_dir)
        except ValueError:
            raw_themes = ()
        if raw_themes:
            choices["theme"] = tuple((theme_name, f"{bg} · {src}") for theme_name, bg, src in raw_themes)
        choices["export"] = (
            ("markdown", "Export session transcript as readable Markdown"),
            ("jsonl", "Export raw transcript entries as JSONL"),
        )
        choices["rewind"] = (("last", "Fork back to before your latest prompt"),)
        choices["session"] = (
            ("archive", "Archive the current branch or a root session ID"),
            ("unarchive", "Restore the current branch or a root session ID"),
            ("prune-plan", "Preview pruning and show blockers for an archived branch"),
            ("--include-archived", "Browse all sessions"),
        )
        return choices

    def _tui_theme_config_dir(self: CoreTuiApp) -> Path | None:
        if self._tui_config_dir is not None:
            return self._tui_config_dir
        if self.client.capabilities.supports(ClientCapability.EMBEDDED) and self._workspace_dir is not None:
            return Path(self._workspace_dir)
        return None

    def _tui_theme(self: CoreTuiApp, arg: str) -> None:
        """Open the live theme picker or apply a named theme immediately."""
        if not arg:
            try:
                raw_entries = theme_entries(self._tui_config, themes_dir=self._themes_dir)
            except ValueError as exc:
                self.terminal.commit_rows([self.styles.fg("error", f"Cannot load themes: {_safe(exc)}")])
                return
            entries = tuple(ThemeEntry(name=n, background=bg, source=src) for n, bg, src in raw_entries)
            self.state.overlays.show(InteractiveThemePicker(entries, current_theme=self.styles.theme_name))
            return
        self._commit_theme(arg)

    def _commit_theme(self: CoreTuiApp, name: str) -> None:
        try:
            applied = self._apply_theme(name)
        except ValueError as exc:
            self.terminal.commit_rows([self.styles.fg("error", f"Theme unavailable: {_safe(exc)}")])
            return
        config_dir = self._tui_theme_config_dir()
        if config_dir is None:
            self.status_line = f"Theme set to {applied} (session only)"
            self.terminal.commit_rows([self.styles.fg("success", f"Theme set: {applied}")])
            return
        session_id, generation = self.state.session_id, self._generation
        self.status_line = f"Theme set: {applied}"
        self._work.submit(
            "SaveTheme",
            lambda: self.event_queue.put(operations.save_tui_theme(config_dir, theme=applied, session_id=session_id, generation=generation)),
        )

    def _action_schema(self: CoreTuiApp, name: str) -> Mapping[str, object] | None:
        """The target command's declared argument schema, the form's field authority."""
        for descriptor in catalog.get(self, retry=True):
            if descriptor.name == name:
                return descriptor.argument_schema
        if not self.catalog_revision:
            catalog.unavailable(self)
        return None

    def _refresh_followups(self: CoreTuiApp) -> None:
        session_id, generation = self.state.session_id, self._generation
        self._work.submit(
            "CoreFollowups",
            lambda: self.event_queue.put(operations.load_followups(self.client, session_id=session_id, generation=generation)),
        )

    def _withdraw_last_followup(self: CoreTuiApp) -> None:
        if not self.state.working.queued_followups:
            self.status_line = "No queued follow-ups to edit"
            return
        if self.composer.value.strip():
            self.status_line = "Clear or submit the current draft before recalling a queued follow-up"
            return
        if self.state.working.followup_withdrawing:
            return
        target = self.state.working.queued_followups[-1]
        expected_revision = self.catalog_revision or target.revision_id
        if not expected_revision:
            self.status_line = "Capability revision unknown; retrying catalog"
            catalog.get(self, retry=True)
            return
        self.state.working.followup_withdrawing = True
        self.status_line = "Withdrawing queued follow-up…"
        session_id, generation = self.state.session_id, self._generation
        self._work.submit(
            "CoreWithdrawFollowup",
            lambda: self.event_queue.put(
                operations.withdraw_followup(
                    self.client,
                    session_id=session_id,
                    continuation_id=target.continuation_id,
                    expected_revision=expected_revision,
                    generation=generation,
                )
            ),
        )

    def _tui_model(self: CoreTuiApp, arg: str) -> None:
        """Choose from shipped model IDs locally; remote clients show admitted state."""
        if arg:
            self._tui_switch_model("model", arg)
            return
        if not self.client.capabilities.supports(ClientCapability.MODEL_SWITCH):
            model = self.state.upgrade.model if self.state.upgrade is not None else None
            self.terminal.commit_rows(
                [
                    self.styles.render("accent", "=== Model (admitted) ==="),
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
        self.state.overlays.show(picker)
        session_id, generation = self.state.session_id, self._generation
        self._work.submit(
            "ModelCatalog",
            lambda: self.event_queue.put(operations.load_model_choices(workspace, picker=picker, session_id=session_id, generation=generation)),
        )

    def _tui_effort(self: CoreTuiApp, arg: str) -> None:
        """Show current + supported levels, or set one (declared capability, idle only)."""
        model = self.state.upgrade.model if self.state.upgrade is not None else None
        if not arg:
            self.terminal.commit_rows(
                [
                    self.styles.render("accent", "=== Effort (admitted) ==="),
                    f"  current: {_safe(_effort_segment(model) or 'unknown')}",
                    f"  supported levels: {_safe(_levels_text(model))}",
                ]
            )
            return
        if arg.lstrip("+-").isdigit():
            self.terminal.commit_rows([self.styles.fg("error", "Numeric budgets are hidden here: use a supported named level or off")])
            return
        self._tui_switch_model("reasoning_effort", arg)

    def _model_switch_target(self: CoreTuiApp, capability: ClientCapability, *, expected_revision: str | None = None) -> tuple[Path, str] | None:
        if not self.client.capabilities.supports(capability):
            self.terminal.commit_rows([self.styles.fg("error", "Model config lives with the server: switch from the server workspace")])
            return None
        if self.state.upgrade is not None and self.state.upgrade.fenced:
            self.terminal.commit_rows([self.styles.fg("error", "Core is draining for an upgrade; retry after it restarts")])
            return None
        if (
            self.state.working.run_active
            or self.state.overlays.approval is not None
            or self.state.gates.confirmations
            or self.state.gates.asks
            or isinstance(self.state.overlays.active, InteractiveConfirmation)
        ):
            self.terminal.commit_rows([self.styles.fg("error", "Session is busy: resolve the run or gate first")])
            return None
        if self._workspace_dir is None:
            self.terminal.commit_rows([self.styles.fg("error", "No workspace: cannot rewrite configuration")])
            return None
        if not self.catalog_revision:
            catalog.get(self, retry=True)
            if not self.catalog_revision:
                catalog.unavailable(self)
                return None
        if expected_revision is not None and expected_revision != self.catalog_revision:
            self.terminal.commit_rows([self.styles.fg("error", "Model catalog is stale; reopen /model")])
            return None
        return Path(self._workspace_dir), self.catalog_revision

    def _tui_switch_model(self: CoreTuiApp, field: Literal["model", "reasoning_effort"], value: str, *, expected_revision: str | None = None) -> None:
        """Rewrite the workspace model section and reload once, entirely off the UI thread."""
        capability = ClientCapability.MODEL_SWITCH if field == "model" else ClientCapability.THINKING_SWITCH
        target = self._model_switch_target(capability, expected_revision=expected_revision)
        if target is None:
            return
        if field == "reasoning_effort":
            model = self.state.upgrade.model if self.state.upgrade is not None else None
            levels = model.reasoning_levels if model is not None else ()
            if levels and value != "off" and value not in levels:
                self.terminal.commit_rows(
                    [self.styles.fg("error", f"Unsupported level for this model: {_safe(value)} ({_safe(_levels_text(model))})")]
                )
                return
        workspace, revision = target
        session_id, generation = self.state.session_id, self._generation
        client = self.client
        label = "effort" if field == "reasoning_effort" else field
        self.status_line = f"Switching {label}..."

        self._work.submit(
            "ModelSwitch",
            lambda: self.event_queue.put(
                operations.switch_model(
                    client,
                    workspace=workspace,
                    field=field,
                    value=value,
                    revision=revision,
                    session_id=session_id,
                    generation=generation,
                )
            ),
        )

    def _dispatch_shortcut(self: CoreTuiApp, descriptor: CommandDescriptor) -> None:
        """Run one cached catalog chord without touching the composer draft."""
        if self.state.upgrade is not None and self.state.upgrade.fenced:
            self.status_line = "Core is draining for an upgrade; retry after it restarts"
            return
        if descriptor.has_input:
            self._prepare_command_input_async(descriptor)
            return
        self._dispatch_catalog_command(descriptor, "")

    def _dispatch_catalog_command(self: CoreTuiApp, cmd_desc: CommandDescriptor, arg_str: str) -> None:
        # The revision of the catalog this descriptor was read from.
        revision = self.catalog_revision
        if not arg_str and cmd_desc.has_input:
            self._prepare_command_input_async(cmd_desc)
            return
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
            from voidcode.sdk.views import FormField, FormFieldType, FormViewData

            field_types: dict[str, FormFieldType] = {"string": "text", "integer": "integer", "number": "number", "boolean": "boolean"}
            field_specs: list[tuple[str, Mapping[str, object], FormFieldType]] = []
            for name, spec in properties.items():
                if not isinstance(spec, Mapping):
                    field_specs.clear()
                    break
                type_name = spec.get("type")
                if not isinstance(type_name, str) or type_name not in field_types:
                    field_specs.clear()
                    break
                field_specs.append((name, spec, field_types[type_name]))
            if properties and len(field_specs) == len(properties):
                fields = tuple(
                    FormField(
                        name=name,
                        label=str(spec.get("description") or name),
                        field_type=field_type,
                        required=name in required,
                    )
                    for name, spec, field_type in field_specs
                )
                self.state.overlays.show(
                    InteractiveForm(
                        FormViewData(fields=fields, action=cmd_desc.name),
                        action_schema=schema,
                        revision_id=revision,
                        title=cmd_desc.description,
                    )
                )
                return
        if not arg_str:
            arguments = {}
        elif isinstance(cmd_desc.entry, SlashEntry) and cmd_desc.entry.argument is not None and not arg_str.lstrip().startswith("{"):
            arguments = {cmd_desc.entry.argument: arg_str}
        else:
            try:
                parsed = json.loads(arg_str)
            except json.JSONDecodeError:
                self.terminal.commit_rows([self.styles.fg("error", f"Arguments must be valid JSON: {_safe(arg_str)}")])
                return
            else:
                if not isinstance(parsed, dict):
                    self.terminal.commit_rows([self.styles.fg("error", f"Arguments must be a JSON object: {_safe(arg_str)}")])
                    return
                arguments = parsed

        path = command_label(cmd_desc)
        self.status_line = f"Dispatching {path}..."
        self._invoke_async(cmd_desc.name, arguments, revision, surface_result=surface_result, display_name=path.removeprefix("/"))

    def _dispatch_prefix_command(self: CoreTuiApp, match: PrefixMatch) -> None:
        """Invoke the declared field with the complete raw prefix tail."""
        descriptor = match.target
        entry = match.entry
        if descriptor is None or entry is None:
            return
        if match.revision != self.catalog_revision:
            self.status_line = "Prefix command is stale; submit the current draft again"
            return
        effects = frozenset(descriptor.effects)
        surface_result = descriptor.owner == "core" and effects <= {ToolEffect.READ}
        self.status_line = f"Dispatching {entry.label}..."
        self._invoke_async(
            descriptor.name,
            {entry.argument: match.arguments},
            match.revision,
            surface_result=surface_result,
            display_name=entry.label,
        )
