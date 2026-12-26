"""Key routing, composer actions, and image-attachment collaborator for ``CoreTuiApp``."""

from __future__ import annotations

import shlex
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from voidcode.sdk._client_protocol import ClientCapability
from voidcode.sdk._client_run_models import MAX_PROMPT_BYTES, MAX_PROMPT_CHARS
from voidcode.sdk.provider import ImageAttachment

from . import catalog, events
from .attachments import (
    MAX_PENDING_IMAGES,
    AttachmentError,
    PendingImage,
    format_bytes,
    load_image_file,
)
from .clipboard_image import ClipboardImageUnavailable, read_clipboard_image
from .composer import SHELL_ESCAPE_PREFIX, ComposerAction, ComposerOutcome
from .formatting import action_hint
from .formatting import (
    normalize_chord as _normalize_chord,
)
from .formatting import (
    safe as _safe,
)
from .formatting import (
    slash_display as _slash_display,
)
from .keys import Key
from .rendering import QUIT_ARM_SECONDS
from .term import copy_to_clipboard

if TYPE_CHECKING:
    from .terminal_app import CoreTuiApp


#: A lone ESC byte is ambiguous until no further input follows.
_ESCAPE_FLUSH_SECONDS = 0.05
#: One typed image path is bounded like any other client-side text buffer.
_MAX_ATTACHMENT_PATH_CHARS = 4096


class InputRouter:
    """Route decoded terminal bytes, shortcuts, composer submissions, and image attachments."""

    def __init__(self, app: CoreTuiApp) -> None:
        self._app = app

    def handle_input_bytes(self, chunk: bytes, *, arrived_at: float | None = None) -> bool:
        """Decode bytes and dispatch keys; empty input only flushes a due escape. Returns True if any key dispatched."""
        app = self._app
        now = time.monotonic()
        stamp = arrived_at if arrived_at is not None else now
        handled = False
        if chunk and app._escape_flush_at and stamp >= app._escape_flush_at:
            # Backlogged chunk past the window: resolve the pending escape first
            # so it can never merge into unrelated later bytes.
            app._escape_flush_at = 0.0
            flushed = app.key_decoder.flush()
            handled = bool(flushed)
            if self.dispatch_keys(flushed):
                return True
            now = time.monotonic()
        if chunk:
            # A lone ESC is ambiguous until no further bytes follow: the standard
            # disambiguation window resolves it as Esc.
            app._escape_flush_at = stamp + _ESCAPE_FLUSH_SECONDS
            keys = list(app.key_decoder.feed(chunk))
        elif app._escape_flush_at and now >= app._escape_flush_at:
            app._escape_flush_at = 0.0
            keys = app.key_decoder.flush()
        else:
            keys = []
        if self.dispatch_keys(keys):
            return True
        return handled or bool(keys)

    def dispatch_keys(self, keys: list[Key]) -> bool:
        """Dispatch decoded keys; returns True when quitting (caller must stop)."""
        app = self._app
        for key in keys:
            # Explicit input takes ownership of the launch draft before asynchronous readiness.
            app._initial_prompt_pending = False
            if key.name == "escape" and (app.state.overlays.approval is not None or app.state.overlays.active is not None):
                # The decoder names the raw byte "escape"; the overlays speak
                # "esc". The composer keeps the decoder's own name.
                key = Key("esc")
            if key.name == "ctrl+c":
                if app.state.attachment_path is not None:
                    app.state.attachment_path = None
                    app.status_line = "Image attach cancelled"
                    continue
                if app.state.working.run_active:
                    now = time.monotonic()
                    if now - app.state.quit_armed_at < QUIT_ARM_SECONDS:
                        app.running = False
                        return True
                    app.state.quit_armed_at = now
                    if not app.state.working.cancel_pending:
                        app._cancel_active_run()
                    app.status_line = "Cancelling run… · press Ctrl+C again to exit"
                    continue
                if app.composer.value and app.state.overlays.approval is None and app.state.overlays.active is None:
                    app.composer.clear_for_recall()
                    app.status_line = ""
                    app.state.quit_armed_at = float("-inf")
                    continue
                now = time.monotonic()
                if now - app.state.quit_armed_at < QUIT_ARM_SECONDS:
                    app.running = False
                    return True
                app.state.quit_armed_at = now
                continue
            app.state.quit_armed_at = float("-inf")
            if (
                key.name == "ctrl+d"
                and not app.composer.value
                and app.state.attachment_path is None
                and not len(app.state.pending_images)
                and app.state.overlays.approval is None
                and app.state.overlays.active is None
            ):
                if app.state.working.run_active:
                    app.status_line = "Run is active — press Ctrl+C to cancel, or type /quit to exit"
                    continue
                app.running = False
                return True
            if app.state.overlays.approval is not None:
                if app.state.overlays.approval_input_guarded():
                    continue
                app._overlay_actions.handle_approval_key(key)
            elif app.state.overlays.active is not None:
                app._handle_overlay_key(key)
            else:
                app._handle_composer_key(key)
        return False

    def handle_composer_key(self, key: Key) -> None:
        app = self._app
        app.clear_loading_status()
        app._follower.abort_interaction()
        name = key.name
        if app.state.attachment_path is not None:
            self._handle_attachment_path_key(key)
            return
        chord = _normalize_chord(name)
        if chord in app._shortcut_bindings:
            # A catalog chord: never through the composer, never as slash text.
            app._commands.dispatch_shortcut(app._shortcut_bindings[chord])
            return
        if chord in app._shortcut_conflicts:
            claimants = ", ".join(f"/{_slash_display(entry)}" for entry in app._shortcut_conflicts[chord])
            app.terminal.commit_rows([app.styles.fg("warning", f"Shortcut {name} is claimed by {claimants}; no action bound")])
            return
        client_action = app._client_key_bindings.get(chord)
        if client_action == "image.attach_path":
            self.begin_attachment_path()
            return
        if client_action == "image.attach_clipboard":
            self.attach_clipboard_image()
            return
        if client_action == "image.remove_last":
            self._remove_last_image()
            return
        if client_action == "theme.picker":
            app._commands.tui_theme("")
            return
        if client_action == "copy.picker":
            app._sessions.show_copy_picker()
            return
        if client_action == "live_view.open":
            self._open_active_live_view()
            return
        if client_action == "palette.open":
            app._sessions.open_palette()
            return
        if client_action == "composer.edit":
            app._sessions.edit_in_external_editor()
            return
        if not app.catalog_revision and "+" in chord and client_action is None and not app.composer.owns_key(chord):
            # A modified chord the composer does not own can only be a catalog
            # shortcut; with no catalog it must say so instead of doing nothing.
            catalog.get(app, retry=True)
            return
        if client_action == "artifacts.open":
            app._artifacts.show_truncated_output()
            return
        if client_action == "thinking.toggle":
            app._sessions.toggle_thinking()
            return
        if client_action == "followup.withdraw":
            app._commands.withdraw_last_followup()
            return
        if name == "enter" and not app.composer.completion:
            draft = app.composer.value
            prefix_match = app._input_catalog.resolve_prefix(draft)
            if (draft.startswith(SHELL_ESCAPE_PREFIX) and not draft[1:].strip()) or (prefix_match is not None and not prefix_match.arguments.strip()):
                return
            line = draft.strip()
            if len(app.state.pending_images) and not line:
                app.status_line = "Attached images are not sent alone — write a prompt; images kept"
                return
            if line and not line.startswith("/") and prefix_match is None and not draft.startswith(SHELL_ESCAPE_PREFIX):
                if app.state.workspace_config_in_flight == "activation":
                    app.status_line = "Configuration switch in progress · draft kept"
                    return
                if app.terminal.is_tty and app.state.upgrade is None and app.client.capabilities.supports(ClientCapability.MODEL_SWITCH):
                    app.status_line = "Checking model readiness · draft kept"
                    app._streams.refresh_health_async()
                    return
                if app.model_missing:
                    app._commands.show_model_setup()
                    return
            if line and not line.startswith("/") and not self._prompt_size_ok(line):
                return
        prefix_draft = app.composer.value
        if name == "tab" and (prefix_draft.startswith(SHELL_ESCAPE_PREFIX) or app._input_catalog.is_prefix(prefix_draft)):
            if app.composer.completion:
                selected = app.composer.completion[app.composer.completion_index]
                if app._completion.path_replacement(selected) is None:
                    app.composer.set_completion(())
                    app._sync_input_completion()
            if not app.composer.completion:
                if not app.catalog_revision:
                    catalog.get(app, retry=True)
                if not app.catalog_revision:
                    catalog.unavailable(app)
                    return
                match = app._input_catalog.resolve_prefix(prefix_draft)
                if match is None or match.target is None or match.entry is None:
                    message = (
                        "Shell path completion unavailable: no admitted command uses `!`"
                        if prefix_draft.startswith(SHELL_ESCAPE_PREFIX)
                        else "Prefix path completion unavailable: no admitted command"
                    )
                    app.status_line = message
                    return
                message = app._completion.request_shell_path_completion(
                    catalog=app._input_catalog,
                    entry=match.entry,
                    session_id=app.state.session_id,
                    generation=app._generation,
                )
                app.status_line = message or ""
                return
        if name in ("enter", "tab") and app.composer.completion:
            selected = app.composer.completion[app.composer.completion_index]
            replacement = app._completion.path_replacement(selected)
            if replacement is not None:
                app.composer.accept_completion_with(replacement.text, cursor_before_suffix=replacement.cursor_before_suffix)
                app._sync_input_completion()
                return
            expanded = app._input_catalog.expand(selected, tab=name == "tab")
            if expanded is not None:
                app.composer.accept_completion_with(expanded)
                app._sync_input_completion()
                return
        selected_match = False
        if name == "enter" and app.composer.completion:
            selected = app.composer.completion[app.composer.completion_index]
            crange = app.composer.completion_range
            if crange is not None:
                selected_match = app.composer.value[crange[0] : crange[1]] == selected
            else:
                selected_match = app.composer.value == selected
        if selected_match:
            app.composer.set_completion(())
        elif name in ("enter", "tab", "up", "down", "escape") and (app.composer.completion or name in ("tab", "up", "down", "escape")):
            was_open = bool(app.composer.completion)
            outcome = app.composer.handle_key(key)
            if name in ("up", "down") and app.composer.completion:
                app._completion.sync_preview(session_id=app.state.session_id, generation=app._generation)
            elif name not in ("up", "down") or not app.composer.completion:
                app._sync_input_completion(dismissed=(was_open and name in ("enter", "tab")) or name == "escape")
            self.outcome(outcome)
            return
        outcome = app.composer.handle_key(key)
        app._sync_input_completion()
        self.outcome(outcome)

    def submit_initial_prompt(self) -> None:
        """Submit the startup instruction through the ordinary composer and prompt dispatch."""
        app = self._app
        draft = app.composer.value
        line = draft.strip()
        if not line:
            return
        if line.startswith("/") or draft.startswith(SHELL_ESCAPE_PREFIX) or app._input_catalog.resolve_prefix(draft) is not None:
            app.status_line = "Initial prompt kept · press Enter to invoke the command explicitly"
            return
        if not self._prompt_size_ok(line):
            return
        self.outcome(app.composer.handle_key(Key("enter")))

    def _prompt_size_ok(self, line: str) -> bool:
        nchars = len(line)
        nbytes = len(line.encode("utf-8"))
        if nchars > MAX_PROMPT_CHARS or nbytes > MAX_PROMPT_BYTES:
            self._app.status_line = (
                f"Prompt too large ({nchars} chars, {nbytes} bytes; "
                f"max {MAX_PROMPT_CHARS} chars, {MAX_PROMPT_BYTES} bytes) — draft kept, nothing sent"
            )
            return False
        return True

    def outcome(self, outcome: ComposerOutcome) -> None:
        app = self._app
        if outcome.action == ComposerAction.CANCEL_TURN:
            app._cancel_active_run()
        elif outcome.action == ComposerAction.INTERRUPT:
            app.running = False
        elif outcome.action == ComposerAction.COPY and outcome.text is not None:
            try:
                copy_to_clipboard(outcome.text)
            except ValueError as exc:
                app.status_line = f"Copy failed: {exc} — draft kept"
            except OSError as exc:
                app.status_line = f"Copy failed: {exc}"
            else:
                nbytes = len(outcome.text.encode("utf-8"))
                app.status_line = f"Copied {nbytes} bytes to clipboard"
        elif outcome.action == ComposerAction.SUBMIT and outcome.text is not None:
            raw_line = outcome.text
            line = raw_line.strip()
            if not line:
                return
            if line.startswith("/"):
                if app._dispatch_slash_command(line) is False:
                    app.composer.set_text(outcome.text)
                return
            catalog.get(app, retry=True)
            if not app.catalog_revision:
                catalog.unavailable(app)
                app.composer.set_text(outcome.text)
                return
            prefix_match = app._input_catalog.resolve_prefix(raw_line)
            if raw_line.startswith(SHELL_ESCAPE_PREFIX) or prefix_match is not None:
                if prefix_match is None or prefix_match.target is None or prefix_match.entry is None:
                    message = (
                        "Shell entry unavailable: no command is admitted for `!`"
                        if raw_line.startswith(SHELL_ESCAPE_PREFIX)
                        else "Prefix entry unavailable: no command is admitted"
                    )
                    app.terminal.commit_rows([app.styles.fg("warning", f"{message} — draft kept")])
                    app.composer.set_text(outcome.text)
                    return
                if not prefix_match.arguments.strip():
                    app.composer.set_text(outcome.text)
                    return
                app._commands.dispatch_prefix_command(prefix_match)
                return
            images = app.state.pending_images.take()
            if images:
                app._dispatch_user_prompt(line, images=images)
            else:
                app._dispatch_user_prompt(line)

    def begin_attachment_path(self) -> None:
        """Open the one-line path prompt without touching the composer draft or caret."""
        app = self._app
        if len(app.state.pending_images) >= MAX_PENDING_IMAGES:
            self._commit_attachment_failure(f"At most {MAX_PENDING_IMAGES} images can be attached to one prompt; remove one first")
            return
        app.composer.set_completion(())
        app.composer.completion_descriptions = {}
        app._completion.cancel()
        app.state.attachment_path = ""
        app.status_line = "Image path: type a path, Enter to attach, Esc to cancel — draft kept"

    def _handle_attachment_path_key(self, key: Key) -> None:
        """Consume keys for the path prompt; the normal composer never sees them."""
        app = self._app
        assert app.state.attachment_path is not None
        name = key.name
        if name in ("esc", "escape"):
            app.state.attachment_path = None
            app.status_line = "Image attach cancelled"
            return
        if name == "enter":
            path_text = app.state.attachment_path.strip()
            app.state.attachment_path = None
            if not path_text:
                app.status_line = "Image attach cancelled: no path entered"
                return
            self.attach_image_paths(self._attachment_paths(path_text))
            return
        if name == "backspace":
            app.state.attachment_path = app.state.attachment_path[:-1]
            return
        if name == "delete":
            return
        if name == "ctrl+u":
            app.state.attachment_path = ""
            return
        if name == "paste":
            self._append_attachment_path(key.text)
            return
        if key.text and not name.startswith(("alt+", "ctrl+")):
            self._append_attachment_path(key.text)

    def _append_attachment_path(self, text: str) -> None:
        app = self._app
        assert app.state.attachment_path is not None
        clean = text.replace("\x00", "").replace("\r", " ").replace("\n", " ")
        if not clean:
            return
        if len(app.state.attachment_path) + len(clean) > _MAX_ATTACHMENT_PATH_CHARS:
            app.status_line = f"Image path is too long (max {_MAX_ATTACHMENT_PATH_CHARS} characters)"
            return
        app.state.attachment_path += clean

    def _attachment_paths(self, raw: str) -> tuple[str, ...]:
        """One existing path with spaces wins; otherwise honour shell-style quoting."""
        text = raw.strip()
        if not text:
            return ()
        try:
            if Path(text).expanduser().exists():
                return (text,)
        except OSError:
            pass
        try:
            paths = tuple(shlex.split(text))
        except ValueError:
            return (text,)
        return paths or (text,)

    def attach_image_paths(self, paths: Sequence[str]) -> None:
        """Validate and attach explicitly named paths; every refusal is visible."""
        attached = 0
        for path_text in paths:
            try:
                image = load_image_file(path_text)
            except AttachmentError as exc:
                self._commit_attachment_failure(f"Image attach failed: {exc}")
                continue
            if self.accept_pending_image(image):
                attached += 1
        if attached:
            label = f"Attached {image.label}" if attached == 1 else f"Attached {attached} images"
            self.announce_pending_images(label)

    def attach_clipboard_image(self) -> None:
        """Read one image off the desktop clipboard without blocking the UI thread."""
        app = self._app
        if len(app.state.pending_images) >= MAX_PENDING_IMAGES:
            self._commit_attachment_failure(f"At most {MAX_PENDING_IMAGES} images can be attached to one prompt; remove one first")
            return
        app.status_line = "Reading image from clipboard…"
        session_id = app.state.session_id
        generation = app._generation

        def worker() -> None:
            try:
                image = read_clipboard_image()
            except ClipboardImageUnavailable as exc:
                app.event_queue.put(
                    events.ClipboardImageEvent(error=f"Clipboard image unavailable: {exc}", session_id=session_id, generation=generation)
                )
            except AttachmentError as exc:
                app.event_queue.put(
                    events.ClipboardImageEvent(error=f"Clipboard image rejected: {exc}", session_id=session_id, generation=generation)
                )
            except Exception as exc:  # noqa: BLE001 - the UI must surface every clipboard failure
                app.event_queue.put(
                    events.ClipboardImageEvent(error=f"Clipboard image unavailable: {exc}", session_id=session_id, generation=generation)
                )
            else:
                app.event_queue.put(events.ClipboardImageEvent(image=image, session_id=session_id, generation=generation))

        app._work.submit("ClipboardImage", worker)

    def accept_pending_image(self, image: PendingImage) -> bool:
        try:
            self._app.state.pending_images.add(image)
        except AttachmentError as exc:
            self._commit_attachment_failure(f"Image attachment rejected: {exc}")
            return False
        return True

    def announce_pending_images(self, prefix: str) -> None:
        app = self._app
        total = format_bytes(app.state.pending_images.total_bytes)
        hint = action_hint(app.effective_shortcut_for, "image.remove_last", "removes the last")
        app.status_line = f"{prefix} · {len(app.state.pending_images)}/{MAX_PENDING_IMAGES} images · {total}{hint}"

    def restore_attachments(self, attachments: Sequence[ImageAttachment]) -> None:
        """Put rejected/failed prompt images back once, without overwriting newer ones."""
        for attachment in attachments:
            try:
                self._app.state.pending_images.add(PendingImage.from_attachment(attachment))
            except AttachmentError as exc:
                self._commit_attachment_failure(f"Image attachment not restored: {exc}")

    def _remove_last_image(self) -> None:
        app = self._app
        try:
            removed = app.state.pending_images.remove_last()
        except AttachmentError as exc:
            self._commit_attachment_failure(str(exc))
            return
        remaining = len(app.state.pending_images)
        app.status_line = f"Removed {removed.label} · {remaining}/{MAX_PENDING_IMAGES} images attached"

    def _commit_attachment_failure(self, message: str, *, tone: str = "error") -> None:
        app = self._app
        safe_message = _safe(message)
        app.terminal.commit_rows([app.styles.fg(tone, safe_message)])
        app.status_line = safe_message

    def _open_active_live_view(self) -> None:
        """Trigger the first active live strip's declared ``live_action``."""
        app = self._app
        target = next((view for view in app.state.live_views if view.is_live_strip and view.live_action is not None), None)
        if target is None or target.live_action is None:
            app.status_line = "No interactive live view is active"
            return
        action = target.live_action
        commands = catalog.get(app, retry=True)
        if not app.catalog_revision:
            catalog.unavailable(app)
            return
        descriptor = next((item for item in commands if item.name == action.action), None)
        if descriptor is None:
            app.status_line = f"Live view action unavailable: {_safe(action.action)}"
            return
        if action.prepare_input:
            app._prepare_command_input_async(descriptor, arguments=dict(action.arguments))
        else:
            app._invoke_async(descriptor.name, dict(action.arguments), app.catalog_revision)
