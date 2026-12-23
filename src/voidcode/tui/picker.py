"""Shared fuzzy matching and Telescope/M-x command palette overlay."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from rich import box as rich_box
from rich.text import Text

from voidcode.sdk._text import fuzzy_rank
from voidcode.sdk.commands import CommandDescriptor

from .keys import Key
from .styles import Styles
from .term import clamp_row, escape_terminal_controls, grapheme_spans, visible_width
from .view_outcomes import OverlayCancelled, PaletteActionSelected

__all__ = [
    "InteractivePalette",
    "PaletteEntry",
    "fuzzy_filter",
    "fuzzy_score",
]

_WORD_SEPARATORS = frozenset(" _-./:")
_PAGE_STEP = 6
_CATEGORY_BADGES: dict[Literal["control", "command", "view"], str] = {
    "control": "[ui]",
    "command": "[cmd]",
    "view": "[view]",
}


def _truncate_with_ellipsis(line: str, limit: int) -> str:
    """Truncate ``line`` to ``limit`` cells with trailing ``…``, preferring separator breaks."""
    if limit <= 0:
        return ""
    if visible_width(line) <= limit:
        return line
    if limit == 1:
        return "…"
    clipped = clamp_row(line, limit - 1)
    cut = max(clipped.rfind(" "), clipped.rfind("|"))
    if cut > len(clipped) // 2:
        clipped = clipped[:cut]
    return clipped.rstrip() + "…"


def _score_field(needle: str, haystack: str) -> int | None:
    """Return a lower-is-better rank for ``needle`` inside ``haystack``, or None on miss."""
    if not needle:
        return 0
    if not haystack:
        return None
    if haystack == needle:
        return 0
    if haystack.startswith(needle):
        return 10 + (len(haystack) - len(needle))
    idx = haystack.find(needle)
    if idx != -1:
        boundary_bonus = 0 if idx > 0 and haystack[idx - 1] in _WORD_SEPARATORS else 20
        return 40 + boundary_bonus + idx
    rank = fuzzy_rank(haystack, needle)
    if rank is None:
        return None
    first, gaps, _ = rank
    return 200 + first + gaps * 3


def fuzzy_score(needle: str, *fields: str) -> int | None:
    """Best fuzzy score across multiple searchable fields (Unicode casefolded)."""
    tokens = needle.casefold().split()
    if not tokens:
        return 0
    folded = [field.casefold() for field in fields if field]
    if not folded:
        return None
    total = 0
    for token in tokens:
        best: int | None = None
        for field_idx, text in enumerate(folded):
            score = _score_field(token, text)
            if score is None:
                continue
            weighted = score + field_idx * 15
            if best is None or weighted < best:
                best = weighted
        if best is None:
            return None
        total += best
    return total


def fuzzy_filter[T](items: Sequence[T], needle: str, key: Callable[[T], Sequence[str]]) -> tuple[T, ...]:
    """Filter and rank ``items`` by fuzzy score, preserving original order on ties."""
    if not needle.strip():
        return tuple(items)
    scored: list[tuple[int, int, T]] = []
    for index, item in enumerate(items):
        score = fuzzy_score(needle, *key(item))
        if score is not None:
            scored.append((score, index, item))
    scored.sort(key=lambda pair: (pair[0], pair[1]))
    return tuple(item for _, _, item in scored)


@dataclass(frozen=True, slots=True)
class PaletteEntry:
    """One searchable action inside the Telescope / M-x command palette."""

    id: str
    label: str
    detail: str
    category: Literal["control", "command", "view"]
    shortcut: str | None = None
    preview: str = ""
    command: CommandDescriptor | None = None
    control_name: str | None = None
    view_target: str | None = None


class InteractivePalette:
    """Telescope / Emacs M-x fuzzy command palette with live action preview."""

    def __init__(self, entries: Sequence[PaletteEntry], *, revision_id: str = "", title: str = "Command Palette") -> None:
        self.title = title
        self.revision_id = revision_id
        self.entries = tuple(entries)
        self.filter = ""
        self.selected_index = 0

    @property
    def filtered_entries(self) -> tuple[PaletteEntry, ...]:
        return fuzzy_filter(
            self.entries,
            self.filter,
            lambda item: (item.label, item.id, item.detail, item.shortcut or ""),
        )

    @property
    def selected_entry(self) -> PaletteEntry | None:
        filtered = self.filtered_entries
        if filtered and 0 <= self.selected_index < len(filtered):
            return filtered[self.selected_index]
        return None

    def _clamp_selection(self) -> None:
        filtered = self.filtered_entries
        if not filtered:
            self.selected_index = 0
        else:
            self.selected_index = min(max(0, self.selected_index), len(filtered) - 1)

    def _restore_selection(self, entry_id: str | None) -> None:
        if entry_id is not None:
            for idx, entry in enumerate(self.filtered_entries):
                if entry.id == entry_id:
                    self.selected_index = idx
                    return
        self.selected_index = 0
        self._clamp_selection()

    def handle_key(self, key: Key) -> OverlayCancelled | PaletteActionSelected | None:
        from .view_overlays import move_list_index

        if key.name == "esc":
            if self.filter:
                self.filter = ""
                self.selected_index = 0
                return None
            return OverlayCancelled()
        filtered = self.filtered_entries
        moved = move_list_index(key.name, self.selected_index, len(filtered), page_step=_PAGE_STEP, allow_jk=not self.filter)
        if moved is not None:
            self.selected_index = moved
            return None
        if key.name == "ctrl+u":
            if self.filter:
                self.filter = ""
                self.selected_index = 0
            return None
        if key.name == "backspace":
            if self.filter:
                prev_id = self.selected_entry.id if self.selected_entry is not None else None
                spans = grapheme_spans(self.filter)
                self.filter = self.filter[: spans[-1][0]] if spans else ""
                self._restore_selection(prev_id)
            return None
        if key.name == "enter":
            selected = self.selected_entry
            if selected is None:
                return None
            return PaletteActionSelected(
                entry_id=selected.id,
                category=selected.category,
                command=selected.command,
                control_name=selected.control_name,
                view_target=selected.view_target,
                revision_id=self.revision_id,
            )
        if key.text and not key.name.startswith("ctrl+") and not key.name.startswith("alt+"):
            prev_id = self.selected_entry.id if self.selected_entry is not None else None
            self.filter += key.text
            self._restore_selection(prev_id)
            return None
        return None

    def render_rows(
        self,
        width: int,
        styles: Styles | None = None,
        *,
        max_rows: int = 22,
        panel_box: rich_box.Box | None = None,
    ) -> list[str]:
        from .view_overlays import frame_overlay_panel

        resolved = styles if styles is not None else Styles()
        filtered = self.filtered_entries
        self._clamp_selection()
        inner = max(10, width - 4)

        selected = self.selected_entry
        preview_lines: list[str] = []
        if selected is not None and selected.preview and max_rows >= 12:
            raw_preview = escape_terminal_controls(selected.preview, preserve_newlines=True).splitlines()
            preview_lines = [_truncate_with_ellipsis(line, max(4, inner - 2)) for line in raw_preview[:4]]

        preview_budget = (len(preview_lines) + 1) if preview_lines else 0
        # Reserve borders (2) + filter bar (1) + footer hint (1) + optional preview
        list_budget = max(3, max_rows - 4 - preview_budget)
        visible = list_budget if len(filtered) <= list_budget else max(1, list_budget - 2)
        start = max(0, min(self.selected_index, max(0, len(filtered) - visible)))
        end = min(len(filtered), start + visible)

        body = Text()
        prompt = escape_terminal_controls(self.filter) if self.filter else ""
        body.append("> ", style=resolved.style("accent", bold=True))
        if prompt:
            body.append(prompt, style=resolved.style("text", bold=True))
        else:
            body.append("Type to fuzzy-search commands, controls, and views…", style=resolved.style("dim"))
        body.append(f"  ({len(filtered)}/{len(self.entries)})\n", style=resolved.style("dim"))

        if start > 0:
            body.append(f"  ↑ {start} more\n", style=resolved.style("dim"))
        cursor_glyph = resolved.symbol("nav.cursor") or ">"
        for idx in range(start, end):
            entry = filtered[idx]
            is_sel = idx == self.selected_index
            gutter = f" {cursor_glyph} " if is_sel else "   "
            badge = f"{_CATEGORY_BADGES[entry.category]} "
            chord_text = f"  {entry.shortcut}" if entry.shortcut else ""
            label_clean = escape_terminal_controls(entry.label)
            detail_clean = f"  {escape_terminal_controls(entry.detail)}" if entry.detail else ""

            used = visible_width(gutter) + visible_width(badge) + visible_width(chord_text)
            room = max(4, inner - used)
            combined = label_clean + detail_clean
            if visible_width(combined) > room:
                label_fit = clamp_row(label_clean, room)
                rem = max(0, room - visible_width(label_fit))
                detail_fit = clamp_row(detail_clean, max(0, rem - 1)) + "…" if rem > 3 and detail_clean else ""
            else:
                label_fit = label_clean
                detail_fit = detail_clean

            body.append(gutter, style=resolved.style("accent" if is_sel else "dim", bold=is_sel))
            body.append(badge, style=resolved.style("info" if is_sel else "dim"))
            body.append(label_fit, style=resolved.style("selection" if is_sel else "text", bold=is_sel))
            if detail_fit:
                body.append(detail_fit, style=resolved.style("dim"))
            if chord_text:
                body.append(chord_text, style=resolved.style("key_hint"))
            body.append("\n")

        if end < len(filtered):
            body.append(f"  ↓ {len(filtered) - end} more\n", style=resolved.style("dim"))
        if not filtered:
            body.append(f"  No commands matching {escape_terminal_controls(self.filter)!r}.\n", style=resolved.style("dim"))

        if preview_lines:
            body.append("─" * min(inner, 60) + "\n", style=resolved.style("border", dim=True))
            for line in preview_lines:
                body.append(f"  {line}\n", style=resolved.style("dim"))

        body.append("↑/↓ move · Enter run · Esc clear/close", style=resolved.style("dim"))
        return frame_overlay_panel(
            body,
            title=self.title,
            width=width,
            styles=resolved,
            panel_box=panel_box,
            border_slot="border_active",
            max_rows=max_rows,
        )
