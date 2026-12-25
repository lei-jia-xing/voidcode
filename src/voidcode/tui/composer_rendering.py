"""Composer frame and input-row rendering for every configured style profile."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

from .composer_text import _display_width, _wrap_display_line
from .formatting import pad_visible_row
from .term import clamp_row, crop_row_right, escape_terminal_controls, visible_width

if TYPE_CHECKING:
    from .composer import Composer


@dataclass(frozen=True, slots=True)
class _ComposerFrame:
    top_rule: bool = False
    bottom_rule: bool = False
    sides: bool = False
    sidebar: bool = False
    rail: bool = False
    status_dock: Literal["top", "bottom", "band"] = "top"


_FRAMES: Final = {
    "box": _ComposerFrame(top_rule=True, bottom_rule=True, sides=True),
    "band": _ComposerFrame(status_dock="band"),
    "claude": _ComposerFrame(top_rule=True, bottom_rule=True),
    "pi": _ComposerFrame(bottom_rule=True, status_dock="bottom"),
    "borderless": _ComposerFrame(),
    "rule": _ComposerFrame(top_rule=True),
    "field": _ComposerFrame(sidebar=True),
    "rail": _ComposerFrame(rail=True, status_dock="bottom"),
}


class ComposerRendering:
    """Status dock, frame rules, wrapped input rows, and popup rows."""

    def _prompt_gutter(self: Composer) -> str:
        frame = _FRAMES[self._style]
        parts: list[str] = []
        if self.input_label:
            parts.append(self._styles.fg(self.input_label_slot, f"{self.input_label} "))
        if self._gutter == "prompt":
            slot = "accent" if (frame.rail or not frame.sides) else "border"
            parts.append(self._styles.fg(slot, f"{self._styles.symbol('nav.cursor')} "))
        return "".join(parts)

    def _empty_content(self: Composer, layout_width: int) -> str:
        return clamp_row(self._styles.fg("dim", self._placeholder), layout_width) if self._placeholder else ""

    def _input_row(self: Composer, gutter: str, content: str, layout_width: int, width: int) -> str:
        frame = _FRAMES[self._style]
        vertical = self._styles.symbol("boxRound.vertical")
        rail_glyph = self._styles.symbol("rail") or vertical
        content = pad_visible_row(content, layout_width)
        parts = []
        if frame.sides or frame.sidebar:
            parts.append(self._styles.fg("border", vertical))
        elif frame.rail:
            parts.append(self._styles.fg("accent", rail_glyph) + " ")
        if gutter:
            parts.append(gutter)
        if frame.sidebar:
            parts.append(self._styles.fg("border", vertical))
        parts.append(content)
        if frame.sides:
            parts.append(self._styles.fg("border", vertical))
        return clamp_row("".join(parts), width)

    def _horizontal_rule(self: Composer, *, corners: bool = False, overlay: str = "") -> str:
        horizontal = self._styles.symbol("boxRound.horizontal")
        top_left = self._styles.symbol("boxRound.topLeft")
        top_right = self._styles.symbol("boxRound.topRight")
        inner_width = max(0, self._width - 2 if corners else self._width)
        inner = horizontal * inner_width
        if overlay and visible_width(overlay) + 2 <= inner_width:
            inner = f" {overlay} " + inner[visible_width(overlay) + 2 :]
        line = f"{top_left}{inner}{top_right}" if corners and self._width >= 2 else inner
        slot = "border_active" if overlay else "border"
        return clamp_row(self._styles.fg(slot, line), self._width)

    def _status_row(self: Composer, status: str) -> str | None:
        if not status:
            return None
        frame = _FRAMES[self._style]
        width = self.status_width()
        vertical = self._styles.symbol("boxRound.vertical")
        rail_glyph = self._styles.symbol("rail") or vertical
        row = clamp_row(status, width)
        if frame.status_dock == "band":
            row = pad_visible_row(row, width)
            row = self._styles.fg("border", vertical) + self._styles.fg("dim", row) + self._styles.fg("border", vertical)
            return clamp_row(row, self._width)
        if frame.sides:
            row = pad_visible_row(row, width)
            row = self._styles.fg("border", vertical) + row + self._styles.fg("border", vertical)
        elif frame.rail:
            row = self._styles.fg("accent", rail_glyph) + " " + self._styles.fg("dim", row)
        elif frame.sidebar:
            row = self._styles.fg("border", vertical) + row
        return clamp_row(row, self._width)

    def _style_rows(self: Composer, rows: list[str], status: str, border_status: str = "") -> list[str]:
        frame = _FRAMES[self._style]
        status_row = self._status_row(status)
        padded = self._padding == "normal"
        vertical = self._styles.symbol("boxRound.vertical")
        rail_glyph = self._styles.symbol("rail") or vertical
        if frame.sides:
            padding_row = self._styles.fg("border", vertical + " " * max(0, self._width - 2) + vertical)
        elif frame.rail:
            padding_row = self._styles.fg("accent", rail_glyph)
        else:
            padding_row = ""
        output: list[str] = []
        if frame.top_rule:
            output.append(self._horizontal_rule(corners=frame.sides, overlay=border_status))
        if padded:
            output.append(padding_row)
        if frame.status_dock == "band":
            output.append(status_row if status_row is not None else self._horizontal_rule())
        elif status_row is not None and frame.status_dock != "bottom":
            output.append(status_row)
        input_start = len(output)
        output.extend(rows)
        if status_row is not None and frame.status_dock == "bottom":
            output.append(status_row)
        if padded:
            output.append(padding_row)
        if frame.bottom_rule:
            output.append(
                clamp_row(
                    self._styles.fg(
                        "border",
                        self._styles.symbol("boxRound.bottomLeft")
                        + self._styles.symbol("boxRound.horizontal") * max(0, self._width - 2)
                        + self._styles.symbol("boxRound.bottomRight"),
                    ),
                    self._width,
                )
                if frame.sides
                else self._horizontal_rule()
            )
        if self._cursor_position is not None:
            row, column = self._cursor_position
            inset = int(frame.sides or frame.sidebar) + int(frame.sidebar) + int(frame.rail) * 2
            self._cursor_position = row + input_start, min(self._width - 1, column + inset)
        return [clamp_row(row, self._width) for row in output]

    def _input_rows(self: Composer, status: str, border_status: str = "") -> list[str]:
        frame = _FRAMES[self._style]
        inset = int(frame.sides) * 2 + int(frame.sidebar) * 2 + int(frame.rail) * 2
        width = max(1, self._width - inset)
        gutter = self._prompt_gutter()
        gutter_width = min(visible_width(gutter), max(0, width - 2))
        if gutter_width <= 0:
            first_gutter = continuation = ""
        else:
            first_gutter = clamp_row(gutter, gutter_width)
            continuation = " " * gutter_width
        layout_width = max(1, width - gutter_width)

        if self._text == "":
            self._cursor_position = (0, gutter_width)
            row = self._input_row(first_gutter, self._empty_content(layout_width), layout_width, self._width)
            return self._style_rows([row], status, border_status)

        display_text, display_cursor = self._display_text_and_cursor()
        lines = display_text.split("\n")
        offsets: list[int] = []
        position = 0
        for line in lines:
            offsets.append(position)
            position += len(line) + 1

        line_index = display_text.count("\n", 0, display_cursor)
        local = display_cursor - offsets[line_index]
        cell = _display_width(lines[line_index][:local])

        wrapped = [_wrap_display_line(line, layout_width) for line in lines]
        _current_rows, current_starts = wrapped[line_index]
        cursor_row = bisect_right(current_starts, cell) - 1
        cursor_cell = cell - current_starts[cursor_row]
        flat = [(line, row) for line, (segment, _starts) in enumerate(wrapped) for row in range(len(segment))]
        cursor_flat = sum(len(segment) for segment, _starts in wrapped[:line_index]) + cursor_row
        visible_height = max(1, self._max_height)
        total = len(flat)
        if total <= visible_height:
            self._scroll = 0
        else:
            if cursor_flat < self._scroll:
                self._scroll = cursor_flat
            elif cursor_flat >= self._scroll + visible_height:
                self._scroll = cursor_flat - visible_height + 1
            self._scroll = max(0, min(self._scroll, total - visible_height))

        rows: list[str] = []
        for visible_index, (li, ri) in enumerate(flat[self._scroll : self._scroll + visible_height]):
            text = wrapped[li][0][ri]
            gutter_text = first_gutter if visible_index == 0 else continuation
            rows.append(self._input_row(gutter_text, text, layout_width, self._width))
        visible_cursor = cursor_flat - self._scroll
        self._cursor_position = (visible_cursor, min(width - 1, gutter_width + cursor_cell)) if 0 <= visible_cursor < len(rows) else None
        return self._style_rows(rows, status, border_status)

    def render(self: Composer, status: str = "", *, border_status: str = "") -> Sequence[str]:
        """Compose one actual status dock, frame, visible input rows, and cursor."""
        return self._input_rows(status, border_status)

    def completion_rows(self: Composer, *, max_rows: int = 6) -> Sequence[str]:
        """Aligned borderless popup rows above the composer (chrome only, never committed)."""
        notice = escape_terminal_controls(self.completion_notice).strip()
        if not self._completion:
            return [clamp_row(self._styles.fg("dim", notice), self._width)] if notice and max_rows > 0 else []
        preview_text = escape_terminal_controls(self.completion_preview).strip()
        show_notice = bool(notice) and max_rows >= 2
        show_preview = bool(preview_text) and max_rows >= 2 + show_notice
        candidate_limit = max(1, max_rows - show_notice - show_preview)
        rows: list[str] = []
        start = max(0, self._completion_index - candidate_limit + 1)
        end = min(len(self._completion), start + candidate_limit)
        visible = self._completion[start:end]
        rail_glyph = self._styles.symbol("rail") or "▎"
        cursor_glyph = self._styles.symbol("nav.cursor") or "❯"
        label_width = self._width - max(4, visible_width(rail_glyph) + visible_width(cursor_glyph) + 2)
        labels: list[str] = []
        for candidate in visible:
            label = escape_terminal_controls(candidate + (" ›" if candidate in self.completion_groups else ""))
            if candidate in self.completion_path_candidates and 0 < label_width < visible_width(label):
                # Long common directory prefixes must not hide the basename.
                # Only the presentation changes; acceptance keeps the raw key.
                label = "…" + crop_row_right(label, label_width - 1)
            labels.append(label)
        col_width = min(max(12, self._width // 2), max((visible_width(label) for label in labels), default=12))
        use_bg = self._styles.surfaces == "tinted"
        for offset, candidate in enumerate(visible):
            index = start + offset
            label = labels[offset]
            description = escape_terminal_controls(self.completion_descriptions.get(candidate, ""))
            gap = " " * max(2, col_width - visible_width(label) + 2) if description and self._width >= 36 else ("  " if description else "")
            if index == self._completion_index:
                prefix = self._styles.fg("accent", rail_glyph) + " " + self._styles.render("accent", cursor_glyph, bold=True) + " "
                if use_bg:
                    body = self._styles.render("selection", f"{label}{gap}{description}" if description else label, bold=True)
                else:
                    body = self._styles.render("accent", label, bold=True) + (self._styles.fg("muted", gap + description) if description else "")
                rows.append(prefix + body)
            else:
                prefix = "    "
                body = self._styles.fg("text", label) + (self._styles.fg("dim", gap + description) if description else "")
                rows.append(prefix + body)
        if show_notice:
            rows.append(self._styles.fg("dim", notice))
        if show_preview:
            rows.append(self._styles.fg("dim", "  " + preview_text))
        return [clamp_row(row, self._width) for row in rows]
