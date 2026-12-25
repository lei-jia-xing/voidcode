"""Pure ANSI row renderers for plugin content, tools, and transcript entries."""

from __future__ import annotations

from collections.abc import Sequence

from rich.markdown import Heading, Markdown
from rich.style import Style
from rich.table import Table
from rich.text import Text

from voidcode.sdk.views import (
    DiffViewData,
    FieldRow,
    FieldsViewData,
    JsonViewData,
    MarkdownViewData,
    MediaViewData,
    NoticeViewData,
    StatusViewData,
    TableViewData,
    ViewData,
)

from ._diff_render import _append_unified_diff, _render_diff_body, _styles_arg, render_diff  # noqa: F401
from ._tool_render import (  # noqa: F401
    _content_part_has_reference,
    _format_compact_args,
    _format_scalar_arg,
    render_active_tool,
    render_active_tools_summary,
    render_tool_call,
    render_tool_result,
)
from .formatting import tone_prefix, tone_slot
from .styles import Styles, resolve_component
from .term import clamp_row, escape_terminal_controls, render_lines, visible_width


class _LeftHeading(Heading):
    """Left-aligned editorial markdown heading (no awkward H1 centering)."""

    LEVEL_ALIGN = {
        "h1": "left",
        "h2": "left",
        "h3": "left",
        "h4": "left",
        "h5": "left",
        "h6": "left",
    }


class _EditorialMarkdown(Markdown):
    elements = {**Markdown.elements, "heading_open": _LeftHeading}


def render_notice(data: NoticeViewData, width: int, styles: Styles | None = None) -> list[str]:
    resolved = _styles_arg(styles)
    fg, bg, component_slot = resolve_component(data.style, level=data.level)
    prefix = tone_prefix(data.level)
    slot = component_slot or tone_slot(data.level)
    message_slot = "text" if prefix or slot not in ("warning", "error", "success") else slot
    content = Text.assemble(
        (prefix, resolved.style(slot, color=fg, background=bg, bold=True)),
        (escape_terminal_controls(data.message), resolved.style(message_slot, color=fg, background=bg)),
    )
    return render_lines(content, width, theme=resolved.rich_theme(), color_system=resolved.color_system)


def render_assistant_markdown(text: str, width: int, styles: Styles | None = None) -> list[str]:
    """Assistant prose through the same markdown path as plugin views.

    One shared renderer for both so assistant output and plugin markdown can
    never drift apart in styling or control-byte handling.
    """
    return render_markdown(MarkdownViewData(content=text), width, styles)


def render_user_message(text: str, width: int, styles: Styles | None = None) -> list[str]:
    """User prompt anchored by a slim left accent rail (optional tint when surfaces=tinted)."""
    resolved = _styles_arg(styles)
    if width <= 0:
        return []
    clean = escape_terminal_controls(text, preserve_newlines=True, preserve_tabs=True)
    surface_bg = resolved.surface_bg("user")
    rail_glyph = resolved.symbol("rail") or "▎"
    rail = resolved.render("accent", rail_glyph, background=surface_bg)
    gap = resolved.render("user", " ", background=surface_bg) if width >= 3 else ""
    rail_prefix = f"{rail}{gap}"
    inner_w = max(1, width - visible_width(rail_prefix))
    lines = render_lines(
        Text(clean, style=resolved.style("user", background=surface_bg, bold=True)),
        inner_w,
        theme=resolved.rich_theme(),
        color_system=resolved.color_system,
    )
    rows: list[str] = []
    for line in lines:
        if surface_bg is not None:
            pad = max(0, inner_w - visible_width(line))
            inner = line + (resolved.render("user", " " * pad, background=surface_bg) if pad else "")
        else:
            inner = line
        rows.append(clamp_row(f"{rail_prefix}{inner}", width))
    return rows


def render_thinking(text: str, width: int, styles: Styles | None = None, *, collapsed: bool = True) -> list[str]:
    """Reasoning trace as subtle single-line summary by default, or rail-guided muted italic prose."""
    resolved = _styles_arg(styles)
    clean = escape_terminal_controls(text, preserve_newlines=True, preserve_tabs=True)
    glyph = resolved.symbol("thought.glyph") or "◇"
    if collapsed:
        first_line = clean.strip().splitlines()[0] if clean.strip() else ""
        if visible_width(first_line) > 60:
            first_line = clamp_row(first_line, 57) + "…"
        summary = f"{glyph} Thought ({len(clean)} chars) · {first_line}" if first_line else f"{glyph} Thought ({len(clean)} chars)"
        return [clamp_row(resolved.render("thinking", summary), width)]
    rail_glyph = resolved.symbol("rail") or "▎"
    prefix = f"{resolved.fg('dim', rail_glyph)} " if width >= 3 else ""
    inner_w = max(1, width - visible_width(prefix))
    lines = render_lines(
        Text(clean, style=resolved.style("thinking")),
        inner_w,
        theme=resolved.rich_theme(),
        color_system=resolved.color_system,
    )
    return [clamp_row(f"{prefix}{line}", width) for line in lines]


def render_markdown(data: MarkdownViewData, width: int, styles: Styles | None = None) -> list[str]:
    """Render plugin markdown with left-aligned headings and optional surface tinting.

    Control bytes are escaped first, so plugin text cannot emit terminal
    commands; rich's Markdown then owns headings, lists, tables and code.
    """
    resolved = _styles_arg(styles)
    content = escape_terminal_controls(data.content, preserve_newlines=True, preserve_tabs=True)
    document = _EditorialMarkdown(content)
    # rich names ``code_theme`` str but hands it straight to ``Syntax(theme=...)``,
    # which takes a SyntaxTheme: set it post-construction instead of lying in the call.
    document.__dict__["code_theme"] = resolved.syntax_theme()
    return render_lines(document, width, theme=resolved.rich_theme(), color_system=resolved.color_system)


def render_kv_rows(
    rows: Sequence[FieldRow],
    width: int,
    styles: Styles | None = None,
    *,
    key_style: Style | None = None,
    value_style: Style | None = None,
) -> list[str]:
    """Render two-column label/value rows using one shared borderless Rich table."""
    resolved = _styles_arg(styles)
    table = Table(show_header=False, box=None, padding=(0, 2), expand=False)
    table.add_column("Key", style=resolved.style("link", bold=True) if key_style is None else key_style, no_wrap=True)
    table.add_column("Value", style=resolved.style("text") if value_style is None else value_style, overflow="fold")
    for row in rows:
        table.add_row(
            Text(escape_terminal_controls(row.label)),
            Text(escape_terminal_controls(row.value)),
        )
    return render_lines(table, width, theme=resolved.rich_theme(), color_system=resolved.color_system)


def render_fields(data: FieldsViewData, width: int, styles: Styles | None = None) -> list[str]:
    resolved = _styles_arg(styles)
    fg, bg, tone_slot = resolve_component(data.style)
    return render_kv_rows(
        data.rows,
        width,
        resolved,
        key_style=resolved.style(tone_slot or "link", color=fg, background=bg, bold=True),
        value_style=resolved.style(tone_slot or "text", color=fg, background=bg),
    )


def render_status(data: StatusViewData, width: int, styles: Styles | None = None) -> list[str]:
    resolved = _styles_arg(styles)
    fg, bg, tone_slot = resolve_component(data.style)
    text = Text.assemble(
        ("* ", resolved.style(tone_slot or "success", color=fg, background=bg, bold=True)),
        (f"{escape_terminal_controls(data.label)}: ", resolved.style(tone_slot or "text", color=fg, background=bg, bold=True)),
        (escape_terminal_controls(data.value), resolved.style(tone_slot or "text", color=fg, background=bg)),
    )
    return render_lines(text, width, theme=resolved.rich_theme(), color_system=resolved.color_system)


def fit_table_column_widths(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    max_width: int,
    min_col_width: int = 6,
    padding: int = 4,
) -> list[int] | None:
    """Allocate priority-ordered column widths so narrow tables never crush lead identifier columns."""
    ncols = len(headers)
    if ncols <= 1 or max_width <= 0:
        return None
    ideal = [max(visible_width(escape_terminal_controls(h)), 1) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row[:ncols]):
            ideal[idx] = max(ideal[idx], visible_width(escape_terminal_controls(cell)))
    pad_total = padding * max(0, ncols - 1)
    if sum(ideal) + pad_total <= max_width:
        return None

    available = max(ncols * 3, max_width - pad_total)
    floor = min(min_col_width, max(3, available // ncols))
    widths = list(ideal)
    # Shrink rightmost lower-priority columns first while protecting lead columns above floor.
    while sum(widths) > available:
        shrinkable = [i for i, w in enumerate(widths) if w > floor]
        if not shrinkable:
            widest = max(range(ncols), key=lambda i: (widths[i], i))
            if widths[widest] <= 3:
                break
            widths[widest] -= 1
            continue
        target = max(shrinkable, key=lambda i: (widths[i] - floor, i))
        widths[target] -= 1
    return widths


def render_grid_table(
    columns: Sequence[str],
    rows: Sequence[Sequence[str]],
    width: int,
    styles: Styles | None = None,
    *,
    header_style: Style | None = None,
    value_style: Style | None = None,
) -> list[str]:
    """Render a priority-fitted borderless table shared across ``TableViewData`` and ``TableNode``."""
    resolved = _styles_arg(styles)
    fitted = fit_table_column_widths(columns, rows, max_width=width)
    table = Table(show_header=True, box=None, padding=(0, 2), expand=False)
    hdr = resolved.style("link", bold=True) if header_style is None else header_style
    cell_st = resolved.style("text") if value_style is None else value_style
    for idx, column in enumerate(columns):
        col_width = fitted[idx] if fitted is not None and idx < len(fitted) else None
        table.add_column(
            Text(escape_terminal_controls(column)),
            style=hdr,
            max_width=col_width,
            overflow="fold",
        )
    for row in rows:
        table.add_row(*[Text(escape_terminal_controls(cell), style=cell_st) for cell in row])
    return render_lines(table, width, theme=resolved.rich_theme(), color_system=resolved.color_system)


def render_table(data: TableViewData, width: int, styles: Styles | None = None) -> list[str]:
    resolved = _styles_arg(styles)
    fg, bg, tone_slot = resolve_component(data.style)
    rows = render_grid_table(
        data.columns,
        data.rows,
        width,
        resolved,
        header_style=resolved.style(tone_slot or "link", color=fg, background=bg, bold=True),
        value_style=resolved.style(tone_slot or "text", color=fg, background=bg),
    )
    if data.total_rows is not None and data.total_rows > len(data.rows) and data.reference is not None:
        rows.append(resolved.fg("dim", f"[showing {len(data.rows)}/{data.total_rows} rows; full table: {data.reference.uri}]"))
    return rows


def render_json(data: JsonViewData, width: int, styles: Styles | None = None) -> list[str]:
    resolved = _styles_arg(styles)
    fg, bg, tone_slot = resolve_component(data.style)
    preview = Text(
        escape_terminal_controls(data.preview, preserve_newlines=True, preserve_tabs=True),
        style=resolved.style(tone_slot or "text", color=fg, background=bg),
    )
    rows = render_lines(preview, width, theme=resolved.rich_theme(), color_system=resolved.color_system)
    if data.reference is not None:
        rows.append(resolved.fg("dim", f"[full JSON: {data.reference.uri}]"))
    return rows


def render_media(data: MediaViewData, width: int, styles: Styles | None = None) -> list[str]:
    resolved = _styles_arg(styles)
    fg, bg, tone_slot = resolve_component(data.style)
    label = "Image" if data.mime.startswith("image/") else "Audio" if data.mime.startswith("audio/") else "Media"
    line = f"[{label}: {data.mime}, {data.reference.bytes} bytes, {data.reference.uri}] {escape_terminal_controls(data.alt)}"
    return render_lines(
        Text(line, style=resolved.style(tone_slot or "text", color=fg, background=bg)),
        width,
        theme=resolved.rich_theme(),
        color_system=resolved.color_system,
    )


def render_static_view(data: ViewData, width: int, styles: Styles | None = None) -> list[str] | None:
    """Render inert view content only; forms, choices and UI actions cannot activate here."""
    if isinstance(data, NoticeViewData):
        return render_notice(data, width, styles)
    if isinstance(data, MarkdownViewData):
        return render_markdown(data, width, styles)
    if isinstance(data, FieldsViewData):
        return render_fields(data, width, styles)
    if isinstance(data, DiffViewData):
        return render_diff(data, width, styles)
    if isinstance(data, StatusViewData):
        return render_status(data, width, styles)
    if isinstance(data, TableViewData):
        return render_table(data, width, styles)
    if isinstance(data, JsonViewData):
        return render_json(data, width, styles)
    if isinstance(data, MediaViewData):
        return render_media(data, width, styles)
    return None
