"""Pure ANSI row renderers for plugin content, tools, and transcript entries."""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Mapping, Sequence

from rich.markdown import Heading, Markdown
from rich.style import Style
from rich.table import Table
from rich.text import Text

from voidcode.sdk.icons import Icon
from voidcode.sdk.json_values import json_wire_value
from voidcode.sdk.tools import (
    AttachmentOutput,
    CompositeOutput,
    ContentPart,
    EmptyOutput,
    JsonPart,
    MediaPart,
    TablePart,
    TextOutput,
    TextPart,
    ToolBody,
    ToolFailure,
    ToolResult,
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
)

from .formatting import pad_visible_row, tone_prefix, tone_slot
from .styles import Styles, render_icon, resolve_component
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


def _styles_arg(styles: Styles | None) -> Styles:
    """The caller's styles, or a default-depth handle when none travels with the call."""
    return styles if styles is not None else Styles()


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
    rail_prefix = f"{rail} " if width >= 3 else rail
    inner_w = max(1, width - visible_width(rail_prefix))
    lines = render_lines(
        Text(clean, style=resolved.style("user", background=surface_bg, bold=True)),
        inner_w,
        theme=resolved.rich_theme(),
        color_system=resolved.color_system,
    )
    rows: list[str] = []
    for line in lines:
        inner = pad_visible_row(line, inner_w) if surface_bg is not None else line
        rows.append(clamp_row(f"{rail_prefix}{inner}", width))
    return rows


def render_thinking(text: str, width: int, styles: Styles | None = None, *, collapsed: bool = True) -> list[str]:
    """Reasoning trace as subtle single-line summary by default, or rail-guided muted italic prose."""
    resolved = _styles_arg(styles)
    clean = escape_terminal_controls(text, preserve_newlines=True, preserve_tabs=True)
    glyph = resolved.symbol("thought.glyph") or "◇"
    if collapsed:
        first_line = clean.strip().splitlines()[0] if clean.strip() else ""
        if len(first_line) > 60:
            first_line = first_line[:57] + "…"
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


def _format_scalar_arg(value: object) -> tuple[str, bool]:
    if value is None:
        return "null", False
    if isinstance(value, bool):
        return ("true" if value else "false"), False
    if isinstance(value, (int, float)):
        return str(value), False
    if isinstance(value, str):
        if "\n" in value or "\r" in value or len(value) > 72:
            return f"…({len(value)} chars)", True
        clean = escape_terminal_controls(value)
        if len(clean) > 40 and not any(ch.isspace() for ch in clean) and "/" not in clean:
            return f"{clean[:8]}…", False
        if not clean or any(ch.isspace() for ch in clean):
            return f'"{clean}"', False
        return clean, False
    if isinstance(value, (list, tuple)):
        return f"[{len(value)} items]", True
    if isinstance(value, Mapping):
        return f"{{{len(value)} keys}}", True
    return escape_terminal_controls(str(value)[:32]), True


def _format_compact_args(arguments: object) -> tuple[str, bool]:
    """Minimalist key=value formatting for arbitrary tool arguments (zero tool-name guessing)."""
    wire = json_wire_value(arguments)
    if isinstance(wire, Mapping):
        if not wire:
            return "", False
        tokens: list[str] = []
        shortened = False
        for key, value in wire.items():
            clean_key = escape_terminal_controls(str(key))
            rendered_val, was_clipped = _format_scalar_arg(value)
            shortened = shortened or was_clipped
            tokens.append(f"{clean_key}={rendered_val}")
        return "  ".join(tokens), shortened
    dumped = json.dumps(wire, ensure_ascii=False, default=str)
    if dumped in ("{}", "[]", "null", ""):
        return "", False
    return escape_terminal_controls(dumped), len(dumped) > 72


def render_tool_call(name: str, arguments: object, width: int, styles: Styles | None = None, icon: Icon | None = None) -> list[str]:
    """Minimalist tool call header with inline compact args; huge inputs keep bounded preview + /show hint."""
    resolved = _styles_arg(styles)
    glyph = render_icon(icon)
    clean_name = escape_terminal_controls(name)
    inline_args, shortened = _format_compact_args(arguments)

    if inline_args and not shortened:
        single_line = Text.assemble(
            ((f"{glyph} " if glyph else ""), resolved.style("tool_icon")),
            (clean_name, resolved.style("tool", bold=True)),
            (f"  {inline_args}", resolved.style("dim")),
        )
        single_rows = render_lines(single_line, width, theme=resolved.rich_theme(), color_system=resolved.color_system)
        if len(single_rows) == 1:
            return single_rows

    header = Text.assemble(
        ((f"{glyph} " if glyph else ""), resolved.style("tool_icon")),
        (clean_name, resolved.style("tool", bold=True)),
    )
    rows = render_lines(header, width, theme=resolved.rich_theme(), color_system=resolved.color_system)
    if inline_args:
        preview = render_lines(
            Text(f"  {inline_args}", style=resolved.style("dim")),
            width,
            theme=resolved.rich_theme(),
            color_system=resolved.color_system,
        )
        rows.extend(preview[:2])
        if shortened or len(preview) > 2:
            rows.append(clamp_row(resolved.fg("dim", '… shortened · /show {"events":true}'), width))
    return rows


def render_active_tool(
    name: str,
    elapsed_seconds: float,
    output_tail: list[str],
    width: int,
    styles: Styles | None = None,
    icon: Icon | None = None,
    spinner: str = "",
    max_tail_rows: int = 0,
) -> list[str]:
    """Active tool in the Live region: 1-row header + allocated tail display rows."""
    resolved = _styles_arg(styles)
    glyph = render_icon(icon)
    spin = f"{spinner} " if spinner else ""
    elapsed = f" [{elapsed_seconds:.1f}s]"
    header = Text.assemble(
        (spin, resolved.style("spinner")),
        ((f"{glyph} " if glyph else ""), resolved.style("tool_icon")),
        (escape_terminal_controls(name), resolved.style("tool", bold=True)),
        (elapsed, resolved.style("dim")),
    )
    header_lines = render_lines(header, width, theme=resolved.rich_theme(), color_system=resolved.color_system)
    rows = [header_lines[0]] if header_lines else []

    if max_tail_rows > 0 and output_tail:
        tail_display_rows: list[str] = []
        for line in output_tail:
            styled_line = Text(f"  │ {escape_terminal_controls(line)}", style=resolved.style("dim"))
            wrapped = render_lines(styled_line, width, theme=resolved.rich_theme(), color_system=resolved.color_system)
            tail_display_rows.extend(wrapped)
        if tail_display_rows:
            rows.extend(tail_display_rows[-max_tail_rows:])
    return rows


def render_active_tools_summary(
    tools: list[tuple[str, float]],
    width: int,
    styles: Styles | None = None,
    spinner: str = "",
) -> list[str]:
    """Compact summary when active tools exceed available viewport rows."""
    resolved = _styles_arg(styles)
    spin = f"{spinner} " if spinner else ""
    names = ", ".join(f"{name} [{elapsed:.0f}s]" for name, elapsed in tools)
    text = Text.assemble(
        (spin, resolved.style("spinner")),
        (f"running {len(tools)} tools: ", resolved.style("tool", bold=True)),
        (escape_terminal_controls(names), resolved.style("dim")),
    )
    lines = render_lines(text, width, theme=resolved.rich_theme(), color_system=resolved.color_system)
    return [lines[0]] if lines else []


def _content_part_text(part: ContentPart) -> str:
    """One typed composite part's ordered readable text with reference URIs."""
    if isinstance(part, TextPart):
        if part.reference is not None:
            suffix = f"[full text: {part.reference.uri}]"
            return f"{part.text}\n{suffix}" if part.text else suffix
        return part.text
    if isinstance(part, MediaPart):
        mime_text = part.mime
        label = "Image" if mime_text.startswith("image/") else "Audio" if mime_text.startswith("audio/") else "Media"
        return f"[{label}: {mime_text}, {part.reference.bytes} bytes, {part.reference.uri}] {part.presentation}"
    if isinstance(part, TablePart):
        lines = ["\t".join(part.columns)]
        lines.extend("\t".join(row) for row in part.rows)
        if part.presentation:
            lines.insert(0, part.presentation)
        if part.total_rows is not None and part.total_rows > len(part.rows):
            if part.reference is None:  # rejected by TablePart.__post_init__
                raise ValueError("truncated table requires a reference")
            lines.append(f"[showing {len(part.rows)}/{part.total_rows} rows; full table: {part.reference.uri}]")
        return "\n".join(lines)
    if isinstance(part, JsonPart):
        return f"{part.preview}\n[full JSON: {part.reference.uri}]"
    raise ValueError(f"unsupported composite part: {type(part).__name__}")


def _content_part_has_reference(part: ContentPart) -> bool:
    if isinstance(part, (MediaPart, JsonPart)):
        return True
    return isinstance(part, (TextPart, TablePart)) and part.reference is not None


_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
#: Bound the gutter for hostile hunk headers: valid diffs never need more.
_MAX_DIFF_LINE_DIGITS = 5


def _diff_line_layout(diff_lines: Sequence[str]) -> list[tuple[str, str]]:
    """Classify each unified diff line and build its bounded ``old new`` gutter.

    Returns ``(gutter, kind)`` aligned with ``diff_lines``; kinds are ``added``,
    ``removed``, ``hunk``, and ``context``. Hunk body lines are numbered from
    the header starts, while headers and out-of-hunk text stay unnumbered. The
    gutter follows the widest line number actually shown, capped at six digits,
    so untrusted diff text cannot widen a card.
    """
    numbers: list[tuple[int | None, int | None]] = []
    kinds: list[str] = []
    old = new = 0
    in_hunk = False
    for line in diff_lines:
        header = _HUNK_HEADER.match(line)
        if header is not None:
            old, new = int(header.group(1)), int(header.group(2))
            in_hunk = True
            numbers.append((None, None))
            kinds.append("hunk")
            continue
        if line.startswith("\\"):
            numbers.append((None, None))
            kinds.append("context")
            continue
        if not in_hunk or line.startswith(("---", "+++")):
            in_hunk = False
            numbers.append((None, None))
            kinds.append("context")
            continue
        if line.startswith("+") and not line.startswith("+++"):
            numbers.append((None, new))
            kinds.append("added")
            new += 1
        elif line.startswith("-") and not line.startswith("---"):
            numbers.append((old, None))
            kinds.append("removed")
            old += 1
        elif line.startswith(" "):
            numbers.append((old, new))
            kinds.append("context")
            old += 1
            new += 1
        else:
            in_hunk = False
            numbers.append((None, None))
            kinds.append("context")
    highest = max((number for pair in numbers for number in pair if number is not None), default=0)
    width = min(_MAX_DIFF_LINE_DIGITS, max(1, len(str(highest))))
    gutters = [f"{_bounded_line_number(old_number, width)} {_bounded_line_number(new_number, width)} " for old_number, new_number in numbers]
    return [
        ("" if old_number is None and new_number is None else gutter, kind)
        for (old_number, new_number), gutter, kind in zip(numbers, gutters, kinds, strict=True)
    ]


def _bounded_line_number(number: int | None, width: int) -> str:
    if number is None:
        return " " * width
    text = str(number)
    if len(text) > width:
        text = "…" + text[-(width - 1) :] if width > 1 else "…"
    return text.rjust(width)


_WORD_TOKENS_RE = re.compile(r"\S+|\s+")


def _append_word_diff_line(
    target: Text,
    *,
    prefix: str,
    tokens: list[str],
    emphasized_ranges: set[int],
    base_style: Style,
    emph_style: Style,
) -> None:
    if not emphasized_ranges:
        target.append(prefix + escape_terminal_controls("".join(tokens)), style=base_style)
        return
    target.append(prefix, style=base_style)
    for idx, token in enumerate(tokens):
        clean = escape_terminal_controls(token)
        target.append(clean, style=emph_style if idx in emphasized_ranges else base_style)


def _append_unified_diff(
    target: Text,
    diff_lines: Sequence[str],
    *,
    styles: Styles,
    context_style: Style,
    gutter_prefix: bool = False,
) -> None:
    """Append hunk/line-numbered diff rows with word-level emphasis on paired changes."""
    layout = _diff_line_layout(diff_lines)
    added_bg = styles.surface_bg("diff_added")
    removed_bg = styles.surface_bg("diff_removed")
    removed_base = styles.style("diff_removed", background=removed_bg)
    added_base = styles.style("diff_added", background=added_bg)
    removed_emph = styles.style("diff_removed", background=removed_bg, bold=True, underline=True)
    added_emph = styles.style("diff_added", background=added_bg, bold=True, underline=True)
    lineno_style = styles.style("diff_lineno")
    hunk_style = styles.style("diff_hunk")
    rail_glyph = styles.symbol("rail") or "▎"
    guide_glyph = styles.symbol("boxRound.vertical") or "│"
    guide_style = styles.style("border", dim=True)
    add_rail_style = styles.style("diff_added", background=added_bg, bold=True)
    rem_rail_style = styles.style("diff_removed", background=removed_bg, bold=True)

    def _emit_prefix(kind: str) -> None:
        if not gutter_prefix:
            return
        if kind == "added":
            target.append(f"{rail_glyph} ", style=add_rail_style)
        elif kind == "removed":
            target.append(f"{rail_glyph} ", style=rem_rail_style)
        else:
            target.append(f"{guide_glyph} ", style=guide_style)

    idx = 0
    total = len(diff_lines)
    while idx < total:
        gutter, kind = layout[idx]
        line = diff_lines[idx]
        if kind == "removed":
            rem_end = idx
            while rem_end < total and layout[rem_end][1] == "removed":
                rem_end += 1
            add_start = rem_end
            add_end = add_start
            while add_end < total and layout[add_end][1] == "added":
                add_end += 1
            rem_count = rem_end - idx
            add_count = add_end - add_start
            if rem_count > 0 and rem_count == add_count:
                paired_added_tokens: list[tuple[list[str], set[int]]] = []
                for offset in range(rem_count):
                    old_raw = diff_lines[idx + offset][1:]
                    new_raw = diff_lines[add_start + offset][1:]
                    old_toks = _WORD_TOKENS_RE.findall(old_raw)
                    new_toks = _WORD_TOKENS_RE.findall(new_raw)
                    matcher = difflib.SequenceMatcher(None, old_toks, new_toks)
                    old_hi: set[int] = set()
                    new_hi: set[int] = set()
                    has_equal = False
                    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                        if tag == "equal":
                            has_equal = True
                        if tag in ("replace", "delete"):
                            old_hi.update(range(i1, i2))
                        if tag in ("replace", "insert"):
                            new_hi.update(range(j1, j2))
                    if not has_equal:
                        old_hi.clear()
                        new_hi.clear()
                    rem_gutter = layout[idx + offset][0]
                    target.append("\n")
                    _emit_prefix("removed")
                    if rem_gutter:
                        target.append(rem_gutter, style=lineno_style)
                    _append_word_diff_line(
                        target,
                        prefix="-",
                        tokens=old_toks,
                        emphasized_ranges=old_hi,
                        base_style=removed_base,
                        emph_style=removed_emph,
                    )
                    paired_added_tokens.append((new_toks, new_hi))
                for offset, (new_toks, new_hi) in enumerate(paired_added_tokens):
                    add_gutter = layout[add_start + offset][0]
                    target.append("\n")
                    _emit_prefix("added")
                    if add_gutter:
                        target.append(add_gutter, style=lineno_style)
                    _append_word_diff_line(
                        target,
                        prefix="+",
                        tokens=new_toks,
                        emphasized_ranges=new_hi,
                        base_style=added_base,
                        emph_style=added_emph,
                    )
                idx = add_end
                continue

        target.append("\n")
        _emit_prefix(kind)
        if gutter:
            target.append(gutter, style=lineno_style)
        clean = escape_terminal_controls(line)
        if kind == "added":
            target.append(clean, style=added_base)
        elif kind == "removed":
            target.append(clean, style=removed_base)
        elif kind == "hunk":
            target.append(clean, style=hunk_style)
        else:
            target.append(clean, style=context_style)
        idx += 1


def _render_diff_body(body: ToolBody | None, width: int, styles: Styles) -> list[str] | None:
    """Single-file edit semantics as a distinct diff card, or None without complete shape.

    Shape dispatch only (path/diff/additions/deletions with strict types): no
    tool-name guessing, no plugin imports. Visual styling highlights +/- counts,
    omits redundant ---/+++ file headers already named on the card header, and
    anchors each row with a thin guide/change rail so diffs read cleanly apart
    from the tool invocation header above them.
    """
    if body is None:
        return None
    payload = body.as_payload()
    path = payload.get("path")
    diff_text = payload.get("diff")
    additions = payload.get("additions")
    deletions = payload.get("deletions")
    if not isinstance(path, str) or not path:
        return None
    if not isinstance(diff_text, str) or not diff_text:
        return None
    if type(additions) is not int or additions < 0:
        return None
    if type(deletions) is not int or deletions < 0:
        return None

    clean_path = escape_terminal_controls(path)
    rail_glyph = styles.symbol("rail") or "▎"
    rule_glyph = styles.symbol("divider") or "─"
    surface_bg = styles.surface_bg("panel")

    card = Text()
    card.append(f"{rail_glyph} ", style=styles.style("accent", background=surface_bg, bold=True))
    card.append("Diff: ", style=styles.style("accent", background=surface_bg, bold=True))
    card.append(clean_path, style=styles.style("text", background=surface_bg, bold=True))
    card.append(" (", style=styles.style("dim", background=surface_bg))
    card.append(f"+{additions}", style=styles.style("diff_added", background=surface_bg, bold=True))
    card.append(" ", style=styles.style("dim", background=surface_bg))
    card.append(f"-{deletions}", style=styles.style("diff_removed", background=surface_bg, bold=True))
    card.append(")", style=styles.style("dim", background=surface_bg))
    rule_room = max(0, width - visible_width(card.plain) - 2)
    if rule_room >= 3:
        card.append(f"  {rule_glyph * rule_room}", style=styles.style("border", dim=True))

    filtered_lines = [line for line in diff_text.splitlines() if not line.startswith(("--- ", "+++ "))]
    _append_unified_diff(
        card,
        filtered_lines,
        styles=styles,
        context_style=styles.style("diff_context"),
        gutter_prefix=True,
    )
    return render_lines(card, width, theme=styles.rich_theme(), color_system=styles.color_system)


def _format_duration_ms(ms: int) -> str:
    if ms < 1000:
        return f"{ms}ms"
    if ms < 60_000:
        return f"{ms / 1000:.1f}s"
    secs = ms // 1000
    mins, rem = divmod(secs, 60)
    return f"{mins}m{rem:02d}s"


def _format_byte_size(num: int) -> str:
    if num < 1024:
        return f"{num} B"
    if num < 1024 * 1024:
        return f"{num / 1024:.1f} KiB"
    return f"{num / (1024 * 1024):.1f} MiB"


def _artifact_bytes(raw: object) -> int | None:
    if not isinstance(raw, Mapping):
        return None
    size = raw.get("bytes")
    return size if type(size) is int and size >= 0 else None


def _render_shell_execution_badge(payload: Mapping[str, object], width: int, styles: Styles, *, interrupted: bool) -> list[str]:
    rail_glyph = styles.symbol("rail") or "▎"
    exit_code = payload.get("exit_code")
    timed_out = payload.get("timed_out") is True
    cancelled = payload.get("cancelled") is True
    duration_ms = payload.get("duration_ms")

    if interrupted or cancelled:
        badge_text, badge_style = "interrupted", styles.style("dim")
    elif timed_out:
        badge_text, badge_style = "timed out", styles.style("error", bold=True)
    elif exit_code == 0:
        badge_text, badge_style = "exit 0", styles.style("success", bold=True)
    elif type(exit_code) is int:
        badge_text, badge_style = f"exit {exit_code}", styles.style("error", bold=True)
    else:
        badge_text, badge_style = "failed", styles.style("error", bold=True)

    meta_parts: list[str] = []
    if type(duration_ms) is int and duration_ms >= 0:
        meta_parts.append(_format_duration_ms(duration_ms))
    stdout_bytes = _artifact_bytes(payload.get("stdout"))
    stderr_bytes = _artifact_bytes(payload.get("stderr"))
    stream_bits: list[str] = []
    if stdout_bytes is not None and stdout_bytes > 0:
        stream_bits.append(f"stdout {_format_byte_size(stdout_bytes)}")
    if stderr_bytes is not None and stderr_bytes > 0:
        stream_bits.append(f"stderr {_format_byte_size(stderr_bytes)}")
    if stream_bits:
        meta_parts.extend(stream_bits)
    elif stdout_bytes == 0 and stderr_bytes == 0:
        meta_parts.append("empty")
    if payload.get("output_limit_exceeded") is True:
        meta_parts.append("truncated")

    row = Text()
    row.append(f"{rail_glyph} ", style=styles.style("accent" if exit_code == 0 and not interrupted else "dim"))
    row.append(badge_text, style=badge_style)
    if meta_parts:
        row.append(" · " + " · ".join(meta_parts), style=styles.style("dim"))
    return render_lines(row, width, theme=styles.rich_theme(), color_system=styles.color_system)


def _render_eval_execution_card(
    payload: Mapping[str, object],
    body_text: str,
    width: int,
    styles: Styles,
    *,
    failed: bool,
    interrupted: bool,
) -> list[str]:
    rail_glyph = styles.symbol("rail") or "▎"
    ns = str(payload.get("namespace_key") or "default")
    tool_calls = payload.get("tool_calls")
    duration_ms = payload.get("duration_ms")

    header = Text()
    header.append(f"{rail_glyph} ", style=styles.style("accent"))
    header.append(f"ns={escape_terminal_controls(ns)}", style=styles.style("text", bold=True))
    if type(tool_calls) is int and tool_calls > 0:
        noun = "tool" if tool_calls == 1 else "tools"
        header.append(f" · {tool_calls} {noun}", style=styles.style("dim"))
    if type(duration_ms) is int and duration_ms >= 0:
        header.append(f" · {_format_duration_ms(duration_ms)}", style=styles.style("dim"))
    if interrupted:
        header.append(" · interrupted", style=styles.style("dim"))
    elif failed or payload.get("status") == "error":
        header.append(" · error", style=styles.style("error", bold=True))
    else:
        header.append(" · ok", style=styles.style("success", bold=True))

    rows = render_lines(header, width, theme=styles.rich_theme(), color_system=styles.color_system)
    trimmed = body_text.strip()
    if trimmed and trimmed not in ("Python cell completed successfully.", "Python cell failed.") and not failed:
        panel_bg = styles.surface_bg("panel")
        clean_lines = escape_terminal_controls(trimmed, preserve_newlines=True, preserve_tabs=True).splitlines()
        block = Text()
        for idx, line in enumerate(clean_lines):
            if idx:
                block.append("\n")
            block.append("│ ", style=styles.style("border", dim=True, background=panel_bg))
            block.append(line, style=styles.style("dim", background=panel_bg))
        rows.extend(render_lines(block, width, theme=styles.rich_theme(), color_system=styles.color_system))
    return rows


def _render_execution_body(
    body: ToolBody | None,
    *,
    body_text: str,
    width: int,
    styles: Styles,
    failed: bool,
    interrupted: bool,
) -> tuple[bool, list[str]]:
    """Render compact status badges for shell process and eval result body shapes."""
    if body is None:
        return False, []
    payload = body.as_payload()
    if (
        isinstance(payload.get("command"), str)
        and "exit_code" in payload
        and "stdout" in payload
        and "stderr" in payload
        and payload.get("backgrounded") is not True
    ):
        return True, _render_shell_execution_badge(payload, width, styles, interrupted=interrupted)
    if isinstance(payload.get("namespace_key"), str) and type(payload.get("tool_calls")) is int:
        return True, _render_eval_execution_card(payload, body_text, width, styles, failed=failed, interrupted=interrupted)
    return False, []


def render_tool_result(
    result: ToolResult,
    width: int,
    styles: Styles | None = None,
    *,
    interrupted: bool = False,
) -> list[str]:
    """Preserve selected inline output; explicit empty ``presentation`` stays quiet on success."""
    resolved = _styles_arg(styles)
    failed = interrupted or isinstance(result, ToolFailure)
    rows: list[str] = []
    output = result.output
    bodies: list[str] = []
    suffix = ""
    artifact_available = result.result_reference is not None
    quiet_success = not failed and not isinstance(output, CompositeOutput) and output.presentation == ""
    if isinstance(output, TextOutput):
        bodies.append(output.presentation if output.presentation is not None else output.text)
    elif isinstance(output, AttachmentOutput):
        if not quiet_success:
            bodies.append(f"[{output.mime}]")
    elif isinstance(output, EmptyOutput):
        bodies.append(output.presentation or "")
    elif isinstance(output, CompositeOutput):
        for part in output.parts:
            bodies.append(_content_part_text(part))
            artifact_available = artifact_available or _content_part_has_reference(part)
    else:
        raise ValueError(f"unsupported tool output: {type(output).__name__}")
    if quiet_success:
        diff_rows = _render_diff_body(result.body, width, resolved)
        return diff_rows or []
    bounds = output.bounds
    flags = [name for name, value in (("truncated", bounds.truncated), ("partial", bounds.partial)) if value]
    artifact_available = artifact_available or bounds.reference is not None
    note = ", ".join([*flags, bounds.source] if bounds.source else flags)
    if note:
        suffix = f"[{note}]"
    body = "\n\n".join(block for block in bodies if block)
    exec_handled, exec_rows = _render_execution_body(
        result.body,
        body_text=body,
        width=width,
        styles=resolved,
        failed=failed,
        interrupted=interrupted,
    )
    if exec_handled:
        rows.extend(exec_rows)
    if failed:
        if body and isinstance(output, CompositeOutput):
            rows.extend(
                render_lines(
                    Text(escape_terminal_controls(body, preserve_newlines=True, preserve_tabs=True), style=resolved.style("dim")),
                    width,
                    theme=resolved.rich_theme(),
                    color_system=resolved.color_system,
                )
            )
        if isinstance(result, ToolFailure):
            error = result.error
        else:
            error = "interrupted"
        label = "Interrupted" if interrupted else "Error"
        detail = escape_terminal_controls(str(error or body or "interrupted"), preserve_newlines=True)
        rows.extend(
            render_lines(
                Text(f"{label}: {detail}", style=resolved.style("dim" if interrupted else "error")),
                width,
                theme=resolved.rich_theme(),
                color_system=resolved.color_system,
            )
        )
    elif body and not exec_handled:
        panel_bg = resolved.surface_bg("panel")
        preview = render_lines(
            Text(escape_terminal_controls(body, preserve_newlines=True, preserve_tabs=True), style=resolved.style("dim", background=panel_bg)),
            width,
            theme=resolved.rich_theme(),
            color_system=resolved.color_system,
        )
        rows.extend(preview)
    if not failed:
        diff_rows = _render_diff_body(result.body, width, resolved)
        if diff_rows:
            rows.extend(diff_rows)
    if artifact_available:
        rows.append(resolved.fg("dim", "Artifacts: Ctrl+O · original sources and structured result are separate"))
    if suffix:
        rows.append(resolved.fg("dim", suffix))
    return rows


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


def render_fields(data: FieldsViewData, width: int, styles: Styles | None = None) -> list[str]:
    resolved = _styles_arg(styles)
    fg, bg, tone_slot = resolve_component(data.style)
    table = Table(show_header=False, box=None, padding=(0, 2), expand=False)
    table.add_column("Key", style=resolved.style(tone_slot or "link", color=fg, background=bg, bold=True), no_wrap=True)
    table.add_column("Value", style=resolved.style(tone_slot or "text", color=fg, background=bg), overflow="fold")
    for row in data.rows:
        table.add_row(
            Text(escape_terminal_controls(row.label)),
            Text(escape_terminal_controls(row.value)),
        )
    return render_lines(table, width, theme=resolved.rich_theme(), color_system=resolved.color_system)


def render_diff(data: DiffViewData, width: int, styles: Styles | None = None) -> list[str]:
    resolved = _styles_arg(styles)
    fg, bg, tone_slot = resolve_component(data.style)
    diff_lines = list(
        difflib.unified_diff(
            data.before.splitlines(),
            data.after.splitlines(),
            fromfile=f"a/{data.path or 'before'}",
            tofile=f"b/{data.path or 'after'}",
            lineterm="",
        )
    )
    diff_text = Text()
    heading = f"Diff: {escape_terminal_controls(str(data.path))}" if data.path else "Diff"
    diff_text.append(heading, style=resolved.style(tone_slot or "title", color=fg, background=bg, bold=True))
    _append_unified_diff(
        diff_text,
        diff_lines,
        styles=resolved,
        context_style=resolved.style(tone_slot or "diff_context", color=fg, background=bg),
    )
    return render_lines(diff_text, width, theme=resolved.rich_theme(), color_system=resolved.color_system)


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


def render_table(data: TableViewData, width: int, styles: Styles | None = None) -> list[str]:
    resolved = _styles_arg(styles)
    fg, bg, tone_slot = resolve_component(data.style)
    fitted = fit_table_column_widths(data.columns, data.rows, max_width=width)
    table = Table(show_header=True, box=None, padding=(0, 2), expand=False)
    for idx, column in enumerate(data.columns):
        col_width = fitted[idx] if fitted is not None and idx < len(fitted) else None
        table.add_column(
            Text(escape_terminal_controls(column)),
            style=resolved.style(tone_slot or "link", color=fg, background=bg, bold=True),
            max_width=col_width,
            overflow="fold",
        )
    value_style = resolved.style(tone_slot or "text", color=fg, background=bg)
    for row in data.rows:
        table.add_row(*[Text(escape_terminal_controls(cell), style=value_style) for cell in row])
    rows = render_lines(table, width, theme=resolved.rich_theme(), color_system=resolved.color_system)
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
