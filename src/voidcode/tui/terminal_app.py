"""Interactive inline TUI application for the VoidCode core transport."""

from __future__ import annotations

import queue
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal

from voidcode.config import BannerConfig, TuiBorderName, TuiConfig, TuiStyleName, load_config
from voidcode.sdk._client_common import SessionRow
from voidcode.sdk._client_frames import HeadHydration
from voidcode.sdk._client_protocol import SessionTransport
from voidcode.sdk._client_rewind_models import RewindPoint
from voidcode.sdk._client_run_models import ApprovalPolicyListReceipt
from voidcode.sdk._client_stream import StreamCancellation
from voidcode.sdk.commands import CommandDescriptor, PrefixEntry
from voidcode.sdk.tools import ToolResult
from voidcode.sdk.trace import SessionTraceReport
from voidcode.sdk.transcript import TranscriptTool
from voidcode.sdk.views import PluginViewDescriptor
from voidcode.tui.gates import GateChange

from . import catalog, events
from .artifact_actions import ArtifactCoordinator
from .artifact_viewer import InteractiveArtifactViewer
from .attachments import PendingImage
from .chrome import ChromeConfig, resolve_chrome
from .command_actions import CommandCoordinator
from .completion import CompletionController
from .composer import SHELL_ESCAPE_PREFIX, Composer, ComposerOutcome
from .controllers import SessionController, StreamController
from .formatting import StatusLineKind, resolve_keymaps, safe
from .input_actions import InputRouter
from .input_catalog import InputCatalog
from .keys import Key, KeyDecoder
from .output_reuse import CopyableSnippet
from .overlay_actions import OverlayCoordinator
from .rendering import (
    QUIT_ARM_SECONDS,
    BorderStatusSnapshot,
    ComposerSnapshot,
    FrameSnapshot,
    LiveToolSnapshot,
    render_frame,
)
from .runtime import _SPINNER_TICK_SECONDS, RuntimeDriver
from .session_actions import SessionCoordinator
from .session_follower import SessionFollower
from .statusline import StatuslineSnapshot
from .stream_actions import StreamCoordinator
from .styles import SPINNER_FRAMES, Styles
from .term import Terminal, TerminalKittyReply
from .themes import resolve_theme
from .tui_state import TuiState
from .views import (
    InteractiveApproval,
    InteractiveChoices,
    InteractiveConfirmation,
    InteractiveForm,
    InteractiveMarkdown,
    InteractiveUiOverlay,
    OverlayActionSelected,
)
from .work import WorkGroup

#: Immutable ctor/entry default: None at the boundary always means disabled.
_DEFAULT_BANNER = BannerConfig()


def _resolve_configured_styles(
    terminal: Terminal,
    *,
    theme_name: str,
    tui_config: TuiConfig | None,
    themes_dir: Path | None,
    chrome: ChromeConfig,
) -> Styles:
    surfaces = tui_config.surfaces if tui_config is not None else "transparent"
    resolved_theme = (
        None
        if (
            theme_name == "native"
            and surfaces == "transparent"
            and themes_dir is None
            and (tui_config is None or (not tui_config.palette and not tui_config.highlights and "native" not in tui_config.themes))
        )
        else resolve_theme(theme_name, tui_config=tui_config, themes_dir=themes_dir, surfaces=surfaces)
    )
    return Styles(terminal.color_system, theme=resolved_theme, glyphs=chrome.glyphs, surfaces=surfaces)


class CoreTuiApp:
    """RPC-backed inline TUI composing explicit domain collaborators over ``TuiState``."""

    def __init__(
        self,
        client: SessionTransport,
        *,
        session_id: str | None = None,
        continue_latest: bool = False,
        initial_prompt: str | None = None,
        terminal: Terminal | None = None,
        border: TuiBorderName | None = None,
        footer: Literal["full", "compact", "off"] | None = None,
        show_session: bool = False,
        workspace_dir: object = None,
        banner: BannerConfig | None = _DEFAULT_BANNER,
        theme: str | None = None,
        style: TuiStyleName | None = None,
        tui_config: TuiConfig | None = None,
        tui_config_dir: Path | None = None,
        themes_dir: Path | None = None,
    ) -> None:
        if continue_latest and session_id:
            raise ValueError("continue_latest cannot be combined with session_id")
        self.client = client
        self._tui_config = tui_config
        self._tui_config_dir = tui_config_dir
        self._themes_dir = themes_dir
        self._cli_style = style
        self._cli_border = border
        self._cli_footer = footer
        self._cli_theme = theme
        self._cli_show_session = show_session
        self.banner = banner
        self.terminal = terminal or Terminal.open()
        if border is not None and border not in ("lines", "box", "borderless", "rail", "rule", "band", "pi", "field"):
            raise ValueError("border must be one of lines, box, borderless, rail, rule, band, pi, field")
        if footer is not None and footer not in ("full", "compact", "off"):
            raise ValueError("footer must be 'full', 'compact', or 'off'")
        self.chrome: ChromeConfig = resolve_chrome(
            tui_config,
            style_override=style,
            border_override=border,
            footer_override=footer,
        )
        self.border: TuiBorderName = self.chrome.border
        self.footer_mode: Literal["full", "compact", "off"] = self.chrome.footer
        self._has_custom_statusline = bool(
            tui_config is not None and (tui_config.statusline.segments is not None or tui_config.statusline.separator is not None)
        )
        self.show_session = bool(show_session or (tui_config.show_session if tui_config is not None else False))
        self._workspace_dir = None if workspace_dir is None else str(workspace_dir)
        self.owns_terminal = terminal is None
        self._continue_latest = continue_latest
        self._initial_prompt_pending = initial_prompt is not None and bool(initial_prompt.strip())
        self.state = TuiState(session_id=session_id or "", running=False)
        self._stream_controller = StreamController(self.state)
        self._session_controller = SessionController(self.state, self._stream_controller)
        theme_name = theme if theme is not None else (tui_config.theme if tui_config is not None else "native")
        self.styles = _resolve_configured_styles(
            self.terminal,
            theme_name=theme_name,
            tui_config=tui_config,
            themes_dir=themes_dir,
            chrome=self.chrome,
        )
        self.composer = Composer(
            styles=self.styles,
            width=self.terminal.width,
            style=self.chrome.composer_style,
            gutter=self.chrome.gutter,
            padding=self.chrome.padding,
        )
        if self._initial_prompt_pending and initial_prompt is not None:
            self.composer.set_text(initial_prompt)
        self.key_decoder = KeyDecoder()
        self._escape_flush_at = 0.0
        self.event_queue: queue.Queue[events.TuiFrame] = queue.Queue()
        #: Chord -> descriptor for this catalog revision, rebuilt on every catalog load.
        self._tui_keys = tui_config.keys if tui_config is not None else {}
        (
            self._shortcut_bindings,
            self._shortcut_conflicts,
            self._client_key_bindings,
            self._action_chords,
        ) = resolve_keymaps((), overrides=self._tui_keys)
        self._input_catalog = InputCatalog()
        self._stop_event = threading.Event()
        #: Every background operation and lifecycle thread is owned here.
        self._work = WorkGroup()
        self._follower = SessionFollower(
            client=client,
            queue=self.event_queue,
            stop_event=self._stop_event,
            cursors=self.state.session_cursors,
            on_reconnect=self._note_stream_reconnect,
            work=self._work,
        )
        self._input_stop = threading.Event()
        #: Serializes terminal input-fd reads: the input thread's slices vs kitty
        #: probe/upload queries. Concurrent readers would split reply bytes.
        self._terminal_read_lock = threading.Lock()
        self._input_thread: threading.Thread | None = None
        #: Slash/path popup state and the one in-flight workspace query.
        self._completion = CompletionController(
            composer=self.composer,
            styles=self.styles,
            work=self._work,
            event_queue=self.event_queue,
            client=self.client,
        )
        self._artifact_exports = tempfile.TemporaryDirectory(prefix="voidcode-artifact-")
        self._artifact_ack_deadline: tuple[str, str, float] | None = None

        #: Explicit domain collaborators (composed, zero multiple inheritance).
        self._streams = StreamCoordinator(self)
        self._artifacts = ArtifactCoordinator(self)
        self._sessions = SessionCoordinator(self)
        self._commands = CommandCoordinator(self)
        self._overlay_actions = OverlayCoordinator(self)
        self._input_router = InputRouter(self)
        self._runtime = RuntimeDriver(self)

    # ------------------------------------------------------------------
    # Explicit TuiState / WorkingState state access
    # ------------------------------------------------------------------

    @property
    def status_line(self) -> str:
        return self.state.status_line

    @status_line.setter
    def status_line(self, value: str) -> None:
        self.state.status_line = safe(value)
        self.state.status_line_kind = StatusLineKind.NOTICE

    def set_loading_status(self, text: str) -> None:
        self.state.status_line = safe(text)
        self.state.status_line_kind = StatusLineKind.LOADING

    def clear_loading_status(self) -> None:
        if self.state.status_line_kind is StatusLineKind.LOADING:
            self.status_line = ""

    def set_followup_queued_status(self, text: str) -> None:
        self.state.status_line = safe(text)
        self.state.status_line_kind = StatusLineKind.FOLLOWUP_QUEUED

    def clear_followup_queued_status(self) -> None:
        if self.state.status_line_kind is StatusLineKind.FOLLOWUP_QUEUED:
            self.status_line = ""

    def set_connection_status(self, text: str) -> None:
        self.state.status_line = safe(text)
        self.state.status_line_kind = StatusLineKind.CONNECTION

    def clear_connection_status(self) -> None:
        if self.state.status_line_kind is StatusLineKind.CONNECTION:
            self.status_line = ""

    @property
    def model_missing(self) -> bool:
        """An absent default is not proof of absence of a session model override."""
        health = self.state.upgrade
        return (
            health is not None
            and not health.fenced
            and health.model is not None
            and health.model.raw is None
            and not self.state.working.run_active
            and self.client.model_missing_for(self.state.session_id) is True
        )

    @property
    def _generation(self) -> int:
        """Session epoch, owned by the follower (read-only here)."""
        return self._follower.epoch

    @property
    def _stream_thread(self) -> threading.Thread | None:
        """Current stream thread, owned by the follower (read-only here)."""
        return self._follower.thread

    @property
    def _stream_cancel(self) -> StreamCancellation | None:
        """Current stream cancel handle, owned by the follower (read-only here)."""
        return self._follower.cancel_handle

    @property
    def active_overlay(self) -> events.InteractiveOverlay | None:
        """Return the overlay currently focused by the stack."""
        return self.state.overlays.active

    @property
    def pending_approval(self) -> InteractiveApproval | None:
        """Return the approval gate, which renders above every other overlay."""
        return self.state.overlays.approval

    @property
    def running(self) -> bool:
        return self.state.running

    @running.setter
    def running(self, value: bool) -> None:
        self.state.running = value
        if not value:
            # Wake a main loop blocked in queue.get so tests/quit paths stopping
            # externally never hang; the drain ignores the wake frame. Guarded
            # for __init__ order (running is assigned before the queue exists).
            pending = getattr(self, "event_queue", None)
            if pending is not None:
                pending.put_nowait(events.WakeEvent())

    @property
    def catalog_revision(self) -> str:
        """The displayed catalog revision; overlays retain their own captured revision."""
        return self._input_catalog.revision

    def _update_input_feedback(self) -> None:
        """Render the active prefix's admission state without changing the draft."""
        value = self.composer.value
        descriptor = self._input_catalog.lookup_prefix(value)
        entry = descriptor.entry if descriptor is not None else None
        if isinstance(entry, PrefixEntry):
            label, slot = entry.label, "success"
        elif value.startswith(SHELL_ESCAPE_PREFIX):
            if not self.catalog_revision and self.state.catalog_error is None:
                label, slot = "Shell · unknown catalog", "dim"
            else:
                label, slot = "Shell · unavailable", "warning"
        elif self._input_catalog.is_prefix(value):
            label, slot = "Prefix unavailable", "warning"
        else:
            label, slot = "", "accent"
        self.composer.input_label = label
        self.composer.input_label_slot = slot

    def _sync_input_completion(self, *, dismissed: bool = False) -> None:
        """Refresh the slash-name popup or queue the workspace path query; preserve selection."""
        self._completion.sync(
            dismissed=dismissed,
            catalog=self._input_catalog,
            ensure_catalog=self._ensure_input_catalog,
            session_id=self.state.session_id,
            generation=self._generation,
            local_choices=self._commands.local_argument_choices,
        )

    def _ensure_input_catalog(self) -> InputCatalog:
        """Report once when completion is the first visible catalog-dependent action."""
        catalog.get(self)
        if not self.catalog_revision:
            catalog.unavailable(self)
        return self._input_catalog

    def statusline_snapshot(self) -> StatuslineSnapshot:
        """Build a frozen statusline snapshot from current app state."""
        return StatuslineSnapshot(
            chrome=self.chrome,
            upgrade=self.state.upgrade,
            client=self.client,
            session_id=self.state.session_id,
            show_session=self.show_session,
            catalog_revision=self.catalog_revision,
            latest_input_tokens=self.state.latest_input_tokens,
            latest_cache_read_tokens=self.state.latest_cache_read_tokens,
            cumulative_input_tokens=self.state.cumulative_input_tokens,
            cumulative_output_tokens=self.state.cumulative_output_tokens,
            cumulative_cost_usd=self.state.cumulative_cost_usd,
            has_unknown_cost=self.state.has_unknown_cost,
            latest_output_tps=self.state.latest_output_tps,
            run_active=self.state.working.run_active,
            gate_open=self.state.overlays.approval is not None or isinstance(self.state.overlays.active, InteractiveConfirmation),
            shell_input=self.composer.value.startswith("!"),
            live_views=self.state.live_views,
            custom_configured=self._has_custom_statusline,
        )

    def border_status_snapshot(self, *, now: float | None = None) -> BorderStatusSnapshot:
        """Build a frozen border-status snapshot without mutating animation ticks."""
        stamp = time.monotonic() if now is None else now
        elapsed = max(0.0, stamp - self.state.working.run_started_at) if self.state.working.run_started_at is not None else None
        return BorderStatusSnapshot(
            run_active=self.state.working.run_active,
            cancel_pending=self.state.working.cancel_pending,
            spinner_tick=self.state.working.spinner_tick,
            active_tool_names=tuple(tool.tool_name for tool in self.state.working.active_tools.values()),
            elapsed_seconds=elapsed,
        )

    _last_spinner_tick_at: float = float("-inf")

    def begin_render_frame(self, *, width: int, now: float | None = None) -> FrameSnapshot:
        """Advance frame-bound timers/ticks and freeze the state required to paint one frame."""
        stamp = time.monotonic() if now is None else now
        if self.state.working.run_active or self.state.working.stream_dispatch is not None or self.state.working.active_tools:
            if stamp - self._last_spinner_tick_at >= _SPINNER_TICK_SECONDS:
                self.state.working.spinner_tick += 1
                self._last_spinner_tick_at = stamp
        else:
            self._last_spinner_tick_at = float("-inf")
        viewer = self.state.overlays.active
        if isinstance(viewer, InteractiveArtifactViewer):
            deadline = self._artifact_ack_deadline
            if (
                deadline is not None
                and deadline[:2] == (viewer.identity, viewer.source.sha256)
                and viewer.image_status == "transferring"
                and stamp >= deadline[2]
            ):
                viewer.fail_image(viewer.source.sha256, "Kitty upload acknowledgement timed out; no terminal image success was observed.")
                self._artifact_ack_deadline = None
        composer_snap: ComposerSnapshot | None = None
        if self.state.overlays.approval is None and viewer is None:
            self._update_input_feedback()
            tools = tuple(LiveToolSnapshot.from_progress(tool, now=stamp) for tool in self.state.working.active_tools.values())
            spinner = SPINNER_FRAMES[self.state.working.spinner_tick % len(SPINNER_FRAMES)] if SPINNER_FRAMES else ""
            stream_rows = tuple(self._runtime.live_stream_rows(width)) if not tools else ()
            composer_snap = ComposerSnapshot(
                queued_followups=self.state.working.queued_followups,
                pending_images=self.state.pending_images.items,
                attachment_path=self.state.attachment_path,
                active_tools=tools,
                live_views=self.state.live_views,
                stream_rows=stream_rows,
                has_stream_dispatch=self.state.working.stream_dispatch is not None,
                spinner=spinner,
            )
        return FrameSnapshot(
            statusline=self.statusline_snapshot(),
            border=self.border_status_snapshot(now=stamp),
            quit_hint_active=(stamp - self.state.quit_armed_at) < QUIT_ARM_SECONDS,
            composer=composer_snap,
        )

    def _render_frame(self) -> None:
        render_frame(self)

    def effective_shortcut_for(self, action_id: str) -> str:
        """Return active bound chord for a client action or command id."""
        return self._action_chords.get(action_id, action_id)

    def _reload_tui_config(self, *, saved_theme: str | None = None) -> None:
        """Hot-reload local presentation settings, honoring a matching explicit theme save."""
        config_root = self._tui_config_dir or (Path(self._workspace_dir) if self._workspace_dir else None)
        if config_root is None:
            return
        try:
            loaded = load_config(config_root, allow_missing=True)
        except Exception:
            return
        tui_config = loaded.tui
        self._tui_config = tui_config
        self._tui_keys = tui_config.keys
        self.chrome = resolve_chrome(
            tui_config,
            style_override=self._cli_style,
            border_override=self._cli_border,
            footer_override=self._cli_footer,
        )
        self.border = self.chrome.border
        self.footer_mode = self.chrome.footer
        self._has_custom_statusline = bool(tui_config.statusline.segments is not None or tui_config.statusline.separator is not None)
        self.show_session = bool(self._cli_show_session or tui_config.show_session)
        theme_name = (
            saved_theme
            if saved_theme is not None and saved_theme == tui_config.theme
            else self._cli_theme
            if self._cli_theme is not None
            else tui_config.theme
        )
        self.styles = _resolve_configured_styles(
            self.terminal,
            theme_name=theme_name,
            tui_config=tui_config,
            themes_dir=self._themes_dir,
            chrome=self.chrome,
        )
        self.composer.set_styles(self.styles)
        self.composer.set_chrome(style=self.chrome.composer_style, gutter=self.chrome.gutter, padding=self.chrome.padding)
        self._completion.set_styles(self.styles)
        (
            self._shortcut_bindings,
            self._shortcut_conflicts,
            self._client_key_bindings,
            self._action_chords,
        ) = resolve_keymaps(self._input_catalog.commands, overrides=self._tui_keys)

    def _apply_theme(self, name: str) -> str:
        """Resolve and apply ``name`` across ``styles``, ``composer``, and ``completion``."""
        resolved = resolve_theme(
            name,
            tui_config=self._tui_config,
            themes_dir=self._themes_dir,
            surfaces=self.styles.surfaces,
        )
        self.styles = self.styles.with_theme(resolved)
        self.composer.set_styles(self.styles)
        self._completion.set_styles(self.styles)
        return resolved.name

    # ------------------------------------------------------------------
    # Thin collaborator facades (event pumps, stream handlers, and callers)
    # ------------------------------------------------------------------

    def run(self) -> int:
        return self._runtime.run()

    def _init_session(self) -> None:
        self._runtime.init_session()

    def _maybe_welcome(self) -> None:
        self._runtime.maybe_welcome()

    def _start_event_stream(self) -> None:
        self._runtime.start_event_stream()

    def _note_stream_reconnect(self) -> None:
        self._runtime.note_stream_reconnect()

    def _main_loop(self) -> int:
        return self._runtime.main_loop()

    def _start_input_thread(self) -> None:
        self._runtime.start_input_thread()

    def _live_views_armed(self) -> bool:
        return self._runtime.live_views_armed()

    def _poll_live_input(self) -> None:
        self._runtime.poll_live_input()

    def _refresh_live_views(self) -> None:
        self._runtime.refresh_live_views()

    def _drain_events(self, timeout: float | None = None) -> int:
        return self._runtime.drain_events(timeout)

    def _handle_input_bytes(self, chunk: bytes, *, arrived_at: float | None = None) -> bool:
        return self._input_router.handle_input_bytes(chunk, arrived_at=arrived_at)

    def _dispatch_keys(self, keys: list[Key]) -> bool:
        return self._input_router.dispatch_keys(keys)

    def _handle_composer_key(self, key: Key) -> None:
        self._input_router.handle_composer_key(key)

    def _outcome(self, outcome: ComposerOutcome) -> None:
        self._input_router.outcome(outcome)

    def _begin_attachment_path(self) -> None:
        self._input_router.begin_attachment_path()

    def _attach_image_paths(self, paths: Sequence[str]) -> None:
        self._input_router.attach_image_paths(paths)

    def _attach_clipboard_image(self) -> None:
        self._input_router.attach_clipboard_image()

    def _accept_pending_image(self, image: PendingImage) -> bool:
        return self._input_router.accept_pending_image(image)

    def _announce_pending_images(self, prefix: str) -> None:
        self._input_router.announce_pending_images(prefix)

    def _restore_attachments(self, attachments: Sequence[events.ImageAttachment]) -> None:
        self._input_router.restore_attachments(attachments)

    def _apply_gate_change(self, change: GateChange) -> None:
        self._overlay_actions.apply_gate_change(change)

    def _present_queued_confirmation(self) -> None:
        self._overlay_actions.present_queued_confirmation()

    def _resolve_approval(
        self,
        decision: Literal["allow", "deny"],
        *,
        reason: str | None = None,
        grant_session_policy: bool = False,
        grant_policy_pattern: str | None = None,
    ) -> None:
        self._overlay_actions.resolve_approval(
            decision,
            reason=reason,
            grant_session_policy=grant_session_policy,
            grant_policy_pattern=grant_policy_pattern,
        )

    def _handle_overlay_key(self, key: Key) -> None:
        self._overlay_actions.handle_overlay_key(key)

    def _handle_overlay_action(
        self,
        overlay: InteractiveChoices | InteractiveForm | InteractiveMarkdown | InteractiveUiOverlay,
        outcome: OverlayActionSelected,
    ) -> None:
        self._overlay_actions.handle_overlay_action(overlay, outcome)

    def _resolve_confirmation(self, decision: Literal["allow", "deny"]) -> None:
        self._overlay_actions.resolve_confirmation(decision)

    def _invoke_async(
        self,
        name: str,
        arguments: Mapping[str, object],
        revision: str,
        *,
        submit_key: str | None = None,
        surface_result: bool = False,
        display_name: str | None = None,
    ) -> None:
        self._overlay_actions.invoke_async(
            name,
            arguments,
            revision,
            submit_key=submit_key,
            surface_result=surface_result,
            display_name=display_name,
        )

    def _cancel_active_run(self) -> None:
        self._overlay_actions.cancel_active_run()

    def _dispatch_user_prompt(self, prompt: str, *, images: Sequence[PendingImage] = ()) -> None:
        self._commands.dispatch_user_prompt(prompt, images=images)

    def _dispatch_slash_command(self, line: str) -> bool:
        return self._commands.dispatch_slash_command(line)

    def _action_schema(self, name: str) -> Mapping[str, object] | None:
        return self._commands.action_schema(name)

    def _refresh_followups(self) -> None:
        self._commands.refresh_followups()

    def _tui_model(self, arg: str) -> None:
        self._commands.tui_model(arg)

    def _tui_effort(self, arg: str) -> None:
        self._commands.tui_effort(arg)

    def _tui_switch_model(self, field: Literal["model", "reasoning_effort"], value: str, *, expected_revision: str | None = None) -> None:
        self._commands.tui_switch_model(field, value, expected_revision=expected_revision)

    def _dispatch_catalog_command(self, cmd_desc: CommandDescriptor, arg_str: str) -> bool:
        return self._commands.dispatch_catalog_command(cmd_desc, arg_str)

    def _switch_session(self, session_id: str) -> None:
        self._sessions.switch_session(session_id)

    def _show_sessions(self, *, include_archived: bool = False) -> None:
        self._sessions.show_sessions(include_archived=include_archived)

    def _show_views(self, target: str = "") -> None:
        self._sessions.show_views(target)

    def _present_views(self, views: Sequence[PluginViewDescriptor], *, target: str = "") -> None:
        self._sessions.present_views(views, target=target)

    def _present_trace(self, report: SessionTraceReport) -> None:
        self._sessions.present_trace(report)

    def _present_copy_picker(self, snippets: Sequence[CopyableSnippet]) -> None:
        self._sessions.present_copy_picker(snippets)

    def _revoke_permission(self, rule_id: str) -> None:
        self._sessions.revoke_permission(rule_id)

    def _present_permissions(self, policy: ApprovalPolicyListReceipt) -> None:
        self._sessions.present_permissions(policy)

    def _present_sessions(self, sessions: list[SessionRow], *, include_archived: bool = False) -> None:
        self._sessions.present_sessions(sessions, include_archived=include_archived)

    def _create_session(self) -> None:
        self._sessions.create_session()

    def _present_rewind_picker(self, points: Sequence[RewindPoint], *, turn_index: int | None = None) -> None:
        self._sessions.present_rewind_picker(points, turn_index=turn_index)

    def _execute_rewind(self, *, before_sequence: int | None) -> None:
        self._sessions.execute_rewind(before_sequence=before_sequence)

    def _present_rewind_file_preview(self, event: events.RewindFilePreviewEvent) -> None:
        self._sessions.present_rewind_file_preview(event)

    def _mount_interactive_view(self, view: PluginViewDescriptor, revision: str, *, from_input: bool = False) -> bool:
        return self._sessions.mount_interactive_view(view, revision, from_input=from_input)

    def _maybe_load_form_data(self, form: InteractiveForm) -> None:
        self._sessions.maybe_load_form_data(form)

    def _prepare_command_input_async(self, descriptor: CommandDescriptor, *, arguments: Mapping[str, object] | None = None) -> None:
        self._sessions.prepare_command_input_async(descriptor, arguments=arguments)

    def _arm_live_input(
        self,
        *,
        name: str,
        arguments: Mapping[str, object],
        revision: str,
        refresh_after_ms: int | None,
        source: events.InteractiveOverlay | None,
    ) -> None:
        self._sessions.arm_live_input(name=name, arguments=arguments, revision=revision, refresh_after_ms=refresh_after_ms, source=source)

    def _mount_live_view(
        self, view: PluginViewDescriptor, revision: str, *, name: str, arguments: Mapping[str, object], refresh_after_ms: int | None
    ) -> bool:
        return self._sessions.mount_live_view(view, revision, name=name, arguments=arguments, refresh_after_ms=refresh_after_ms)

    def _show_truncated_output(self) -> None:
        self._artifacts.show_truncated_output()

    def _load_artifact_image(self, viewer: InteractiveArtifactViewer) -> None:
        self._artifacts.load_image(viewer)

    def _record_user_prompt_history(self, prompt: str) -> None:
        self._streams.record_user_prompt_history(prompt)

    def _apply_head_hydration(self, hydration: HeadHydration, *, visible_count: int, rows: list[str]) -> None:
        self._streams.apply_head_hydration(hydration, visible_count=visible_count, rows=rows)

    def _record_model_turn(
        self,
        input_tokens: int | None,
        output_tokens: int | None,
        *,
        cache_read_tokens: int | None = None,
        cost_usd: float | None = None,
        elapsed_ms: int | None = None,
        ttft_ms: int | None = None,
    ) -> None:
        self._streams.record_model_turn(
            input_tokens,
            output_tokens,
            cache_read_tokens=cache_read_tokens,
            cost_usd=cost_usd,
            elapsed_ms=elapsed_ms,
            ttft_ms=ttft_ms,
        )

    def _record_model_query(self, input_tokens: int | None, output_tokens: int | None, *, cost_usd: float | None = None) -> None:
        self._streams.record_model_query(input_tokens, output_tokens, cost_usd=cost_usd)

    def _record_tool_artifact(self, target: TranscriptTool | ToolResult) -> None:
        self._streams.record_tool_artifact(target)

    def _mark_run_active(self) -> None:
        self._streams.mark_run_active()

    def _mark_run_inactive(self) -> None:
        self._streams.mark_run_inactive()

    def _mark_command_active(self) -> None:
        self._streams.mark_command_active()

    def _mark_command_finished(self) -> None:
        self._streams.mark_command_finished()

    def _render_run_notice(self, status: str, detail: object, rows: list[str], *, stop_cause: object = None) -> None:
        self._streams.render_run_notice(status, detail, rows, stop_cause=stop_cause)

    def _settle_stream(self, dispatch_id: str | None = None) -> None:
        self._streams.settle_stream(dispatch_id)

    def _clear_run_tools(self, session_id: str, run_id: str | None = None) -> None:
        self._streams.clear_run_tools(session_id, run_id)

    def _clear_stream(self) -> None:
        self._streams.clear_stream()

    def _close_live_input(self) -> None:
        self._streams.close_live_input()

    def _apply_kitty_reply(self, reply: TerminalKittyReply) -> None:
        self._streams.apply_kitty_reply(reply)

    def _reconcile_connection_async(self) -> None:
        self._streams.reconcile_connection_async()
