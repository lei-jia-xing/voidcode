"""Pure layout & ANSI row renderer for declarative ``sdk.ui`` node trees."""

from __future__ import annotations

from collections.abc import Callable

from rich import box as rich_box
from rich.panel import Panel
from rich.syntax import Syntax
from rich.text import Text

from voidcode.sdk import ui
from voidcode.sdk.ui import (
    BadgeNode,
    BulletsNode,
    CodeNode,
    ColNode,
    DiffNode,
    DividerNode,
    KeyHintNode,
    KeyValueNode,
    MarkdownNode,
    PanelNode,
    ProgressNode,
    RowNode,
    SpacerNode,
    SpinnerNode,
    TableNode,
    TextNode,
    UiNode,
    UiViewData,
    WhenNode,
)
from voidcode.sdk.views import (
    DiffViewData,
    FieldsViewData,
    JsonViewData,
    MarkdownViewData,
    MediaViewData,
    NoticeViewData,
    StatusViewData,
    TableViewData,
    ViewData,
)

from .keys import Key
from .styles import SPINNER_FRAMES, Styles, resolve_component
from .term import clamp_row, escape_terminal_controls, render_lines, visible_width
from .view_outcomes import OverlayActionSelected, OverlayCancelled
from .view_overlays import frame_overlay_panel, scroll_offset_for_key
from .view_renderers import render_diff, render_grid_table, render_kv_rows, render_markdown

__all__ = [
    "InteractiveUiOverlay",
    "measure_node_width",
    "render_ui_node",
    "render_ui_view",
    "view_as_ui_data",
]


def view_as_ui_data(data: ViewData) -> UiViewData | None:
    """Convert non-interactive discrete ``ViewData`` kinds into canonical ``UiViewData``."""
    if isinstance(data, UiViewData):
        return data
    if isinstance(data, TableViewData):
        parts: list[UiNode] = [ui.table(data.columns, data.rows)]
        if data.total_rows is not None and data.total_rows > len(data.rows) and data.reference is not None:
            parts.append(ui.text(f"[showing {len(data.rows)}/{data.total_rows} rows; full table: {data.reference.uri}]", highlight="dim"))
        return UiViewData(root=parts[0] if len(parts) == 1 else ui.col(*parts, gap=1))
    if isinstance(data, FieldsViewData):
        return UiViewData(root=ui.kv(*((r.label, r.value) for r in data.rows)))
    if isinstance(data, StatusViewData):
        return UiViewData(root=ui.kv((data.label, data.value)))
    if isinstance(data, NoticeViewData):
        tone: ui.HighlightGroup = "error" if data.level == "error" else "warning" if data.level == "warning" else "text"
        return UiViewData(root=ui.text(data.message, highlight=tone))
    if isinstance(data, JsonViewData):
        parts = [ui.code(data.preview, language="json")]
        if data.reference is not None:
            parts.append(ui.text(f"[full JSON: {data.reference.uri}]", highlight="dim"))
        return UiViewData(root=parts[0] if len(parts) == 1 else ui.col(*parts, gap=1))
    if isinstance(data, DiffViewData):
        return UiViewData(root=DiffNode(before=data.before, after=data.after, path=data.path))
    if isinstance(data, MediaViewData):
        label = "Image" if data.mime.startswith("image/") else "Audio" if data.mime.startswith("audio/") else "Media"
        return UiViewData(root=ui.text(f"[{label}: {data.mime}, {data.reference.bytes} bytes, {data.reference.uri}] {data.alt}"))
    return None


def _wrap_or_clip_line(text: Text, width: int, *, wrap: str, styles: Styles) -> list[str]:
    if width <= 0:
        return []
    if wrap == "word":
        return render_lines(text, width, theme=styles.rich_theme(), color_system=styles.color_system)
    rendered = render_lines(text, max(width, 512), theme=styles.rich_theme(), color_system=styles.color_system, no_wrap=True)
    result: list[str] = []
    for line in rendered:
        if visible_width(line) <= width:
            result.append(line)
        elif wrap == "ellipsis":
            result.append(clamp_row(line, max(1, width - 1)) + "…" if width > 1 else clamp_row(line, 1))
        else:
            result.append(clamp_row(line, width))
    return result


def _align_row(row: str, width: int, align: str) -> str:
    if align == "left":
        return clamp_row(row, width)
    gap = max(0, width - visible_width(row))
    if gap == 0:
        return clamp_row(row, width)
    if align == "center":
        left = gap // 2
        return clamp_row((" " * left) + row, width)
    return clamp_row((" " * gap) + row, width)


def measure_node_width(
    node: UiNode,
    max_width: int,
    styles: Styles,
    *,
    spinner_char: str = SPINNER_FRAMES[0],
    key_resolver: Callable[[str], str] | None = None,
) -> int:
    """Estimate intrinsic single-line width for ``fit`` children in a ``RowNode``."""
    if max_width <= 0:
        return 0
    if isinstance(node, TextNode):
        if isinstance(node.width, int):
            return min(max_width, node.width)
        plain = "".join(span.text for span in node.spans)
        return min(max_width, visible_width(escape_terminal_controls(plain)))
    if isinstance(node, BadgeNode):
        return min(max_width, visible_width(f"[{escape_terminal_controls(node.label)}]"))
    if isinstance(node, KeyHintNode):
        chord = key_resolver(node.action) if (node.action and key_resolver) else node.chord
        return min(max_width, visible_width(f"[{escape_terminal_controls(chord)}] {escape_terminal_controls(node.label)}"))
    if isinstance(node, SpinnerNode):
        return min(max_width, visible_width(f"{spinner_char} {escape_terminal_controls(node.label)}"))
    if isinstance(node, ProgressNode):
        prefix = f"{escape_terminal_controls(node.label)} " if node.label else ""
        pct = " 100%" if node.show_percent else ""
        return min(max_width, visible_width(prefix) + node.bar_width + 2 + len(pct))
    if isinstance(node, WhenNode):
        branch = node.then if max_width >= node.min_width else node.otherwise
        return 0 if branch is None else measure_node_width(branch, max_width, styles, spinner_char=spinner_char, key_resolver=key_resolver)
    rows = render_ui_node(node, max_width, styles, spinner_char=spinner_char, key_resolver=key_resolver)
    return min(max_width, max((visible_width(row) for row in rows), default=0))


def _layout_row(
    node: RowNode,
    width: int,
    styles: Styles,
    *,
    spinner_char: str,
    key_resolver: Callable[[str], str] | None,
    panel_box: rich_box.Box | None,
) -> list[str]:
    children = node.children
    if not children or width <= 0:
        return []
    gap_count = max(0, len(children) - 1)
    gap_budget = min(node.gap, max(0, (width - len(children)) // gap_count)) if gap_count and width > len(children) else 0
    total_gap = gap_budget * gap_count
    avail = max(1, width - total_gap)

    specs: list[int | str] = []
    for child in children:
        child_width = getattr(child, "width", "fit")
        specs.append(child_width)

    allocated: list[int] = [0] * len(children)
    fill_indices: list[int] = []
    used = 0
    for idx, (child, spec) in enumerate(zip(children, specs, strict=True)):
        if spec == "fill":
            fill_indices.append(idx)
        elif isinstance(spec, int):
            w = min(spec, max(1, avail - used))
            allocated[idx] = w
            used += w
        else:
            measured = measure_node_width(child, max(1, avail - used), styles, spinner_char=spinner_char, key_resolver=key_resolver)
            w = max(1, min(measured, max(1, avail - used)))
            allocated[idx] = w
            used += w

    remaining = max(0, avail - used)
    if fill_indices:
        each = remaining // len(fill_indices)
        extra = remaining % len(fill_indices)
        for pos, idx in enumerate(fill_indices):
            allocated[idx] = max(1, each + (1 if pos < extra else 0))

    rendered_cols = [
        render_ui_node(child, col_w, styles, spinner_char=spinner_char, key_resolver=key_resolver, panel_box=panel_box)
        for child, col_w in zip(children, allocated, strict=True)
    ]
    height = max((len(col) for col in rendered_cols), default=0)
    if height == 0:
        return []

    gap_str = " " * gap_budget
    output: list[str] = []
    for row_idx in range(height):
        cells: list[str] = []
        for col_idx, col_rows in enumerate(rendered_cols):
            raw = col_rows[row_idx] if row_idx < len(col_rows) else ""
            col_w = allocated[col_idx]
            pad = max(0, col_w - visible_width(raw))
            if node.justify == "between" and not fill_indices:
                cells.append(clamp_row(raw, col_w))
            elif col_idx < len(rendered_cols) - 1:
                cells.append(clamp_row(raw, col_w) + (" " * pad))
            else:
                cells.append(clamp_row(raw, col_w))
        if node.justify == "between" and len(cells) >= 2 and not fill_indices:
            content_w = sum(visible_width(cell) for cell in cells)
            slack = max(0, width - content_w)
            between = slack // (len(cells) - 1)
            extra = slack % (len(cells) - 1)
            pieces: list[str] = []
            for idx, cell in enumerate(cells):
                pieces.append(cell)
                if idx < len(cells) - 1:
                    pieces.append(" " * (between + (1 if idx < extra else 0)))
            line = "".join(pieces)
        elif node.justify == "end" and not fill_indices:
            joined = gap_str.join(cells)
            lead = max(0, width - visible_width(joined))
            line = (" " * lead) + joined
        else:
            line = gap_str.join(cells)
        output.append(clamp_row(line, width))
    return output


def render_ui_node(
    node: UiNode,
    width: int,
    styles: Styles,
    *,
    spinner_char: str = SPINNER_FRAMES[0],
    key_resolver: Callable[[str], str] | None = None,
    panel_box: rich_box.Box | None = None,
) -> list[str]:
    """Render one declarative ``UiNode`` tree into ANSI row strings at ``width``."""
    if width <= 0:
        return []

    if isinstance(node, TextNode):
        rich_text = Text()
        for span in node.spans:
            clean = escape_terminal_controls(span.text, preserve_newlines=True, preserve_tabs=True)
            hl = span.highlight or node.highlight or "text"
            rich_text.append(
                clean,
                style=styles.style(
                    hl,
                    color=span.foreground,
                    background=span.background,
                    bold=span.bold,
                    italic=span.italic,
                    dim=span.dim,
                    underline=span.underline,
                    reverse=span.reverse,
                ),
            )
        target_w = min(width, node.width) if isinstance(node.width, int) else width
        lines = _wrap_or_clip_line(rich_text, target_w, wrap=node.wrap, styles=styles)
        return [_align_row(line, target_w, node.align) for line in lines]

    if isinstance(node, RowNode):
        target_w = min(width, node.width) if isinstance(node.width, int) else width
        return _layout_row(node, target_w, styles, spinner_char=spinner_char, key_resolver=key_resolver, panel_box=panel_box)

    if isinstance(node, ColNode):
        target_w = min(width, node.width) if isinstance(node.width, int) else width
        out: list[str] = []
        for idx, child in enumerate(node.children):
            child_rows = render_ui_node(child, target_w, styles, spinner_char=spinner_char, key_resolver=key_resolver, panel_box=panel_box)
            if idx > 0 and node.gap > 0 and out and child_rows:
                out.extend([""] * node.gap)
            out.extend(child_rows)
        return out

    if isinstance(node, PanelNode):
        target_w = min(width, node.width) if isinstance(node.width, int) else width
        if panel_box is None:
            pad_str = " " * max(0, node.padding)
            inner_w = max(1, target_w - node.padding)
            child_rows = render_ui_node(node.child, inner_w, styles, spinner_char=spinner_char, key_resolver=key_resolver, panel_box=None)
            rows: list[str] = []
            if node.title:
                rule_ch = styles.symbol("divider") or "─"
                header = Text(escape_terminal_controls(node.title), style=styles.style(node.title_highlight, bold=True))
                if node.subtitle:
                    header.append(f" · {escape_terminal_controls(node.subtitle)}", style=styles.style("dim"))
                rule_room = max(0, target_w - visible_width(header.plain) - 2)
                if rule_room >= 3:
                    header.append(f"  {rule_ch * rule_room}", style=styles.style("border", dim=True))
                rows.extend(render_lines(header, target_w, theme=styles.rich_theme(), color_system=styles.color_system, no_wrap=True))
            elif node.subtitle:
                sub = Text(escape_terminal_controls(node.subtitle), style=styles.style("dim"))
                rows.extend(render_lines(sub, target_w, theme=styles.rich_theme(), color_system=styles.color_system, no_wrap=True))
            for child_row in child_rows:
                rows.append(clamp_row(f"{pad_str}{child_row}" if child_row else "", target_w))
            return rows
        inner_w = max(1, target_w - 2 - node.padding * 2)
        child_rows = render_ui_node(node.child, inner_w, styles, spinner_char=spinner_char, key_resolver=key_resolver, panel_box=panel_box)
        body = Text.from_ansi("\n".join(child_rows)) if child_rows else Text("")
        title = Text(escape_terminal_controls(node.title), style=styles.style(node.title_highlight)) if node.title else None
        subtitle = Text(escape_terminal_controls(node.subtitle), style=styles.style("dim")) if node.subtitle else None
        panel = Panel(
            body,
            title=title,
            subtitle=subtitle,
            box=panel_box,
            border_style=styles.style(node.highlight),
            padding=(0, node.padding),
            expand=(node.width == "fill"),
        )
        return render_lines(panel, target_w, theme=styles.rich_theme(), color_system=styles.color_system)

    if isinstance(node, DividerNode):
        ch = styles.symbol("divider") or "─"
        if not node.label:
            return [clamp_row(styles.render(node.highlight, ch * width), width)]
        clean_label = f" {escape_terminal_controls(node.label)} "
        left_count = 2 if width >= visible_width(clean_label) + 4 else 0
        right_count = max(0, width - left_count - visible_width(clean_label))
        row_text = Text.assemble(
            (ch * left_count, styles.style(node.highlight)),
            (clean_label, styles.style("title")),
            (ch * right_count, styles.style(node.highlight)),
        )
        return render_lines(row_text, width, theme=styles.rich_theme(), color_system=styles.color_system, no_wrap=True)

    if isinstance(node, SpacerNode):
        return [""] * node.rows

    if isinstance(node, BadgeNode):
        clean = f"[{escape_terminal_controls(node.label)}]"
        return [clamp_row(styles.render(node.highlight, clean, bold=True), width)]

    if isinstance(node, KeyHintNode):
        chord = key_resolver(node.action) if (node.action and key_resolver) else node.chord
        hint = Text.assemble(
            (f"[{escape_terminal_controls(chord)}] ", styles.style("key_hint", bold=True)),
            (escape_terminal_controls(node.label), styles.style("dim")),
        )
        return _wrap_or_clip_line(hint, width, wrap="ellipsis", styles=styles)

    if isinstance(node, ProgressNode):
        ratio = min(1.0, max(0.0, float(node.value) / float(node.total)))
        prefix = f"{escape_terminal_controls(node.label)} " if node.label else ""
        pct = f" {round(ratio * 100)}%" if node.show_percent else ""
        overhead = visible_width(prefix) + visible_width(pct) + 2
        bar_w = max(1, min(node.bar_width, width - overhead)) if width > overhead else max(1, min(node.bar_width, 4))
        filled = round(bar_w * ratio)
        empty = max(0, bar_w - filled)
        fill_ch = styles.symbol("progress.fill") or "█"
        empty_ch = styles.symbol("progress.empty") or "░"
        meter = Text.assemble(
            (prefix, styles.style("text")),
            ("[", styles.style("border")),
            (fill_ch * filled, styles.style(node.highlight)),
            (empty_ch * empty, styles.style("progress_track")),
            ("]", styles.style("border")),
            (pct, styles.style("dim")),
        )
        return _wrap_or_clip_line(meter, width, wrap="ellipsis", styles=styles)

    if isinstance(node, SpinnerNode):
        line = Text.assemble(
            (f"{spinner_char} ", styles.style(node.highlight, bold=True)),
            (escape_terminal_controls(node.label), styles.style("text")),
        )
        return _wrap_or_clip_line(line, width, wrap="ellipsis", styles=styles)

    if isinstance(node, KeyValueNode):
        return render_kv_rows(
            node.rows,
            width,
            styles,
            key_style=styles.style(node.key_highlight, bold=True),
            value_style=styles.style(node.value_highlight),
        )

    if isinstance(node, BulletsNode):
        marker = styles.symbol("bullet") if node.marker == "•" and styles.symbol("bullet") else node.marker
        clean_marker = escape_terminal_controls(marker)
        out: list[str] = []
        prefix_w = visible_width(clean_marker) + 1
        text_w = max(1, width - prefix_w)
        for item in node.items:
            item_lines = render_lines(
                Text(escape_terminal_controls(item), style=styles.style("text")),
                text_w,
                theme=styles.rich_theme(),
                color_system=styles.color_system,
            )
            for idx, line in enumerate(item_lines or [""]):
                head = styles.render(node.highlight, f"{clean_marker} ", bold=True) if idx == 0 else " " * prefix_w
                out.append(clamp_row(f"{head}{line}", width))
        return out

    if isinstance(node, TableNode):
        return render_grid_table(
            node.columns,
            node.rows,
            width,
            styles,
            header_style=styles.style(node.header_highlight, bold=True),
            value_style=styles.style(node.cell_highlight),
        )

    if isinstance(node, MarkdownNode):
        return render_markdown(MarkdownViewData(content=node.content), width, styles)

    if isinstance(node, CodeNode):
        syn = Syntax(
            escape_terminal_controls(node.source, preserve_newlines=True, preserve_tabs=True),
            node.language,
            theme=styles.syntax_theme(),
            line_numbers=node.line_numbers,
            word_wrap=True,
        )
        return render_lines(syn, width, theme=styles.rich_theme(), color_system=styles.color_system)

    if isinstance(node, DiffNode):
        return render_diff(DiffViewData(before=node.before, after=node.after, path=node.path), width, styles)

    if isinstance(node, WhenNode):
        branch = node.then if width >= node.min_width else node.otherwise
        if branch is None:
            return []
        return render_ui_node(branch, width, styles, spinner_char=spinner_char, key_resolver=key_resolver, panel_box=panel_box)

    raise ValueError(f"unsupported UI node: {type(node).__name__}")


def render_ui_view(
    data: UiViewData,
    width: int,
    styles: Styles | None = None,
    *,
    spinner_char: str = SPINNER_FRAMES[0],
    key_resolver: Callable[[str], str] | None = None,
    panel_box: rich_box.Box | None = None,
) -> list[str]:
    """Render one validated ``UiViewData`` payload into ANSI lines."""
    resolved = styles if styles is not None else Styles()
    return render_ui_node(
        data.root,
        width,
        resolved,
        spinner_char=spinner_char,
        key_resolver=key_resolver,
        panel_box=panel_box,
    )


class InteractiveUiOverlay:
    """Scrollable interactive overlay over a declarative ``UiViewData`` tree."""

    def __init__(self, data: UiViewData, *, revision_id: str = "", title: str = "View") -> None:
        self.view = data
        self.revision_id = revision_id
        self.title = title
        self.selected_index = 0
        self.scroll = 0
        self._max_scroll = 0

    @property
    def action(self) -> str:
        return self.view.actions[self.selected_index].action

    def handle_key(self, key: Key) -> OverlayCancelled | OverlayActionSelected | None:
        if key.name == "esc":
            return OverlayCancelled()
        scrolled = scroll_offset_for_key(key.name, self.scroll, self._max_scroll)
        if scrolled is not None:
            self.scroll = scrolled
        elif self.view.actions and key.name in ("tab", "right", "shift+tab", "left"):
            self.selected_index = (self.selected_index + (-1 if key.name in ("shift+tab", "left") else 1)) % len(self.view.actions)
        elif self.view.actions and key.name == "enter":
            selected = self.view.actions[self.selected_index]
            return OverlayActionSelected(
                action=selected.action,
                arguments=selected.arguments,
                prepare_input=selected.prepare_input,
                kind=selected.kind,
            )
        return None

    def render_rows(
        self,
        width: int,
        styles: Styles | None = None,
        *,
        max_rows: int = 22,
        panel_box: rich_box.Box | None = None,
        spinner_char: str = SPINNER_FRAMES[0],
        key_resolver: Callable[[str], str] | None = None,
    ) -> list[str]:
        resolved = styles if styles is not None else Styles()
        fg, bg, tone_slot = resolve_component(self.view.style)
        inner_w = max(1, width - 4)
        body = render_ui_view(self.view, inner_w, resolved, spinner_char=spinner_char, key_resolver=key_resolver, panel_box=panel_box)
        action_rows = min(3, max(1, max_rows - 5)) if self.view.actions else 0
        border_overhead = 2 if panel_box is not None else 1
        base_chrome = border_overhead + 1
        body_rows = max(1, max_rows - action_rows - base_chrome)
        if len(body) > body_rows:
            body_rows = max(1, max_rows - action_rows - (base_chrome + 1))
        self._max_scroll = max(0, len(body) - body_rows)
        self.scroll = min(self.scroll, self._max_scroll)
        hint_line = "↑/↓ scroll · Tab action · Enter · Esc" if self.view.actions else "↑/↓ scroll · Esc"
        text = Text(clamp_row(hint_line, inner_w) + "\n", style=resolved.style("dim"))
        visible_body = body[self.scroll : self.scroll + body_rows]
        if visible_body:
            text.append_text(Text.from_ansi("\n".join(visible_body)))
        if self._max_scroll > 0:
            indicator = f"Lines {self.scroll + 1}–{min(self.scroll + body_rows, len(body))}/{len(body)}"
            text.append("\n" + clamp_row(indicator, inner_w), style=resolved.style("dim"))
        if self.view.actions:
            cursor_glyph = resolved.symbol("nav.cursor") or "❯"
            start = max(0, self.selected_index - action_rows + 1)
            for index, act in enumerate(self.view.actions[start : start + action_rows], start=start):
                selected = index == self.selected_index
                text.append(
                    "\n" + clamp_row(f"{cursor_glyph if selected else ' '} {escape_terminal_controls(act.label)}", inner_w),
                    style=resolved.style("selection" if selected else "text", bold=selected),
                )
        return frame_overlay_panel(
            text,
            title=self.title,
            width=width,
            styles=resolved,
            panel_box=panel_box,
            border_slot=tone_slot or "border_active",
            border_color=fg,
            border_bg=bg,
            max_rows=max_rows,
        )
