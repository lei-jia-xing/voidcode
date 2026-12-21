"""Unified diff rendering helpers and card presentation for the TUI."""

from __future__ import annotations

import difflib
import re
from collections.abc import Mapping, Sequence

from rich.style import Style
from rich.text import Text

from voidcode.sdk.tools import ToolBody
from voidcode.sdk.views import DiffViewData

from .styles import Styles
from .term import escape_terminal_controls, render_lines, visible_width

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
#: Bound the gutter for hostile hunk headers: valid diffs never need more.
_MAX_DIFF_LINE_DIGITS = 5
_WORD_TOKENS_RE = re.compile(r"\S+|\s+")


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


def _render_single_diff_card(payload: Mapping[str, object], width: int, styles: Styles) -> list[str] | None:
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


def _render_diff_body(body: ToolBody | None, width: int, styles: Styles) -> list[str] | None:
    """Single- or multi-file edit semantics as diff cards, or None without complete shape.

    Shape dispatch only (path/diff/additions/deletions or files[] entries with the
    same shape): no tool-name guessing, no plugin imports.
    """
    if body is None:
        return None
    payload = body.as_payload()
    single = _render_single_diff_card(payload, width, styles)
    if single is not None:
        return single
    files = payload.get("files")
    if not isinstance(files, (list, tuple)) or not files:
        return None
    rows: list[str] = []
    for entry in files:
        if not isinstance(entry, Mapping):
            continue
        card = _render_single_diff_card(entry, width, styles)
        if card is not None:
            rows.extend(card)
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
    _append_unified_diff(
        diff_text,
        diff_lines,
        styles=resolved,
        context_style=resolved.style(tone_slot or "diff_context", color=fg, background=bg),
    )
    return render_lines(diff_text, width, theme=resolved.rich_theme(), color_system=resolved.color_system)
