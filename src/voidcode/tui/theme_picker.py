"""Interactive Neovim/Telescope-style live theme picker overlay."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from rich import box as rich_box
from rich.text import Text

from voidcode.sdk import ui
from voidcode.sdk.ui import ThemeBackground

from .keys import Key
from .picker import fuzzy_filter
from .styles import Styles
from .term import clamp_row, escape_terminal_controls, grapheme_spans, visible_width
from .ui_layout import render_ui_node
from .view_outcomes import ThemeCancelled, ThemePreviewChanged, ThemeSelected
from .view_overlays import frame_overlay_panel, move_list_index

__all__ = ["InteractiveThemePicker", "ThemeEntry"]

_PAGE_STEP = 6


@dataclass(frozen=True, slots=True)
class ThemeEntry:
    name: str
    background: ThemeBackground
    source: str


def _preview_card(theme_name: str, *, compact: bool = False) -> ui.UiNode:
    children: list[ui.UiNode] = [
        ui.row(
            ui.badge("running", highlight="info"),
            ui.badge("ok", highlight="success"),
            ui.badge("warn", highlight="warning"),
            ui.badge("err", highlight="error"),
        ),
        ui.progress(7, 10, label="Context", bar_width=14),
    ]
    if not compact:
        children.append(
            ui.when(
                52,
                ui.code("def theme(name: str) -> str:\n    return f'colorscheme {name}'", language="python"),
            )
        )
    children.append(ui.diff("theme = 'native'\n", f"theme = '{theme_name}'\n", path="voidcode.toml"))
    return ui.panel(
        ui.col(*children),
        title=f"Preview · {theme_name}",
        highlight="border_active",
        title_highlight="title",
    )


class InteractiveThemePicker:
    """Live-preview theme browser: arrows preview immediately, Enter saves, Esc reverts."""

    def __init__(self, entries: Sequence[ThemeEntry], *, current_theme: str) -> None:
        self.title = "Colorscheme"
        self.revision_id = ""
        self.entries = tuple(entries)
        self.initial_theme = current_theme
        self.filter = ""
        self.selected_index = 0
        for idx, entry in enumerate(self.entries):
            if entry.name == current_theme:
                self.selected_index = idx
                break

    @property
    def filtered_entries(self) -> tuple[ThemeEntry, ...]:
        return fuzzy_filter(self.entries, self.filter, lambda e: (e.name, e.background, e.source))

    @property
    def hovered_name(self) -> str | None:
        filtered = self.filtered_entries
        if filtered and 0 <= self.selected_index < len(filtered):
            return filtered[self.selected_index].name
        return None

    def _clamp_selection(self) -> None:
        filtered = self.filtered_entries
        if not filtered:
            self.selected_index = 0
        else:
            self.selected_index = min(max(0, self.selected_index), len(filtered) - 1)

    def _restore_selection(self, name: str | None) -> None:
        if name is not None:
            for idx, entry in enumerate(self.filtered_entries):
                if entry.name == name:
                    self.selected_index = idx
                    return
        self.selected_index = 0
        self._clamp_selection()

    def _preview_event(self, previous: str | None) -> ThemePreviewChanged | None:
        current = self.hovered_name
        if current is not None and current != previous:
            return ThemePreviewChanged(name=current)
        return None

    def handle_key(self, key: Key) -> ThemePreviewChanged | ThemeSelected | ThemeCancelled | None:
        previous = self.hovered_name
        if key.name == "esc":
            if self.filter:
                self.filter = ""
                self._restore_selection(previous or self.initial_theme)
                return self._preview_event(previous)
            return ThemeCancelled(restore=self.initial_theme)
        filtered = self.filtered_entries
        moved = move_list_index(key.name, self.selected_index, len(filtered), page_step=_PAGE_STEP, allow_jk=not self.filter)
        if moved is not None:
            self.selected_index = moved
            return self._preview_event(previous)
        if key.name == "ctrl+u":
            if self.filter:
                self.filter = ""
                self._restore_selection(previous or self.initial_theme)
                return self._preview_event(previous)
            return None
        if key.name == "backspace":
            if self.filter:
                spans = grapheme_spans(self.filter)
                self.filter = self.filter[: spans[-1][0]] if spans else ""
                self._restore_selection(previous)
                return self._preview_event(previous)
            return None
        if key.name == "enter":
            target = self.hovered_name
            return ThemeSelected(name=target) if target is not None else None
        if key.text and not key.name.startswith("ctrl+") and not key.name.startswith("alt+"):
            self.filter += key.text
            self._restore_selection(previous)
            return self._preview_event(previous)
        return None

    def render_rows(
        self,
        width: int,
        styles: Styles | None = None,
        *,
        max_rows: int = 22,
        panel_box: rich_box.Box | None = None,
    ) -> list[str]:
        resolved = styles if styles is not None else Styles()
        filtered = self.filtered_entries
        self._clamp_selection()
        inner = max(8, width - 4)

        preview_name = self.hovered_name or resolved.theme_name
        border_overhead = 2 if panel_box is not None else 1
        # Reserve borders/title + header + filter/hint row
        chrome = border_overhead + 2
        min_list_rows = min(3, max(1, max_rows - chrome))
        preview_budget = max_rows - chrome - min_list_rows
        preview_rows: list[str] = []
        if preview_budget > 0:
            full_preview = render_ui_node(_preview_card(preview_name), inner, resolved, panel_box=panel_box)
            if len(full_preview) <= preview_budget:
                preview_rows = full_preview
            else:
                compact_preview = render_ui_node(_preview_card(preview_name, compact=True), inner, resolved, panel_box=panel_box)
                if len(compact_preview) <= preview_budget:
                    preview_rows = compact_preview
        list_budget = max(1, max_rows - chrome - len(preview_rows))
        visible = list_budget if len(filtered) <= list_budget else max(1, list_budget - 2)
        start = max(0, min(self.selected_index, max(0, len(filtered) - visible)))
        end = min(len(filtered), start + visible)

        cursor_glyph = resolved.symbol("nav.cursor") or "❯"
        text = Text()
        text.append(f"Themes ({len(filtered)}/{len(self.entries)}):\n", style=resolved.style("title", bold=True))
        if start > 0:
            text.append(f"  ↑ {start} more\n", style=resolved.style("dim"))
        for idx in range(start, end):
            entry = filtered[idx]
            selected = idx == self.selected_index
            gutter = f" {cursor_glyph} " if selected else "   "
            meta = f" · {entry.background}" + (f" · {entry.source}" if entry.source != "builtin" else "")
            active_tag = " [saved]" if entry.name == self.initial_theme else ""
            room = max(1, inner - visible_width(gutter) - visible_width(meta) - visible_width(active_tag))
            name_clean = escape_terminal_controls(entry.name)
            if visible_width(name_clean) > room:
                name_clean = clamp_row(name_clean, max(1, room - 1)) + "…"
            line = Text(gutter, style=resolved.style("selection" if selected else "dim", bold=selected))
            line.append(name_clean, style=resolved.style("selection" if selected else "text", bold=selected))
            line.append(meta, style=resolved.style("selection" if selected else "dim"))
            if active_tag:
                line.append(active_tag, style=resolved.style("success" if not selected else "selection", bold=True))
            text.append(line)
            text.append("\n")
        if end < len(filtered):
            text.append(f"  ↓ {len(filtered) - end} more\n", style=resolved.style("dim"))
        if not filtered:
            text.append(f"  No themes matching {escape_terminal_controls(self.filter)!r}.\n", style=resolved.style("dim"))
        if preview_rows:
            text.append_text(Text.from_ansi("\n".join(preview_rows)))
            text.append("\n")
        hint = f"Filter: {escape_terminal_controls(self.filter)}" if self.filter else "Type to filter · ↑/↓ preview · Enter apply · Esc revert"
        text.append(clamp_row(hint, inner), style=resolved.style("dim"))

        return frame_overlay_panel(text, title=self.title, width=width, styles=resolved, panel_box=panel_box, max_rows=max_rows)
