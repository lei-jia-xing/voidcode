"""Explicit TUI runtime and working states plus throttled streaming Markdown cache."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from voidcode.sdk._client_common import HealthStatus
from voidcode.sdk._client_run_models import QueuedFollowup
from voidcode.sdk.commands import PluginCatalogEntry
from voidcode.sdk.views import PluginViewDescriptor

from . import events
from .attachments import PendingAttachments, PendingImage
from .composer_history import ComposerSessionDraft
from .formatting import StatusLineKind
from .gates import GateState
from .overlays import OverlayStack

if TYPE_CHECKING:
    from .artifact_viewer import ArtifactSource
    from .rendering import ActiveToolProgress
    from .styles import Styles

#: Minimum interval between full Markdown parses while spinner animates at 30fps.
MARKDOWN_STREAM_THROTTLE_SECONDS = 0.1
_FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_PARTIAL_LINK_RE = re.compile(r"\[[^\]]*\]\([^()\n]*$")


def speculatively_close_markdown(text: str) -> str:
    """Close trailing partial fences, inline links, or table rows without mutating source text."""
    if not text:
        return text
    open_fence: tuple[str, int] | None = None
    for raw_line in text.splitlines():
        matched = _FENCE_RE.match(raw_line)
        if matched is None:
            continue
        fence_tokens = matched.group(1)
        fence_char, fence_len = fence_tokens[0], len(fence_tokens)
        rest = matched.group(2)
        if open_fence is None:
            # Backtick info strings cannot contain unescaped backticks per CommonMark.
            if fence_char == "`" and "`" in rest:
                continue
            open_fence = (fence_char, fence_len)
        elif open_fence[0] == fence_char and fence_len >= open_fence[1] and not rest.strip():
            open_fence = None

    if open_fence is not None:
        closing = open_fence[0] * open_fence[1]
        return f"{text}\n{closing}" if not text.endswith("\n") else f"{text}{closing}"

    lines = text.splitlines()
    if lines:
        tail = lines[-1]
        stripped = tail.lstrip()
        if _PARTIAL_LINK_RE.search(tail):
            return f"{text})"
        if stripped.startswith("|") and not tail.rstrip().endswith("|") and tail.count("|") >= 1:
            return f"{text} |"
    return text


def find_settled_markdown_prefix_end(text: str) -> int:
    """Find character offset of the newest completed top-level fence or block boundary."""
    if not text:
        return 0
    open_fence: tuple[str, int] | None = None
    settled_end = 0
    pos = 0
    for raw_line in text.splitlines(keepends=True):
        next_pos = pos + len(raw_line)
        line_no_nl = raw_line.rstrip("\r\n")
        matched = _FENCE_RE.match(line_no_nl)
        if matched is not None:
            fence_tokens = matched.group(1)
            fence_char, fence_len = fence_tokens[0], len(fence_tokens)
            rest = matched.group(2)
            if open_fence is None:
                if not (fence_char == "`" and "`" in rest):
                    open_fence = (fence_char, fence_len)
            elif open_fence[0] == fence_char and fence_len >= open_fence[1] and not rest.strip():
                open_fence = None
                settled_end = next_pos
        elif open_fence is None and line_no_nl == "" and raw_line.endswith("\n"):
            settled_end = next_pos
        pos = next_pos
    return settled_end


@dataclass(slots=True)
class MarkdownStreamCache:
    """Per-dispatch incremental fence cache and ~100ms throttle for streaming assistant text."""

    dispatch_id: str | None = None
    width: int = 0
    last_render_at: float = 0.0
    last_raw_text: str = ""
    settled_end: int = 0
    settled_rows: list[str] = field(default_factory=list)
    tail_rows: list[str] = field(default_factory=list)
    rendered_once: bool = False

    def reset(self) -> None:
        self.dispatch_id = None
        self.width = 0
        self.last_render_at = 0.0
        self.last_raw_text = ""
        self.settled_end = 0
        self.settled_rows.clear()
        self.tail_rows.clear()
        self.rendered_once = False

    def render(
        self,
        dispatch_id: str,
        text: str,
        width: int,
        styles: Styles,
        *,
        now: float | None = None,
    ) -> list[str]:
        """Render Markdown throttled to ~100ms with incremental settled block caching."""
        from .view_renderers import render_assistant_markdown

        if not text:
            self.reset()
            return []

        current_time = time.monotonic() if now is None else now
        if self.dispatch_id != dispatch_id or self.width != width or len(text) < self.settled_end:
            self.reset()
            self.dispatch_id = dispatch_id
            self.width = width

        if self.rendered_once:
            if text == self.last_raw_text:
                return [*self.settled_rows, *self.tail_rows]
            if current_time - self.last_render_at < MARKDOWN_STREAM_THROTTLE_SECONDS:
                return [*self.settled_rows, *self.tail_rows]

        delta_settled = find_settled_markdown_prefix_end(text[self.settled_end :])
        new_settled_end = self.settled_end + delta_settled
        if new_settled_end > self.settled_end:
            chunk = text[self.settled_end : new_settled_end]
            if chunk.strip():
                self.settled_rows.extend(render_assistant_markdown(chunk, width, styles))
            self.settled_end = new_settled_end

        tail_raw = text[self.settled_end :]
        closed_tail = speculatively_close_markdown(tail_raw)
        if closed_tail.strip():
            self.tail_rows = render_assistant_markdown(closed_tail, width, styles)
        else:
            self.tail_rows = []

        self.last_raw_text = text
        self.last_render_at = current_time
        self.rendered_once = True
        return [*self.settled_rows, *self.tail_rows]


@dataclass(slots=True)
class WorkingState:
    """Mutable turn, streaming, queue, and active-tool progress state for the active session."""

    active_tools: dict[str, ActiveToolProgress] = field(default_factory=dict)
    run_active: bool = False
    run_started_at: float | None = None
    commands_in_flight: int = 0
    spinner_tick: int = 0
    stream_buffers: dict[str, list[str]] = field(default_factory=dict)
    stream_reasoning: dict[str, list[str]] = field(default_factory=dict)
    stream_dispatch: str | None = None
    stream_ready: bool = False
    cancel_pending: bool = False
    queued_followups: tuple[QueuedFollowup, ...] = ()
    followup_withdrawing: bool = False
    markdown_cache: MarkdownStreamCache = field(default_factory=MarkdownStreamCache)
    last_committed_kind: Literal["none", "compact_tool", "tool_card", "other"] = "none"


@dataclass(frozen=True, slots=True)
class SessionDraft:
    composer: ComposerSessionDraft | None
    images: tuple[PendingImage, ...]
    attachment_path: str | None


@dataclass(slots=True)
class TuiState:
    """Centralized explicit application state shared cleanly across TUI controllers."""

    session_id: str = ""
    running: bool = False
    working: WorkingState = field(default_factory=WorkingState)
    gates: GateState = field(default_factory=GateState)
    overlays: OverlayStack = field(default_factory=OverlayStack)
    pending_images: PendingAttachments = field(default_factory=PendingAttachments)
    attachment_path: str | None = None
    upgrade: HealthStatus | None = None
    live_views: tuple[PluginViewDescriptor, ...] = ()
    live_views_error: str | None = None
    live_views_outage_status: bool = False
    live_views_inflight: bool = False
    live_views_dirty: bool = False
    live_views_refresh_at: float = 0.0
    live_input: events.LiveInput | None = None
    live_refresh_at: float = 0.0
    catalog_plugins: tuple[PluginCatalogEntry, ...] = ()
    catalog_error: str | None = None
    status_line: str = "Connecting to server..."
    status_line_kind: StatusLineKind = StatusLineKind.NOTICE
    latest_input_tokens: int | None = None
    latest_cache_read_tokens: int | None = None
    cumulative_input_tokens: int = 0
    cumulative_output_tokens: int = 0
    cumulative_cost_usd: float | None = None
    has_unknown_cost: bool = False
    latest_output_tps: float | None = None
    thinking_expanded: bool = False
    latest_tool_artifacts: tuple[str, tuple[ArtifactSource, ...]] | None = None
    tool_artifact_history: list[tuple[str, tuple[ArtifactSource, ...]]] = field(default_factory=list)
    quit_armed_at: float = float("-inf")
    workspace_config_in_flight: Literal["activation", "theme"] | None = None
    suppressed_reload_revision: str | None = None
    session_cursors: dict[str, int] = field(default_factory=dict)
    session_histories: dict[str, tuple[str, ...]] = field(default_factory=dict)
    session_drafts: dict[str, SessionDraft] = field(default_factory=dict)
    cancelled_followups: dict[str, tuple[events.CancelledFollowup, ...]] = field(default_factory=dict)
    welcomed_sessions: set[str] = field(default_factory=set)
    in_flight: set[str] = field(default_factory=set)
