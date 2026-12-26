"""Unified diff rendering helpers and card presentation for the TUI."""

from __future__ import annotations

import difflib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from rich.style import Style
from rich.text import Text

from voidcode.sdk.tools import ToolBody
from voidcode.sdk.views import DiffViewData

from .styles import Styles
from .term import escape_terminal_controls, render_lines, visible_width
from .term_text import expand_tabs

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
#: Bound the gutter for hostile hunk headers: valid diffs never need more.
_MAX_DIFF_LINE_DIGITS = 5
_WORD_TOKENS_RE = re.compile(r"\S+|\s+")
INCOMPLETE_DIFF_NOTICE = "Some file diffs are unavailable in the recorded result."


def _styles_arg(styles: Styles | None) -> Styles:
    """The caller's styles, or a default-depth handle when none travels with the call."""
    return styles if styles is not None else Styles()


def _bounded_line_number(number: int | None, width: int) -> str:
    if number is None:
        return " " * width
    text = str(number)
    if len(text) > width:
        text = "…" + text[-(width - 1) :] if width > 1 else "…"
    return text.rjust(width)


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
        clean = expand_tabs(escape_terminal_controls("".join(tokens), preserve_tabs=True))
        target.append(prefix + clean, style=base_style)
        return
    target.append(prefix, style=base_style)
    col = 0
    for idx, token in enumerate(tokens):
        clean = escape_terminal_controls(token, preserve_tabs=True)
        expanded = expand_tabs(clean, start_col=col)
        col += visible_width(expanded)
        target.append(expanded, style=emph_style if idx in emphasized_ranges else base_style)


def _iter_unified_diff_entries(
    diff_lines: Sequence[str],
    *,
    styles: Styles,
    context_style: Style,
    gutter_prefix: bool = False,
) -> list[tuple[str, str, Text, Text, Text, Style, str | None]]:
    """Build ``(kind, gutter, prefix, cont_prefix, body, row_style, row_bg)`` per rendered diff row."""
    layout = _diff_line_layout(diff_lines)
    added_bg = styles.surface_bg("diff_added")
    removed_bg = styles.surface_bg("diff_removed")
    removed_base = styles.style("diff_removed", background=removed_bg)
    added_base = styles.style("diff_added", background=added_bg)
    removed_emph = styles.style("diff_removed", background=removed_bg, bold=True, underline=True)
    added_emph = styles.style("diff_added", background=added_bg, bold=True, underline=True)
    lineno_style = styles.style("diff_lineno")
    added_lineno_style = styles.style("diff_lineno", background=added_bg)
    removed_lineno_style = styles.style("diff_lineno", background=removed_bg)
    hunk_style = styles.style("diff_hunk")
    rail_glyph = styles.symbol("rail") or "▎"
    guide_glyph = styles.symbol("boxRound.vertical") or "│"
    guide_style = styles.style("border", dim=True)
    add_rail_style = styles.style("diff_added", background=added_bg, bold=True)
    rem_rail_style = styles.style("diff_removed", background=removed_bg, bold=True)

    def _build_prefixes(kind: str, gutter: str, *, indent_marker: bool) -> tuple[Text, Text]:
        prefix = Text()
        cont = Text()
        if gutter_prefix:
            if kind == "added":
                prefix.append(f"{rail_glyph} ", style=add_rail_style)
                cont.append(f"{rail_glyph} ", style=add_rail_style)
            elif kind == "removed":
                prefix.append(f"{rail_glyph} ", style=rem_rail_style)
                cont.append(f"{rail_glyph} ", style=rem_rail_style)
            else:
                prefix.append(f"{guide_glyph} ", style=guide_style)
                cont.append(f"{guide_glyph} ", style=guide_style)
        if gutter:
            g_style = added_lineno_style if kind == "added" else removed_lineno_style if kind == "removed" else lineno_style
            prefix.append(gutter, style=g_style)
            cont.append(" " * len(gutter), style=g_style)
        if indent_marker:
            m_style = added_base if kind == "added" else removed_base if kind == "removed" else context_style
            cont.append(" ", style=m_style)
        return prefix, cont

    entries: list[tuple[str, str, Text, Text, Text, Style, str | None]] = []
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
                    prefix, cont = _build_prefixes("removed", rem_gutter, indent_marker=True)
                    body = Text()
                    _append_word_diff_line(
                        body,
                        prefix="-",
                        tokens=old_toks,
                        emphasized_ranges=old_hi,
                        base_style=removed_base,
                        emph_style=removed_emph,
                    )
                    entries.append(("removed", rem_gutter, prefix, cont, body, removed_base, removed_bg))
                    paired_added_tokens.append((new_toks, new_hi))
                for offset, (new_toks, new_hi) in enumerate(paired_added_tokens):
                    add_gutter = layout[add_start + offset][0]
                    prefix, cont = _build_prefixes("added", add_gutter, indent_marker=True)
                    body = Text()
                    _append_word_diff_line(
                        body,
                        prefix="+",
                        tokens=new_toks,
                        emphasized_ranges=new_hi,
                        base_style=added_base,
                        emph_style=added_emph,
                    )
                    entries.append(("added", add_gutter, prefix, cont, body, added_base, added_bg))
                idx = add_end
                continue

        has_marker = kind in ("added", "removed") or (bool(gutter) and line.startswith(" "))
        prefix, cont = _build_prefixes(kind, gutter, indent_marker=has_marker)
        if kind == "added":
            row_style, row_bg = added_base, added_bg
        elif kind == "removed":
            row_style, row_bg = removed_base, removed_bg
        elif kind == "hunk":
            row_style, row_bg = hunk_style, None
        else:
            row_style, row_bg = context_style, None
        body = Text()
        if has_marker and line:
            body.append(line[0], style=row_style)
            body.append(expand_tabs(escape_terminal_controls(line[1:], preserve_tabs=True)), style=row_style)
        else:
            body.append(expand_tabs(escape_terminal_controls(line, preserve_tabs=True)), style=row_style)
        entries.append((kind, gutter, prefix, cont, body, row_style, row_bg))
        idx += 1
    return entries


def _append_unified_diff(
    target: Text,
    diff_lines: Sequence[str],
    *,
    styles: Styles,
    context_style: Style,
    gutter_prefix: bool = False,
) -> None:
    """Append hunk/line-numbered diff rows with word-level emphasis on paired changes."""
    for _kind, _gutter, prefix, _cont, body, _row_style, _row_bg in _iter_unified_diff_entries(
        diff_lines,
        styles=styles,
        context_style=context_style,
        gutter_prefix=gutter_prefix,
    ):
        target.append("\n")
        target.append_text(prefix)
        target.append_text(body)


def _render_unified_diff_rows(
    diff_lines: Sequence[str],
    width: int,
    *,
    styles: Styles,
    context_style: Style,
    gutter_prefix: bool = False,
) -> list[str]:
    """Render unified diff rows with preserved gutter indents and full-width tinting."""
    if width <= 0:
        return []
    rows: list[str] = []
    for _kind, _gutter, prefix, cont, body, row_style, row_bg in _iter_unified_diff_entries(
        diff_lines,
        styles=styles,
        context_style=context_style,
        gutter_prefix=gutter_prefix,
    ):
        prefix_w = visible_width(prefix.plain)
        if prefix_w >= width:
            combined = Text()
            combined.append_text(prefix)
            combined.append_text(body)
            rendered = render_lines(combined, width, theme=styles.rich_theme(), color_system=styles.color_system)
            rows.extend(rendered or [""])
            continue
        cont_w = visible_width(cont.plain)
        first_body_w = max(1, width - prefix_w)
        cont_body_w = max(1, width - cont_w)
        prefix_str = (
            render_lines(prefix, prefix_w, theme=styles.rich_theme(), color_system=styles.color_system, no_wrap=True)[0] if prefix_w > 0 else ""
        )
        body_lines = render_lines(body, first_body_w, theme=styles.rich_theme(), color_system=styles.color_system) if body.plain else [""]
        first_line = body_lines[0]
        if row_bg is not None:
            pad = max(0, first_body_w - visible_width(first_line))
            if pad:
                first_line = first_line + row_style.render(" " * pad, color_system=styles.color_system)
        rows.append(prefix_str + first_line)
        if len(body_lines) > 1:
            cont_str = render_lines(cont, cont_w, theme=styles.rich_theme(), color_system=styles.color_system, no_wrap=True)[0] if cont_w > 0 else ""
            # Re-wrap overflow strictly at cont_body_w when marker indent widens continuation prefix.
            if cont_body_w != first_body_w:
                tail_text = Text.from_ansi("\n".join(body_lines[1:]))
                plain_tail = tail_text.plain.replace("\n", "")
                if plain_tail:
                    rebuilt = Text.from_ansi("".join(body_lines[1:]))
                    body_tail = render_lines(rebuilt, cont_body_w, theme=styles.rich_theme(), color_system=styles.color_system)
                else:
                    body_tail = body_lines[1:]
            else:
                body_tail = body_lines[1:]
            for extra in body_tail:
                if row_bg is not None:
                    pad = max(0, cont_body_w - visible_width(extra))
                    if pad:
                        extra = extra + row_style.render(" " * pad, color_system=styles.color_system)
                rows.append(cont_str + extra)
    return rows


@dataclass(frozen=True, slots=True)
class FileDiff:
    path: str
    text: str
    additions: int
    deletions: int


def _file_diff(payload: Mapping[str, object]) -> FileDiff | None:
    path = payload.get("path")
    diff_text = payload.get("diff")
    additions = payload.get("additions")
    deletions = payload.get("deletions")
    if not isinstance(path, str) or not path:
        return None
    if not isinstance(diff_text, str):
        return None
    if type(additions) is not int or additions < 0:
        return None
    if type(deletions) is not int or deletions < 0:
        return None
    if not diff_text and (additions or deletions):
        return None
    return FileDiff(path, diff_text, additions, deletions)


def file_diff_evidence(body: ToolBody | None) -> tuple[tuple[FileDiff, ...], bool]:
    """Project shared structured diff evidence; bool reports coverage of the declared records."""
    if body is None:
        return (), False
    payload = body.as_payload()
    if (single := _file_diff(payload)) is not None and single.text:
        return (single,), True
    files = payload.get("files")
    if not isinstance(files, (list, tuple)) or not files:
        return (), False
    records = tuple(diff for entry in files if isinstance(entry, Mapping) and (diff := _file_diff(entry)) is not None)
    diffs = tuple(record for record in records if record.text)
    # Empty diff and exact zero counts is known unchanged, not missing evidence.
    # If every file is unchanged, keep the ordinary receipt summary.
    return diffs, bool(diffs) and len(records) == len(files)


def _render_single_diff_card(diff: FileDiff, width: int, styles: Styles) -> list[str]:
    path, diff_text, additions, deletions = diff.path, diff.text, diff.additions, diff.deletions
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

    rows = render_lines(card, width, theme=styles.rich_theme(), color_system=styles.color_system)
    filtered_lines = [line for line in diff_text.splitlines() if not line.startswith(("--- ", "+++ "))]
    rows.extend(
        _render_unified_diff_rows(
            filtered_lines,
            width,
            styles=styles,
            context_style=styles.style("diff_context"),
            gutter_prefix=True,
        )
    )
    return rows


def _render_diff_body(body: ToolBody | None, width: int, styles: Styles) -> list[str] | None:
    """Single- or multi-file edit semantics as diff cards, or None without complete shape.

    Shape dispatch only (path/diff/additions/deletions or files[] entries with the
    same shape): no tool-name guessing, no plugin imports.
    """
    diffs, complete = file_diff_evidence(body)
    rows: list[str] = []
    for diff in diffs:
        rows.extend(_render_single_diff_card(diff, width, styles))
    if diffs and not complete:
        rows.append(styles.fg("dim", INCOMPLETE_DIFF_NOTICE))
    return rows or None


def render_diff(data: DiffViewData, width: int, styles: Styles | None = None) -> list[str]:
    from .styles import resolve_component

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
    rows = render_lines(diff_text, width, theme=resolved.rich_theme(), color_system=resolved.color_system)
    rows.extend(
        _render_unified_diff_rows(
            diff_lines,
            width,
            styles=resolved,
            context_style=resolved.style(tone_slot or "diff_context", color=fg, background=bg),
        )
    )
    return rows
