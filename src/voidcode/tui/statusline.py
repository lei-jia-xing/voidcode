"""Lualine-style declarative statusline segments and narrow-width layout."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from voidcode.sdk._client_common import HealthStatus
from voidcode.sdk._client_protocol import (
    ClientCapability,
    SessionTransport,
)
from voidcode.sdk.views import (
    ComponentStyle,
    FieldsViewData,
    NoticeViewData,
    PluginViewDescriptor,
    StatusViewData,
    UiViewData,
)

from .chrome import ChromeConfig
from .formatting import (
    effort_segment,
    footer_row,
    format_cost_usd,
    format_tokens_per_second,
    model_segment,
    safe,
    short_workspace,
    shorten_workspace_tail,
)
from .styles import Styles, resolve_component
from .term import clamp_row, visible_width
from .ui_layout import render_ui_view

__all__ = ["StatuslineSnapshot", "render_statusline_row"]


@dataclass(frozen=True, slots=True)
class StatuslineSnapshot:
    """Frozen inputs for rendering one statusline row without touching ``CoreTuiApp``."""

    chrome: ChromeConfig
    upgrade: HealthStatus | None
    client: SessionTransport
    session_id: str
    show_session: bool
    catalog_revision: str
    latest_input_tokens: int | None
    cumulative_input_tokens: int
    cumulative_output_tokens: int
    run_active: bool
    gate_open: bool
    shell_input: bool
    live_views: tuple[PluginViewDescriptor, ...] = ()
    custom_configured: bool = False
    latest_cache_read_tokens: int | None = None
    cumulative_cost_usd: float | None = None
    has_unknown_cost: bool = False
    latest_output_tps: float | None = None


_CONTEXT_ERROR_RATIO = 0.95
_CONTEXT_WARNING_RATIO = 0.80


def _context_ratio_slot(used: int, window: int | None, *, default_slot: str = "statusline_muted") -> str:
    if window is None or window <= 0:
        return default_slot
    ratio = used / window
    if ratio >= _CONTEXT_ERROR_RATIO:
        return "error"
    if ratio >= _CONTEXT_WARNING_RATIO:
        return "warning"
    return default_slot


def _format_context_text(used: int, window: int | None, cache_read: int | None) -> str:
    used_str = f"{used / 1000.0:.1f}k"
    if window is not None and window > 0:
        text = f"{used_str}/{window / 1000.0:.0f}k ({round(used * 100 / window)}%)"
    else:
        text = f"{used_str} ctx"
    if cache_read is not None and used > 0:
        text = f"{text} · {round(min(cache_read, used) * 100 / used)}% cache"
    return text


def _usage_text(snap: StatuslineSnapshot, *, include_cost: bool, compact: bool = False) -> str | None:
    total = snap.cumulative_input_tokens + snap.cumulative_output_tokens
    cost_text = (
        format_cost_usd(snap.cumulative_cost_usd, approx=snap.has_unknown_cost, compact=compact)
        if include_cost and snap.cumulative_cost_usd is not None
        else None
    )
    if total > 0 and cost_text is not None:
        return f"{total / 1000.0:.1f}k · {cost_text}"
    if cost_text is not None:
        return cost_text
    if total > 0:
        return f"{total / 1000.0:.1f}k" if compact else f"{total / 1000.0:.1f}k total"
    return None


def _mode_label(snap: StatuslineSnapshot) -> tuple[str, str]:
    if snap.upgrade is not None and snap.upgrade.fenced:
        return "FENCED", "warning"
    if snap.gate_open:
        return "WAIT", "warning"
    if snap.run_active:
        return "RUN", "statusline_mode"
    if snap.shell_input:
        return "SHELL", "statusline_mode"
    return "IDLE", "statusline_mode"


def _status_span(styles: Styles, slot: str, text: str) -> str:
    if styles.surfaces == "tinted":
        bg = styles.surface_bg("panel")
        return styles.render(slot, text, background=bg) if bg is not None else styles.render(slot, text)
    return styles.fg(slot, text)


def _styled_status_span(styles: Styles, default_slot: str, text: str, *, style: ComponentStyle | None = None) -> str:
    fg, bg, tone_slot = resolve_component(style)
    slot = tone_slot or default_slot
    if bg is None and styles.surfaces == "tinted":
        bg = styles.surface_bg("panel")
    if fg is not None or bg is not None:
        return styles.render(slot, text, color=fg, background=bg)
    return _status_span(styles, slot, text)


def _plugin_segment_text(view: PluginViewDescriptor, styles: Styles, *, max_width: int) -> str:
    parsed = view.parsed_data
    if isinstance(parsed, StatusViewData):
        label_text = clamp_row(f"{safe(parsed.label)}: {safe(parsed.value)}", max_width)
        return _styled_status_span(styles, "statusline_accent", label_text, style=parsed.style)
    if isinstance(parsed, NoticeViewData):
        default_slot = "error" if parsed.level == "error" else "warning" if parsed.level == "warning" else "statusline_accent"
        return _styled_status_span(styles, default_slot, clamp_row(safe(parsed.message), max_width), style=parsed.style)
    if isinstance(parsed, FieldsViewData) and parsed.rows:
        first = parsed.rows[0]
        return _styled_status_span(styles, "statusline_accent", clamp_row(f"{safe(first.label)}: {safe(first.value)}", max_width), style=parsed.style)
    if isinstance(parsed, UiViewData):
        rows = render_ui_view(parsed, max_width, styles)
        return clamp_row(rows[0], max_width) if rows else ""
    return _status_span(styles, "statusline_accent", clamp_row(safe(view.title), max_width))


def _render_segment(
    name: str,
    snap: StatuslineSnapshot,
    styles: Styles,
    *,
    width: int,
    workspace_full: str,
    plugin_views: dict[str, PluginViewDescriptor],
) -> tuple[str, int] | None:
    """Return ``(rendered_text, drop_priority)`` where higher drops first."""
    model = snap.upgrade.model if snap.upgrade is not None else None
    if name == "mode":
        label, slot = _mode_label(snap)
        rendered = styles.render(slot, label if styles.surfaces == "transparent" else f" {label} ", bold=True)
        return rendered, 50
    if name == "workspace":
        return (_status_span(styles, "statusline_muted", workspace_full), 30) if workspace_full else None
    if name == "session":
        show = snap.show_session or snap.custom_configured
        if show and snap.session_id:
            return _status_span(styles, "statusline_muted", snap.session_id[:8]), 40
        return None
    if name == "model":
        if snap.upgrade is None:
            return None
        return _status_span(styles, "statusline", model_segment(model)), 0
    if name == "effort":
        effort = effort_segment(model)
        return (_status_span(styles, "statusline_accent", effort), 10) if effort else None
    if name == "context":
        if snap.latest_input_tokens is None:
            return None
        window = model.context_window if model is not None else None
        context_text = _format_context_text(snap.latest_input_tokens, window, snap.latest_cache_read_tokens)
        slot = _context_ratio_slot(snap.latest_input_tokens, window) if window is not None and window > 0 else "statusline_muted"
        return _status_span(styles, slot, context_text), 20
    if name == "usage":
        usage_text = _usage_text(snap, include_cost=("cost" not in snap.chrome.statusline_segments))
        return (_status_span(styles, "statusline_muted", usage_text), 60) if usage_text is not None else None
    if name == "cost":
        if snap.cumulative_cost_usd is None:
            return None
        cost_text = format_cost_usd(snap.cumulative_cost_usd, approx=snap.has_unknown_cost)
        return _status_span(styles, "statusline_accent", cost_text), 55
    if name == "speed":
        if snap.latest_output_tps is None:
            return None
        speed_text = format_tokens_per_second(snap.latest_output_tps)
        return (_status_span(styles, "statusline_muted", speed_text), 65) if speed_text else None
    if name == "theme":
        return _status_span(styles, "statusline_accent", f"theme:{styles.theme_name}"), 70
    if name == "style":
        return _status_span(styles, "statusline_muted", f"style:{snap.chrome.style}"), 80
    if name == "revision":
        return (_status_span(styles, "statusline_muted", snap.catalog_revision[:8]), 85) if snap.catalog_revision else None
    key = name.removeprefix("plugin:")
    if key in plugin_views:
        rendered = _plugin_segment_text(plugin_views[key], styles, max_width=max(8, width // 3))
        return (rendered, 45) if rendered else None
    return None


def _shrink_elastic_segment(
    name: str,
    rendered: str,
    *,
    snap: StatuslineSnapshot,
    styles: Styles,
    workspace_full: str,
    room: int,
) -> str | None:
    """Try elastically compacting a segment before dropping it on narrow terminals."""
    model = snap.upgrade.model if snap.upgrade is not None else None
    if name == "workspace" and workspace_full and visible_width(rendered) > room:
        short = shorten_workspace_tail(workspace_full, room)
        return _status_span(styles, "statusline_muted", short) if short is not None else None
    if name == "model" and model is not None:
        full_text = model_segment(model)
        if "/" in full_text:
            short_model = full_text.split("/", 1)[1]
            if visible_width(short_model) < visible_width(full_text):
                return _status_span(styles, "statusline", short_model)
    if name == "context" and snap.latest_input_tokens is not None:
        compact_ctx = f"{snap.latest_input_tokens // 1000}k" if snap.latest_input_tokens >= 1000 else f"{snap.latest_input_tokens}"
        slot = _context_ratio_slot(snap.latest_input_tokens, model.context_window if model is not None else None)
        candidate = _status_span(styles, slot, compact_ctx)
        if visible_width(candidate) < visible_width(rendered):
            return candidate
    if name == "usage":
        include_cost = "cost" not in snap.chrome.statusline_segments
        compact_usage = _usage_text(snap, include_cost=include_cost, compact=True)
        if compact_usage is not None:
            cand = _status_span(styles, "statusline_muted", compact_usage)
            if visible_width(cand) < visible_width(rendered) and (
                visible_width(cand) <= room or not include_cost or snap.cumulative_cost_usd is None
            ):
                return cand
        total = snap.cumulative_input_tokens + snap.cumulative_output_tokens
        if total > 0:
            tokens_only = _status_span(styles, "statusline_muted", f"{total / 1000.0:.1f}k")
            if visible_width(tokens_only) < visible_width(rendered):
                return tokens_only
    if name == "cost" and snap.cumulative_cost_usd is not None:
        compact_cost = _status_span(
            styles, "statusline_accent", format_cost_usd(snap.cumulative_cost_usd, approx=snap.has_unknown_cost, compact=True)
        )
        if visible_width(compact_cost) < visible_width(rendered):
            return compact_cost
    if name == "speed" and snap.latest_output_tps is not None:
        compact_speed_text = format_tokens_per_second(snap.latest_output_tps, compact=True)
        if compact_speed_text:
            compact_speed = _status_span(styles, "statusline_muted", compact_speed_text)
            if visible_width(compact_speed) < visible_width(rendered):
                return compact_speed
    return None


def _fit_segments(
    items: list[tuple[str, str, int]],
    *,
    separator: str,
    width: int,
    workspace_full: str,
    snap: StatuslineSnapshot,
    styles: Styles,
) -> str:
    sep = _status_span(styles, "statusline_muted", separator)
    sep_w = visible_width(separator)

    def join_text(entries: Sequence[tuple[str, str, int]]) -> str:
        return sep.join(rendered for _name, rendered, _prio in entries)

    active = list(items)
    joined = join_text(active)
    if visible_width(joined) <= width:
        fitted = joined
    else:
        compacted: set[str] = set()
        while visible_width(join_text(active)) > width:
            highest = max(active, key=lambda entry: entry[2])
            target: tuple[str, str, int] | None = None
            if highest[0] in ("workspace", "context", "model", "usage", "cost", "speed") and highest[0] not in compacted:
                target = highest
            elif highest[2] < 20 and "context" not in compacted and any(entry[0] == "context" for entry in active):
                target = next(entry for entry in active if entry[0] == "context")
            elif len(active) <= 2 and highest[2] <= 10 and "model" not in compacted and any(entry[0] == "model" for entry in active):
                target = next(entry for entry in active if entry[0] == "model")
            if target is not None:
                seg_name = target[0]
                other_w = sum(visible_width(item[1]) for item in active if item[0] != seg_name) + sep_w * max(0, len(active) - 1)
                room = width - other_w
                smaller = _shrink_elastic_segment(
                    seg_name,
                    target[1],
                    snap=snap,
                    styles=styles,
                    workspace_full=workspace_full,
                    room=room,
                )
                compacted.add(seg_name)
                if smaller is not None and visible_width(smaller) < visible_width(target[1]):
                    active = [(n, smaller if n == seg_name else r, p) for n, r, p in active]
                    continue
            if len(active) <= 1:
                break
            active.remove(highest)
        fitted = clamp_row(join_text(active), width)
    if styles.surfaces == "tinted":
        bg = styles.surface_bg("panel")
        pad_w = max(0, width - visible_width(fitted))
        if bg is not None and pad_w > 0:
            fitted = f"{fitted}{styles.render('statusline', ' ' * pad_w, background=bg)}"
    return fitted


def render_statusline_row(snap: StatuslineSnapshot, *, width: int, styles: Styles) -> str:
    """Render the active statusline row, preserving ``classic`` default output."""
    if snap.chrome.footer == "off" or width <= 0:
        return ""
    model = snap.upgrade.model if snap.upgrade is not None else None
    local = snap.client.capabilities.supports(ClientCapability.EMBEDDED)
    workspace = short_workspace(snap.upgrade.workspace, local=local) if snap.upgrade is not None and snap.upgrade.workspace else ""

    statusline_views = {f"{view.owner}.{view.name}": view for view in snap.live_views if view.is_statusline}
    # Keep transparent native classic clean without bright_black chrome or opaque bg slabs;
    # named palettes and surface-tinted classic use rich segment styling directly.
    if (
        snap.chrome.style == "classic"
        and styles.theme_name == "native"
        and styles.surfaces == "transparent"
        and not snap.custom_configured
        and not statusline_views
    ):
        context_segment: str | None = None
        if snap.latest_input_tokens is not None:
            window = model.context_window if model is not None else None
            context_text = _format_context_text(snap.latest_input_tokens, window, snap.latest_cache_read_tokens)
            if window is not None and window > 0:
                ctx_slot = _context_ratio_slot(snap.latest_input_tokens, window, default_slot="")
                context_segment = styles.fg(ctx_slot, context_text) if ctx_slot else context_text
            else:
                context_segment = context_text
        usage_segment = _usage_text(snap, include_cost=True)
        model_text = "" if snap.upgrade is None else model_segment(model)
        raw = footer_row(
            workspace,
            model_text,
            effort_segment(model),
            context_segment,
            usage_segment,
            session=snap.session_id[:8] if snap.show_session and snap.session_id else None,
            width=width,
            compact=snap.chrome.footer == "compact",
        )
        if not raw:
            return " " if snap.upgrade is None else ""
        return styles.fg("text", raw)

    segment_names = list(snap.chrome.statusline_segments)
    if snap.chrome.footer == "compact" and not snap.custom_configured:
        segment_names = [name for name in segment_names if name in ("mode", "model", "effort")]
    for key in statusline_views:
        if key not in segment_names and f"plugin:{key}" not in segment_names:
            segment_names.append(key)

    rendered_items: list[tuple[str, str, int]] = []
    for seg_name in segment_names:
        item = _render_segment(seg_name, snap, styles, width=width, workspace_full=workspace, plugin_views=statusline_views)
        if item is not None:
            rendered_items.append((seg_name, item[0], item[1]))
    if not rendered_items:
        return " " if snap.upgrade is None else ""
    return _fit_segments(
        rendered_items,
        separator=snap.chrome.statusline_separator,
        width=width,
        workspace_full=workspace,
        snap=snap,
        styles=styles,
    )
