"""Frame rendering and transcript row rendering for the inline TUI."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from voidcode.config import BannerConfig
from voidcode.sdk._client_run_models import QueuedFollowup
from voidcode.sdk.icons import Icon
from voidcode.sdk.provider import ProviderMessage, ProviderTurnResult
from voidcode.sdk.transcript import (
    TranscriptChild,
    TranscriptContent,
    TranscriptDispatch,
    TranscriptInterrupted,
    TranscriptRun,
    TranscriptTool,
)
from voidcode.sdk.views import (
    FieldsViewData,
    MarkdownViewData,
    NoticeViewData,
    PluginViewDescriptor,
    StatusViewData,
    TableViewData,
    UiViewData,
)

from .artifact_viewer import InteractiveArtifactViewer
from .attachments import MAX_PENDING_IMAGES, PendingImage, format_bytes
from .formatting import NoticeTone, action_hint, json_safe, prefixed_rows, queue_edit_limit, safe
from .region import TuiFrame
from .statusline import StatuslineSnapshot, render_statusline_row
from .styles import SPINNER_FRAMES, Styles
from .term import clamp_row, escape_terminal_controls, visible_width, wrap_row
from .ui_layout import render_ui_view
from .views import (
    InteractiveAsk,
    InteractiveChoices,
    InteractiveConfirmation,
    InteractiveCopyPicker,
    InteractiveForm,
    InteractiveMarkdown,
    InteractivePalette,
    InteractiveThemePicker,
    InteractiveUiOverlay,
    render_active_tool,
    render_active_tools_summary,
    render_assistant_markdown,
    render_thinking,
    render_tool_call,
    render_tool_result,
    render_user_message,
)

if TYPE_CHECKING:
    from .terminal_app import CoreTuiApp

#: Second Ctrl+C inside this window quits; the footer hint, the quit check and
#: the help text all read this one value.
QUIT_ARM_SECONDS = 1.5

_BUILTIN_BANNER = (
    "███╗      ███╗",
    "╚███╗    ███╔╝",
    " ╚███╗  ███╔╝",
    "  ╚███╗███╔╝",
    "   ╚█████╔╝",
    "    ╚███╔╝",
    "     ╚═╝",
)


@dataclass
class ActiveToolProgress:
    invocation_id: str
    tool_name: str
    icon: Icon | None
    start_time: float
    session_id: str
    run_id: str
    revision_id: str
    generation: int
    lines: list[str] = field(default_factory=list)
    pending_fragment: str = ""
    last_stream: str | None = None
    phase: str | None = None
    current: int | None = None
    total: int | None = None
    tone: NoticeTone | None = None

    def append_chunk(self, stream_name: str, chunk: str, *, cols: int, rows: int) -> None:
        """Incrementally append a text chunk, respecting stream changes and viewport capacity."""
        if self.last_stream is not None and self.last_stream != stream_name and self.pending_fragment:
            self.lines.append(self.pending_fragment)
            self.pending_fragment = ""
        self.last_stream = stream_name
        text = self.pending_fragment + chunk
        parts = text.split("\n")
        cell_capacity = max(cols, cols * rows)
        for line in parts[:-1]:
            cleaned = line[:-1] if line.endswith("\r") else line
            if len(cleaned) > cell_capacity:
                cleaned = cleaned[-cell_capacity:]
            self.lines.append(cleaned)
        last = parts[-1]
        if len(last) > cell_capacity:
            last = last[-cell_capacity:]
        self.pending_fragment = last
        max_lines = max(1, rows)
        if len(self.lines) > max_lines:
            self.lines = self.lines[-max_lines:]

    def visible_tail(self, count: int) -> list[str]:
        """Return the last `count` lines including any pending partial line."""
        if count <= 0:
            return []
        items = list(self.lines)
        if self.pending_fragment:
            items.append(self.pending_fragment)
        return items[-count:]


@dataclass(frozen=True, slots=True)
class LiveToolSnapshot:
    """One active tool or command frozen for the pure live-band layout."""

    tool_name: str
    elapsed_seconds: float
    icon: Icon | None
    tail: tuple[str, ...]
    phase: str | None = None
    current: int | None = None
    total: int | None = None
    tone: NoticeTone | None = None

    @classmethod
    def from_progress(cls, tool: ActiveToolProgress, *, now: float) -> LiveToolSnapshot:
        return cls(
            tool_name=tool.tool_name,
            elapsed_seconds=max(0.0, now - tool.start_time),
            icon=tool.icon,
            tail=tuple(tool.visible_tail(len(tool.lines) + 1)),
            phase=tool.phase,
            current=tool.current,
            total=tool.total,
            tone=tool.tone,
        )


@dataclass(frozen=True, slots=True)
class BorderStatusSnapshot:
    """Frozen activity state for rendering the border/composer running label."""

    run_active: bool
    cancel_pending: bool
    spinner_tick: int
    active_tool_names: tuple[str, ...]
    elapsed_seconds: float | None


@dataclass(frozen=True, slots=True)
class ComposerSnapshot:
    """Frozen composer/live-region inputs captured by the app before layout."""

    queued_followups: tuple[QueuedFollowup, ...]
    pending_images: tuple[PendingImage, ...]
    attachment_path: str | None
    active_tools: tuple[LiveToolSnapshot, ...]
    live_views: tuple[PluginViewDescriptor, ...]
    stream_rows: tuple[str, ...]
    has_stream_dispatch: bool
    spinner: str


@dataclass(frozen=True, slots=True)
class FrameSnapshot:
    """Frozen per-frame view state supplied by the app to pure frame rendering."""

    statusline: StatuslineSnapshot
    border: BorderStatusSnapshot
    quit_hint_active: bool
    composer: ComposerSnapshot | None


@dataclass(frozen=True, slots=True)
class LiveRegion:
    """Immutable snapshot of every input the composer live band lays out."""

    remaining: int
    views: tuple[PluginViewDescriptor, ...] = ()
    tools: tuple[LiveToolSnapshot, ...] = ()
    stream_rows: tuple[str, ...] = ()
    has_stream_dispatch: bool = False
    spinner: str = ""
    key_resolver: Callable[[str], str] | None = None


def _allocate_live_tool_tails(tools: Sequence[LiveToolSnapshot], budget: int) -> list[int]:
    """Share remaining live-band rows across concurrent tools that have active output."""
    counts = [0] * len(tools)
    if budget <= 0 or not tools:
        return counts
    remaining = budget
    while remaining > 0:
        progressed = False
        for idx in range(len(tools) - 1, -1, -1):
            if counts[idx] < len(tools[idx].tail):
                counts[idx] += 1
                remaining -= 1
                progressed = True
                if remaining == 0:
                    break
        if not progressed:
            break
    return counts


def layout_live_region(region: LiveRegion, *, width: int, styles: Styles) -> tuple[str, ...]:
    """Lay out the live rows above the composer from a frozen snapshot.

    Pure: no app, terminal, clock, or mutable progress state is read. Callers
    freeze elapsed times, tails, views, and spinner state before calling.
    """
    remaining_live = max(0, region.remaining)
    has_other_live = bool(region.tools or region.has_stream_dispatch)
    view_budget = remaining_live if not has_other_live else max(0, remaining_live - 1)
    view_rows = live_view_rows(
        region.views,
        width=width,
        max_rows=view_budget,
        styles=styles,
        spinner_char=region.spinner or SPINNER_FRAMES[0],
        key_resolver=region.key_resolver,
    )
    live_space = max(0, remaining_live - len(view_rows))
    live: list[str] = []
    if live_space > 0:
        if region.tools:
            if len(region.tools) > live_space:
                tool_pairs = [(tool.tool_name, tool.elapsed_seconds) for tool in region.tools]
                live.extend(render_active_tools_summary(tool_pairs, width, styles, spinner=region.spinner))
                remaining = max(0, live_space - len(live))
                for tool in region.tools[-remaining:] if remaining > 0 else ():
                    live.extend(
                        render_active_tool(
                            tool.tool_name,
                            tool.elapsed_seconds,
                            [],
                            width,
                            styles,
                            icon=tool.icon,
                            spinner=region.spinner,
                            max_tail_rows=0,
                            phase=tool.phase,
                            current=tool.current,
                            total=tool.total,
                            tone=tool.tone,
                        )
                    )
            else:
                remaining_tail_space = live_space - len(region.tools)
                budgets = _allocate_live_tool_tails(region.tools, remaining_tail_space)
                for tool, tail_budget in zip(region.tools, budgets, strict=True):
                    live_tail = list(tool.tail[-tail_budget:]) if tail_budget > 0 else []
                    live.extend(
                        render_active_tool(
                            tool.tool_name,
                            tool.elapsed_seconds,
                            live_tail,
                            width,
                            styles,
                            icon=tool.icon,
                            spinner=region.spinner,
                            max_tail_rows=tail_budget,
                            phase=tool.phase,
                            current=tool.current,
                            total=tool.total,
                            tone=tool.tone,
                        )
                    )
        elif region.stream_rows:
            live = list(region.stream_rows[-live_space:])
    return tuple([*view_rows, *live])


def banner_rows(banner: BannerConfig | None, styles: Styles, *, width: int) -> list[str]:
    """Centered welcome mark rows, or nothing when disabled/widthless."""
    if banner is None or width <= 0:
        return []
    raw = _BUILTIN_BANNER if banner.text is None else tuple(banner.text.split("\n"))
    cleaned = [escape_terminal_controls(line.rstrip(), preserve_tabs=False) for line in raw]
    if not any(line.strip() for line in cleaned):
        return []
    colors = banner.colors
    content_width = min(width, max(visible_width(line) for line in cleaned))
    pad = " " * ((width - content_width) // 2)
    rows: list[str] = []
    for index, line in enumerate(cleaned):
        clipped = clamp_row(line, width)
        color = colors[index * (len(colors) - 1) // max(1, len(cleaned) - 1)]
        rows.append(pad + styles.fg("accent", clipped, color=color))
    return rows


def content_rows(
    content: TranscriptContent,
    width: int,
    styles: Styles,
    *,
    include_tool_header: bool = True,
    sequence: int | None = None,
    thinking_collapsed: bool = True,
) -> list[str]:
    """Render one typed transcript content into settled rows."""
    if isinstance(content, ProviderMessage):
        if content.role == "user":
            rows: list[str] = []
            if content.images:
                badges = " ".join(styles.fg("accent", f"[Image: {img.media_type}]") for img in content.images)
                rows.append(badges)
            if content.content and content.content.strip():
                rows.extend(render_user_message(content.content, width, styles))
            return rows
        if content.role == "system":
            return []
        rows = []
        if content.content:
            rows.extend(render_assistant_markdown(content.content, width, styles))
        return rows
    if isinstance(content, ProviderTurnResult):
        rows = []
        if isinstance(content.reasoning, str) and content.reasoning:
            rows.extend(render_thinking(content.reasoning, width, styles, collapsed=thinking_collapsed))
        if isinstance(content.output, str) and content.output:
            rows.extend(render_assistant_markdown(content.output, width, styles))
        return rows
    if isinstance(content, TranscriptTool):
        rows = []
        if include_tool_header:
            rows.extend(
                render_tool_call(
                    safe(content.call.tool_name or "tool"),
                    json_safe(content.call.arguments),
                    width,
                    styles,
                    icon=content.icon,
                )
            )
        rows.extend(render_tool_result(content.result, width, styles, interrupted=content.interrupted, sequence=sequence))
        return rows
    if isinstance(content, TranscriptRun):
        if content.status == "failed":
            return run_notice_rows("failed", content.error, styles)
        if content.status == "interrupted":
            return run_notice_rows("interrupted", content.reason, styles, stop_cause=content.stop_cause)
        return []
    if isinstance(content, TranscriptInterrupted):
        return []
    if isinstance(content, TranscriptChild):
        return []
    if isinstance(content, TranscriptDispatch):
        return []
    raise ValueError(f"unknown transcript content: {type(content).__name__}")


def run_notice_rows(status: str, detail: object, styles: Styles, *, stop_cause: object = None) -> list[str]:
    """Render terminal run notices consistently across live events and transcript replay."""
    if status == "failed":
        return prefixed_rows("Error:", str(detail or "Run failed"), styles, slot="error")
    if stop_cause in ("user_stop", "owner_cancel"):
        return [styles.fg("dim", "Operation aborted")]
    if detail:
        label = "Stopped:" if stop_cause == "limit_reached" else "Interrupted:"
        return prefixed_rows(label, str(detail), styles, slot="dim")
    return [styles.fg("dim", "Interrupted")]


def _format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        minutes, secs = divmod(total, 60)
        return f"{minutes}m{secs:02d}s"
    hours, rem = divmod(total, 3600)
    minutes, _ = divmod(rem, 60)
    return f"{hours}h{minutes:02d}m"


def queued_followup_rows(followups: tuple[QueuedFollowup, ...], *, width: int, styles: Styles, edit_hint: str) -> list[str]:
    """Render server-queued user follow-ups directly above the composer."""
    if not followups or width <= 0:
        return []
    visible = followups[:2]
    rows: list[str] = []
    for index, item in enumerate(visible):
        preview = escape_terminal_controls(" ".join(item.prompt.split()), preserve_tabs=False)
        suffix = f" ({item.image_count} img)" if item.image_count == 1 else f" ({item.image_count} imgs)" if item.image_count > 1 else ""
        hint = ""
        if index == len(visible) - 1:
            extra = len(followups) - len(visible)
            more = f" (+{extra} more)" if extra > 0 else ""
            limit = queue_edit_limit(followups[-1])
            edit = f" · {limit}; left queued" if limit else edit_hint
            hint = f"{more} · next turn{edit}"
        prefix_text = "↳ Queued: " if len(followups) == 1 else f"↳ Queued #{index + 1}: "
        available = max(1, width - visible_width(prefix_text) - visible_width(suffix) - visible_width(hint))
        shown_preview = preview if visible_width(preview) <= available else clamp_row(preview, max(1, available - 1)) + "…"
        rows.append(
            styles.fg("accent", prefix_text)
            + styles.fg("text", shown_preview)
            + (styles.fg("dim", suffix) if suffix else "")
            + (styles.fg("dim", hint) if hint else "")
        )
    return [clamp_row(row, width) for row in rows]


#: Typed path entry lives in one composer-adjacent row; the draft stays untouched.
ATTACHMENT_PATH_PREFIX = "Image path: "


def pending_attachment_rows(images: Sequence[PendingImage], *, width: int, styles: Styles, remove_hint: str) -> list[str]:
    """Render pending composer images with their one visible removal path."""
    if not images or width <= 0:
        return []
    rows: list[str] = []
    for index, image in enumerate(images):
        label = escape_terminal_controls(image.label, preserve_tabs=False)
        meta = f"{image.media_type}, {format_bytes(image.bytes)}"
        suffix = f" · {len(images)}/{MAX_PENDING_IMAGES}"
        if index == len(images) - 1:
            suffix += remove_hint
        prefix = f"[{index + 1}] "
        available = max(1, width - visible_width(prefix) - visible_width(meta) - visible_width(suffix) - 3)
        shown = label if visible_width(label) <= available else clamp_row(label, max(1, available - 1)) + "…"
        row = styles.fg("accent", prefix) + styles.fg("text", shown) + styles.fg("dim", f" ({meta}){suffix}")
        rows.append(clamp_row(row, width))
    return rows


def attachment_path_rows(prompt: str, *, width: int, styles: Styles) -> list[str]:
    """One typed path-entry row; failures and the draft-preservation promise stay visible."""
    if width <= 0:
        return []
    typed = escape_terminal_controls(prompt, preserve_tabs=False)
    hint = " Enter attach · Esc cancel · draft kept"
    available = max(1, width - visible_width(ATTACHMENT_PATH_PREFIX) - visible_width(hint))
    shown = typed if visible_width(typed) <= available else clamp_row(typed, max(1, available - 1)) + "…"
    row = styles.fg("accent", ATTACHMENT_PATH_PREFIX) + styles.fg("text", shown) + styles.fg("dim", hint)
    return [clamp_row(row, width)]


def attachment_path_cursor(prompt: str, width: int) -> int:
    """Native cursor column at the typed path's end, bounded by the terminal width."""
    typed = escape_terminal_controls(prompt, preserve_tabs=False)
    return min(max(0, width - 1), visible_width(ATTACHMENT_PATH_PREFIX) + visible_width(typed))


_EXPLICIT_CHORD_RE = re.compile(r"\b(?:ctrl|alt|shift|super)\+", re.IGNORECASE)


def _live_action_hint(view: PluginViewDescriptor, key_resolver: Callable[[str], str] | None) -> str:
    if view.live_action is None:
        return ""
    label = safe(view.live_action.label)
    if key_resolver is None:
        return f" · {label}" if label else ""
    bound = key_resolver(view.live_action.action)
    if bound != view.live_action.action:
        return f" · {safe(bound)} {label}" if bound.lower() not in label.lower() else f" · {label}"
    if label and _EXPLICIT_CHORD_RE.search(label):
        return f" · {label}"
    open_chord = key_resolver("live_view.open")
    if open_chord != "live_view.open" and open_chord.lower() not in label.lower():
        return f" · {safe(open_chord)} · {label}" if label else f" · {safe(open_chord)}"
    return f" · {label}" if label else ""


def live_view_rows(
    views: tuple[PluginViewDescriptor, ...],
    *,
    width: int,
    max_rows: int,
    styles: Styles,
    spinner_char: str = SPINNER_FRAMES[0],
    key_resolver: Callable[[str], str] | None = None,
) -> list[str]:
    """Render live-enabled declarative plugin views above the composer."""
    if not views or width <= 0 or max_rows <= 0:
        return []
    rows: list[str] = []
    for view in views:
        if not view.is_live_strip or len(rows) >= max_rows:
            continue
        parsed = view.parsed_data
        action_hint = _live_action_hint(view, key_resolver)
        header = clamp_row(f"◈ {safe(view.title)}{action_hint}", width)
        rows.append(styles.fg("accent", header))
        if isinstance(parsed, TableViewData):
            remaining_rows = max_rows - len(rows)
            if remaining_rows <= 0:
                continue
            shown_count = remaining_rows if len(parsed.rows) <= remaining_rows else max(0, remaining_rows - 1)
            for cells in parsed.rows[:shown_count]:
                text = " · ".join(safe(cell) for cell in cells if cell)
                rows.append(styles.fg("text", clamp_row(f"  {text}", width)))
            hidden = len(parsed.rows) - shown_count
            if hidden > 0 and len(rows) < max_rows:
                rows.append(styles.fg("dim", clamp_row(f"  +{hidden} more", width)))
        elif isinstance(parsed, StatusViewData) and len(rows) < max_rows:
            rows.append(styles.fg("text", clamp_row(f"  {safe(parsed.label)}: {safe(parsed.value)}", width)))
        elif isinstance(parsed, NoticeViewData) and len(rows) < max_rows:
            slot = "error" if parsed.level == "error" else "warning" if parsed.level == "warning" else "text"
            rows.append(styles.fg(slot, clamp_row(f"  {safe(parsed.message)}", width)))
        elif isinstance(parsed, MarkdownViewData):
            for line in parsed.content.splitlines():
                if len(rows) >= max_rows:
                    break
                cleaned = safe(line.strip())
                if cleaned:
                    rows.append(styles.fg("text", clamp_row(f"  {cleaned}", width)))
        elif isinstance(parsed, FieldsViewData):
            for field_row in parsed.rows:
                if len(rows) >= max_rows:
                    break
                rows.append(styles.fg("text", clamp_row(f"  {safe(field_row.label)}: {safe(field_row.value)}", width)))
        elif isinstance(parsed, UiViewData):
            ui_rows = render_ui_view(
                parsed,
                max(1, width - 2),
                styles,
                spinner_char=spinner_char,
                key_resolver=key_resolver,
            )
            for ui_row in ui_rows:
                if len(rows) >= max_rows:
                    break
                rows.append(clamp_row(f"  {ui_row}", width))
    return rows[:max_rows]


def footer_context(source: CoreTuiApp | StatuslineSnapshot, width: int) -> str:
    """Statusline context row from health DTO, turn usage, and active chrome preset."""
    snap = source if isinstance(source, StatuslineSnapshot) else source.statusline_snapshot()
    styles = source.styles if not isinstance(source, StatuslineSnapshot) else Styles()
    return render_statusline_row(snap, width=width, styles=styles)


def _render_border_status(snap: BorderStatusSnapshot) -> str:
    if not snap.run_active and not snap.active_tool_names:
        return ""
    spinner = SPINNER_FRAMES[snap.spinner_tick % len(SPINNER_FRAMES)] if SPINNER_FRAMES else ""
    parts: list[str] = []
    if snap.active_tool_names:
        shown = ", ".join(snap.active_tool_names[:3])
        if len(snap.active_tool_names) > 3:
            shown = f"{shown} +{len(snap.active_tool_names) - 3}"
        verb = "cancelling" if snap.cancel_pending else "running"
        parts.append(f"{verb} {shown}")
    else:
        parts.append("cancelling" if snap.cancel_pending else "working")
    if snap.elapsed_seconds is not None:
        parts.append(_format_elapsed(snap.elapsed_seconds))
    if not snap.cancel_pending:
        parts.append("Esc to interrupt")
    label = " · ".join(parts)
    return f"{spinner} {label}" if spinner else label


def border_status(source: CoreTuiApp | BorderStatusSnapshot) -> str:
    """`<spinner> working/running` with elapsed time and active tool names; idle borders stay clean."""
    snap = source if isinstance(source, BorderStatusSnapshot) else source.border_status_snapshot()
    return _render_border_status(snap)


def render_frame(app: CoreTuiApp) -> None:
    # Layout to the widest row paint_frame accepts, not the physical width:
    # when the terminal's autowrap state is unknown the writer reserves the
    # last cell, and a row laid out to the physical width would lose its tail.
    width = app.terminal.content_width
    snap = app.begin_render_frame(width=width)
    context = render_statusline_row(snap.statusline, width=width, styles=app.styles)
    context_row = (context,) if context else ()
    notice_text = app.status_line
    if not notice_text and app.composer.can_recall_cleared and not (snap.quit_hint_active or app.active_overlay or app.pending_approval):
        notice_text = "Draft cleared · Up to restore"
    elif not notice_text and app.model_missing and app.active_overlay is None and app.pending_approval is None:
        notice_text = "No model selected · /model to choose · /login to sign in"
    notice = app.styles.fg("dim", notice_text) if notice_text else ""
    notice_rows = tuple(wrap_row(notice, width, color_system=app.terminal.color_system)) if notice else ()
    show_quit_hint = snap.quit_hint_active and "ctrl+c again to exit" not in app.status_line.lower()
    quit_hint = app.styles.fg("dim", "Press Ctrl+C again to exit") if show_quit_hint else ""
    footer_rows = tuple(row for row in (*context_row, *notice_rows, quit_hint) if row)
    panel_box = app.chrome.rich_box
    if app.pending_approval is not None:
        max_rows = max(1, app.terminal.height - len(footer_rows))
        approval = app.pending_approval
        rows = approval.render_rows(width, app.styles, max_rows=max_rows)
        app.terminal.paint_frame(TuiFrame(transcript_rows=(), chrome_rows=(*rows, *footer_rows), cursor=None))
        approval.acknowledge_painted()
    elif isinstance(app.active_overlay, InteractiveArtifactViewer):
        _render_artifact_viewer(app, width, footer_rows)
    elif app.active_overlay is not None:
        overlay = app.active_overlay
        max_rows = max(1, app.terminal.height - len(footer_rows))
        if isinstance(overlay, InteractiveUiOverlay):
            spinner = SPINNER_FRAMES[snap.border.spinner_tick % len(SPINNER_FRAMES)] if SPINNER_FRAMES else ""
            overlay_rows = overlay.render_rows(
                width,
                app.styles,
                max_rows=max_rows,
                panel_box=panel_box,
                spinner_char=spinner,
                key_resolver=app.effective_shortcut_for,
            )
        elif isinstance(overlay, (InteractiveThemePicker, InteractiveCopyPicker, InteractivePalette)):
            overlay_rows = overlay.render_rows(width, app.styles, max_rows=max_rows, panel_box=panel_box)
        elif isinstance(overlay, (InteractiveMarkdown, InteractiveChoices)):
            overlay_rows = overlay.render_rows(width, app.styles, max_rows=max_rows, panel_box=panel_box)
        elif isinstance(overlay, (InteractiveForm, InteractiveAsk)):
            overlay_rows = overlay.render_rows(width, app.styles, max_rows=max_rows, panel_box=panel_box)
        elif isinstance(overlay, InteractiveConfirmation):
            overlay_rows = overlay.render_rows(width, app.styles, max_rows=max_rows, panel_box=panel_box)
        else:
            overlay_rows = overlay.render_rows(width, app.styles)
        app.terminal.paint_frame(TuiFrame(transcript_rows=(), chrome_rows=(*overlay_rows, *footer_rows), cursor=None))
        if isinstance(overlay, InteractiveConfirmation):
            overlay.acknowledge_painted()
    elif snap.composer is not None:
        _render_composer(app, width, footer_rows, snap)


def _render_artifact_viewer(app: CoreTuiApp, width: int, footer_rows: tuple[str, ...]) -> None:
    viewer = app.active_overlay
    assert isinstance(viewer, InteractiveArtifactViewer)
    available = max(1, app.terminal.height - len(footer_rows))
    rows = viewer.render_rows(width, app.styles, max_rows=available)
    placement_id = app.terminal.kitty_placement_id(viewer.source.sha256)
    placement = (
        viewer.image_placement(
            max_columns=width,
            max_rows=max(0, available - viewer.image_row),
            cell_pixels=app.terminal.cell_pixel_size,
            placement_id=placement_id,
        )
        if placement_id is not None
        else None
    )
    app.terminal.paint_frame(TuiFrame(chrome_rows=(*rows, *footer_rows), image=placement))


def _render_composer(app: CoreTuiApp, width: int, footer_rows: tuple[str, ...], snap: FrameSnapshot) -> None:
    composer_snap = snap.composer
    if composer_snap is None:
        return
    app.composer.set_width(width)
    height = app.terminal.height
    available = max(1, height - len(footer_rows))
    in_composer = app.chrome.status_in_composer
    app.composer.set_max_height(app.composer.input_height(available, status_visible=in_composer and snap.border.run_active))

    status = _render_border_status(snap.border)
    composer_rows = app.composer.render(status if in_composer else "", border_status=status)
    cursor = app.composer.cursor_position
    popup = list(app.composer.completion_rows(max_rows=max(1, min(6, available - len(composer_rows)))))
    queued = (
        queued_followup_rows(
            composer_snap.queued_followups,
            width=width,
            styles=app.styles,
            edit_hint=action_hint(
                app.effective_shortcut_for, "followup.withdraw", "edit last" if len(composer_snap.queued_followups) > 1 else "edit"
            ),
        )
        if available > len(composer_rows)
        else []
    )
    pending = pending_attachment_rows(
        composer_snap.pending_images,
        width=width,
        styles=app.styles,
        remove_hint=action_hint(app.effective_shortcut_for, "image.remove_last", "remove last"),
    )
    path_rows = (
        attachment_path_rows(composer_snap.attachment_path, width=width, styles=app.styles) if composer_snap.attachment_path is not None else []
    )
    remaining_live = max(0, available - len(composer_rows) - len(popup) - len(queued) - len(pending) - len(path_rows))
    tools = composer_snap.active_tools
    region = LiveRegion(
        remaining=remaining_live,
        views=composer_snap.live_views,
        tools=tools,
        stream_rows=composer_snap.stream_rows if not tools and remaining_live > 0 else (),
        has_stream_dispatch=composer_snap.has_stream_dispatch,
        spinner=composer_snap.spinner,
        key_resolver=app.effective_shortcut_for,
    )
    combined_live = list(layout_live_region(region, width=width, styles=app.styles))
    if composer_snap.attachment_path is not None:
        row = len(combined_live) + len(popup) + len(queued) + len(pending)
        cursor = (row, attachment_path_cursor(composer_snap.attachment_path, width))
    elif cursor is not None and (combined_live or popup or queued or pending):
        row, column = cursor
        cursor = (row + len(combined_live) + len(popup) + len(queued) + len(pending), column)
    app.terminal.paint_frame(
        TuiFrame(
            transcript_rows=(),
            chrome_rows=(*combined_live, *popup, *queued, *pending, *path_rows, *composer_rows, *footer_rows),
            cursor=cursor,
        )
    )
