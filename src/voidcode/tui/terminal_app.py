"""Interactive inline TUI application for the VoidCode core transport."""

from __future__ import annotations

import queue
import tempfile
import threading
import time
from pathlib import Path
from typing import Literal

from voidcode.config import BannerConfig, TuiBorderName, TuiConfig, TuiStyleName, load_config
from voidcode.sdk._client_protocol import SessionClient
from voidcode.sdk._client_stream import StreamCancellation
from voidcode.sdk.commands import PrefixEntry

from . import catalog, events
from .artifact_actions import ArtifactActions
from .artifact_viewer import (
    InteractiveArtifactViewer,
)
from .chrome import ChromeConfig, resolve_chrome
from .command_actions import CommandActions
from .completion import CompletionController
from .composer import SHELL_ESCAPE_PREFIX, Composer
from .controllers import SessionController, StreamController
from .formatting import StatusLineKind, resolve_keymaps, safe
from .input_actions import InputActions
from .input_catalog import InputCatalog
from .keys import KeyDecoder
from .overlay_actions import OverlayActions
from .rendering import (
    QUIT_ARM_SECONDS,
    BorderStatusSnapshot,
    ComposerSnapshot,
    FrameSnapshot,
    LiveToolSnapshot,
    render_frame,
)
from .runtime import RuntimeActions
from .session_actions import SessionActions
from .session_follower import SessionFollower
from .statusline import StatuslineSnapshot
from .stream_actions import StreamActions
from .styles import SPINNER_FRAMES, Styles
from .term import Terminal
from .themes import resolve_theme
from .tui_state import TuiState
from .views import (
    InteractiveApproval,
    InteractiveConfirmation,
)
from .work import WorkGroup

#: Immutable ctor/entry default: None at the boundary always means disabled.
_DEFAULT_BANNER = BannerConfig()


class CoreTuiApp(
    ArtifactActions,
    CommandActions,
    InputActions,
    OverlayActions,
    RuntimeActions,
    SessionActions,
    StreamActions,
):
    """RPC-backed inline TUI using Terminal and TuiFrame."""

    def __init__(
        self,
        client: SessionClient,
        *,
        session_id: str | None = None,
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
        self.state = TuiState(session_id=session_id or "", running=False)
        self._stream_controller = StreamController(self.state)
        self._session_controller = SessionController(self.state, self._stream_controller)
        theme_name = theme if theme is not None else (tui_config.theme if tui_config is not None else "native")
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
        self.styles = Styles(self.terminal.color_system, theme=resolved_theme, glyphs=self.chrome.glyphs, surfaces=surfaces)
        self.composer = Composer(
            styles=self.styles,
            width=self.terminal.width,
            style=self.chrome.composer_style,
            gutter=self.chrome.gutter,
            padding=self.chrome.padding,
        )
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

    def _apply_path_completion(self, frame: events.PathCompletionEvent, rows: list[str]) -> None:
        """Apply only the newest reply for the unchanged draft; never clear the draft."""
        self._completion.apply(
            frame,
            rows,
            catalog_revision=self.catalog_revision,
            session_id=self.state.session_id,
            generation=self._generation,
        )

    def _sync_input_completion(self, *, dismissed: bool = False) -> None:
        """Refresh the slash-name popup or queue the workspace path query; preserve selection."""
        self._completion.sync(
            dismissed=dismissed,
            catalog=self._input_catalog,
            ensure_catalog=self._ensure_input_catalog,
            session_id=self.state.session_id,
            generation=self._generation,
            local_choices=self._local_argument_choices,
        )

    def _ensure_input_catalog(self) -> InputCatalog:
        """Report once when completion is the first visible catalog-dependent action."""
        catalog.get(self)
        if not self.catalog_revision:
            catalog.unavailable(self)
        return self._input_catalog

    _path_request = staticmethod(CompletionController.path_request)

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

    def begin_render_frame(self, *, width: int, now: float | None = None) -> FrameSnapshot:
        """Advance frame-bound timers/ticks and freeze the state required to paint one frame."""
        stamp = time.monotonic() if now is None else now
        if self.state.working.run_active or self.state.working.stream_dispatch is not None:
            self.state.working.spinner_tick += 1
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
            stream_rows = tuple(self._live_stream_rows(width)) if not tools else ()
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

    def _reload_tui_config(self) -> None:
        """Hot-reload ``[tui]`` settings (keys, theme, highlights, chrome, statusline) after ``/reload``."""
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
        theme_name = self._cli_theme if self._cli_theme is not None else tui_config.theme
        surfaces = tui_config.surfaces
        resolved_theme = (
            None
            if (
                theme_name == "native"
                and surfaces == "transparent"
                and self._themes_dir is None
                and not tui_config.palette
                and not tui_config.highlights
                and "native" not in tui_config.themes
            )
            else resolve_theme(theme_name, tui_config=tui_config, themes_dir=self._themes_dir, surfaces=surfaces)
        )
        self.styles = Styles(self.terminal.color_system, theme=resolved_theme, glyphs=self.chrome.glyphs, surfaces=surfaces)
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
