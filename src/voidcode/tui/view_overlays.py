"""Interactive selection, confirmation, and approval overlays over typed view data."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from typing import Literal

from rich import box as rich_box
from rich.panel import Panel
from rich.syntax import Syntax
from rich.text import Text

from voidcode.sdk._approval_patterns import suggest_scoped_policy_pattern
from voidcode.sdk.icons import Icon
from voidcode.sdk.json_values import json_wire_value
from voidcode.sdk.tools import ApprovalDiffPreview, extract_diff_preview
from voidcode.sdk.ui import UiViewData
from voidcode.sdk.views import (
    ChoiceOption,
    ChoicesViewData,
    ConfirmationViewData,
    DiffViewData,
    MarkdownViewData,
    choices_dispatch,
)
from voidcode.tui.gates import ApprovalGate

from .keys import Key
from .picker import fuzzy_filter
from .styles import Styles, render_icon, resolve_component
from .term import clamp_row, escape_terminal_controls, grapheme_spans, render_lines, visible_width
from .view_outcomes import ApprovalDecided, ConfirmationDecided, OverlayActionSelected, OverlayCancelled
from .view_renderers import _styles_arg, render_diff, render_markdown

#: Row step for one overlay page key and the default row budget both scrollable
#: overlay kinds (markdown and artifact) share.
_PAGE_SCROLL_ROWS = 8
OVERLAY_MAX_ROWS = 22


def frame_overlay_panel(
    content: Text,
    *,
    title: str,
    width: int,
    styles: Styles,
    panel_box: rich_box.Box | None = None,
    border_slot: str = "border_active",
    border_color: str | None = None,
    border_bg: str | None = None,
    max_rows: int | None = None,
) -> list[str]:
    """Frame overlay content as a borderless accent-rail panel (or boxed Panel when configured) and clip to ``max_rows``."""
    if panel_box is not None:
        panel = Panel(
            content,
            title=Text(escape_terminal_controls(title), style=styles.style("title")),
            box=panel_box,
            border_style=styles.style(border_slot, color=border_color, background=border_bg),
            expand=True,
        )
        rows = render_lines(panel, width, theme=styles.rich_theme(), color_system=styles.color_system)
        if max_rows is not None and len(rows) > max_rows:
            rows = rows[: max_rows - 1] + [rows[-1]]
        return rows

    if width <= 0:
        return []
    rail_glyph = styles.symbol("rail") or "▎"
    surface_bg = styles.surface_bg("panel")
    rail = styles.render(border_slot, rail_glyph, color=border_color, background=surface_bg)
    rail_bg_gap = styles.render("text", " ", background=surface_bg) if surface_bg is not None else " "
    rail_prefix = f"{rail}{rail_bg_gap}" if width >= 3 else rail
    inner_width = max(1, width - visible_width(rail_prefix))

    def _tint_pad(row: str) -> str:
        if surface_bg is None:
            return row
        pad = max(0, inner_width - visible_width(row))
        return row + styles.render("text", " " * pad, background=surface_bg) if pad else row

    clean_title = escape_terminal_controls(title)
    title_text = Text(clean_title, style=styles.style("title", background=surface_bg, bold=True))
    title_lines = render_lines(title_text, inner_width, theme=styles.rich_theme(), color_system=styles.color_system)
    head_inner = _tint_pad(title_lines[0] if title_lines else "")

    body_lines = render_lines(content, inner_width, theme=styles.rich_theme(), color_system=styles.color_system)
    while body_lines and not body_lines[-1].strip():
        body_lines.pop()

    rows = [clamp_row(f"{rail_prefix}{head_inner}", width)]
    for line in body_lines:
        rendered_line = _tint_pad(line)
        rows.append(clamp_row(f"{rail_prefix}{rendered_line}", width))

    if max_rows is not None and len(rows) > max_rows:
        if max_rows <= 1:
            return rows[:1]
        rows = rows[: max_rows - 1] + [rows[-1]]
    return rows


def scroll_offset_for_key(key_name: str, scroll: int, max_scroll: int, *, page_rows: int = _PAGE_SCROLL_ROWS) -> int | None:
    """Return clamped scroll offset if ``key_name`` is a scroll navigation key, else None."""
    deltas = {
        "up": -1,
        "k": -1,
        "down": 1,
        "j": 1,
        "pageUp": -page_rows,
        "pageDown": page_rows,
        "home": -max_scroll,
        "g": -max_scroll,
        "end": max_scroll,
        "G": max_scroll,
    }
    delta = deltas.get(key_name)
    if delta is None:
        return None
    return min(max_scroll, max(0, scroll + delta))


def move_list_index(
    key_name: str,
    selected_index: int,
    total: int,
    *,
    page_step: int = _PAGE_SCROLL_ROWS,
    allow_jk: bool = False,
) -> int | None:
    """Move a list cursor by up/down/page/home/end; returns None when ``key_name`` is not navigation."""
    up_keys = ("up", "k") if allow_jk else ("up",)
    down_keys = ("down", "j") if allow_jk else ("down",)
    if key_name in up_keys:
        return (selected_index - 1) % total if total else 0
    if key_name in down_keys:
        return (selected_index + 1) % total if total else 0
    if key_name in ("pageUp", "pageDown", "home", "end"):
        if not total:
            return 0
        if key_name == "home":
            return 0
        if key_name == "end":
            return total - 1
        delta = -page_step if key_name == "pageUp" else page_step
        return min(max(0, selected_index + delta), total - 1)
    return None


class ActionPanel[T: MarkdownViewData | UiViewData]:
    """Shared keyboard focus for read-only panels with selectable actions."""

    def __init__(self, data: T, *, revision_id: str = "", title: str = "View") -> None:
        self.view = data
        self.revision_id = revision_id
        self.title = title
        self.selected_index = 0
        self.scroll = 0
        self._max_scroll = 0

    @property
    def action(self) -> str:
        return self.view.actions[self.selected_index].action if self.view.actions and self.selected_index >= 0 else ""

    @property
    def hint(self) -> str:
        if self.selected_index < 0:
            return "Esc to type · Tab to select an action"
        return "↑/↓ scroll · Tab action · Enter · Esc" if self.view.actions else "↑/↓ scroll · Esc close"

    def handle_key(self, key: Key) -> OverlayCancelled | OverlayActionSelected | None:
        if key.name == "esc":
            return OverlayCancelled()
        scrolled = scroll_offset_for_key(key.name, self.scroll, self._max_scroll)
        if scrolled is not None:
            self.scroll = scrolled
        elif self.view.actions and key.name in ("tab", "right", "shift+tab", "left"):
            backwards = key.name in ("shift+tab", "left")
            start = 0 if backwards and self.selected_index < 0 else self.selected_index
            self.selected_index = (start + (-1 if backwards else 1)) % len(self.view.actions)
        elif self.view.actions and key.name == "enter" and self.selected_index >= 0:
            action = self.view.actions[self.selected_index]
            return OverlayActionSelected(action=action.action, arguments=action.arguments, prepare_input=action.prepare_input, kind=action.kind)
        if key.text and self.view.actions:
            # Enter after mistyped or pasted text must not activate the highlighted action.
            self.selected_index = -1
        return None


class InteractiveMarkdown(ActionPanel[MarkdownViewData]):
    """A scrollable detail with explicit actions; never mounted from history replay."""

    def __init__(self, data: MarkdownViewData, *, revision_id: str = "", title: str = "View") -> None:
        super().__init__(data, revision_id=revision_id, title=title)
        self._body_key: tuple[MarkdownViewData, int, Styles | None] | None = None
        self._body_rows: list[str] = []

    def render_rows(
        self,
        width: int,
        styles: Styles | None = None,
        *,
        max_rows: int = OVERLAY_MAX_ROWS,
        panel_box: rich_box.Box | None = None,
    ) -> list[str]:
        resolved = _styles_arg(styles)
        body_width = max(1, width - 4)
        key = (self.view, body_width, styles)
        if key != self._body_key:
            # The visible rows may change on every scroll; the document itself need not be parsed again.
            self._body_rows = render_markdown(self.view, body_width, resolved)
            self._body_key = key
        body = self._body_rows
        has_actions = bool(self.view.actions)
        action_rows = min(3, max(1, max_rows - 5)) if has_actions else 0
        body_rows = max(1, max_rows - action_rows - 4)
        self._max_scroll = max(0, len(body) - body_rows)
        self.scroll = min(self.scroll, self._max_scroll)
        text = Text(clamp_row(self.hint, max(1, width - 4)) + "\n", style=resolved.style("dim"))
        text.append_text(Text.from_ansi("\n".join(body[self.scroll : self.scroll + body_rows])))
        indicator = f"Lines {self.scroll + 1}–{min(self.scroll + body_rows, len(body))}/{len(body)}"
        text.append("\n" + clamp_row(indicator, max(1, width - 4)), style=resolved.style("dim"))
        if has_actions:
            cursor_glyph = resolved.symbol("nav.cursor") or "❯"
            start = max(0, self.selected_index - action_rows + 1)
            for index, action in enumerate(self.view.actions[start : start + action_rows], start=start):
                selected = index == self.selected_index
                text.append(
                    "\n" + clamp_row(f"{cursor_glyph if selected else ' '} {escape_terminal_controls(action.label)}", max(1, width - 4)),
                    style=resolved.style("selection" if selected else "text", bold=selected),
                )
        return frame_overlay_panel(text, title=self.title, width=width, styles=resolved, panel_box=panel_box, max_rows=max_rows)


class InteractiveChoices:
    """Interactive selector with type-to-filter and a selected-visible viewport."""

    def __init__(self, data: ChoicesViewData, *, revision_id: str = "", title: str = "Choose an option") -> None:
        self.title = title
        self.view = data
        #: The revision of the envelope that rendered these options; the
        #: selection is dispatched under exactly that generation.
        self.revision_id = revision_id
        #: Substring filter; printable keys append, Backspace edits, Esc clears first.
        self.filter = ""
        self.selected_index = next((index for index, option in enumerate(data.options) if option.recommended), 0)
        self._clamp_selection()

    @property
    def action(self) -> str:
        return self.view.action

    @property
    def argument_name(self) -> str:
        return self.view.argument_name

    @property
    def filtered_options(self) -> tuple[ChoiceOption, ...]:
        """Options fuzzy-matched against the filter (label, id, or detail; Unicode casefold)."""
        return fuzzy_filter(
            self.view.options,
            self.filter,
            lambda opt: (opt.label, opt.id, opt.detail or ""),
        )

    @property
    def selected_id(self) -> str | None:
        filtered = self.filtered_options
        if filtered and 0 <= self.selected_index < len(filtered):
            return filtered[self.selected_index].id
        return None

    def _clamp_selection(self) -> None:
        filtered = self.filtered_options
        if not filtered:
            self.selected_index = 0
        else:
            self.selected_index = min(max(0, self.selected_index), len(filtered) - 1)

    def _restore_selection(self, option_id: str | None) -> None:
        """Keep the stable ID visible after a filter/refresh change, else clamp."""
        if option_id is not None:
            for index, opt in enumerate(self.filtered_options):
                if opt.id == option_id:
                    self.selected_index = index
                    return
        self.selected_index = 0
        self._clamp_selection()

    def update_view(self, data: ChoicesViewData) -> None:
        """Swap options in place: filter kept, stable ID kept when still present."""
        option_id = self.selected_id
        self.view = data
        self._restore_selection(option_id)

    def handle_key(self, key: Key) -> OverlayCancelled | OverlayActionSelected | None:
        if key.name == "esc":
            if self.filter:
                self.filter = ""
                self.selected_index = 0
                return None
            return OverlayCancelled()
        filtered = self.filtered_options
        moved = move_list_index(key.name, self.selected_index, len(filtered))
        if moved is not None:
            self.selected_index = moved
            return None
        if key.name in ("ctrl+u",):
            if self.filter:
                self.filter = ""
                self.selected_index = 0
            return None
        if key.name == "backspace":
            if self.filter:
                option_id = self.selected_id
                spans = grapheme_spans(self.filter)
                self.filter = self.filter[: spans[-1][0]] if spans else ""
                self._restore_selection(option_id)
            return None
        if key.name == "enter":
            if not filtered:
                return None
            action, arguments = choices_dispatch(self.view, filtered[self.selected_index].id)
            return OverlayActionSelected(action=action, arguments=arguments, prepare_input=self.view.prepare_input)
        if key.text and not key.name.startswith("ctrl+") and not key.name.startswith("alt+"):
            option_id = self.selected_id
            self.filter += key.text
            self._restore_selection(option_id)
            return None
        return None

    def render_rows(
        self,
        width: int,
        styles: Styles | None = None,
        *,
        max_rows: int | None = None,
        panel_box: rich_box.Box | None = None,
    ) -> list[str]:
        resolved = _styles_arg(styles)
        fg, bg, tone_slot = resolve_component(self.view.style)
        filtered = self.filtered_options
        self._clamp_selection()
        total = len(self.view.options)
        inner = max(8, width - 4)
        selected_opt = filtered[self.selected_index] if filtered and 0 <= self.selected_index < len(filtered) else None
        preview_lines: list[str] = []
        if selected_opt is not None and selected_opt.preview and (max_rows is None or max_rows >= 12):
            raw_preview = escape_terminal_controls(selected_opt.preview, preserve_newlines=True).splitlines()
            max_preview = 6 if (max_rows is None or max_rows >= 18) else 3
            preview_lines = [clamp_row(line, max(4, inner - 2)) for line in raw_preview[:max_preview]]
        preview_chrome = (len(preview_lines) + 1) if preview_lines else 0
        # Floor chrome: panel borders + heading + hint/filter + optional preview block.
        chrome = 2 + 1 + 1 + preview_chrome

        def row(option: ChoiceOption, index: int, *, selected: bool) -> Text:
            gutter = " > " if selected else "   "
            number = f"[{index + 1}] "
            avail = max(4, inner - visible_width(gutter) - visible_width(number))
            clean = escape_terminal_controls(option.label).replace("\n", " ")
            raw_detail = escape_terminal_controls(option.detail).replace("\n", " ") if option.detail else ""
            detail_clean = ""
            if raw_detail:
                label_w = visible_width(clean)
                detail_w = visible_width(raw_detail)
                if label_w + 2 + detail_w <= avail:
                    detail_clean = f"  {raw_detail}"
                else:
                    # Keep the option label readable instead of letting a long detail crush it to "M…".
                    label_cap = min(label_w, max(12, (avail * 3) // 5))
                    detail_room = avail - label_cap - 2
                    if detail_room >= 4:
                        if label_w > label_cap:
                            clean = clamp_row(clean, max(1, label_cap - 1)) + "…"
                        detail_text = raw_detail if detail_w <= detail_room else clamp_row(raw_detail, max(1, detail_room - 1)) + "…"
                        detail_clean = f"  {detail_text}"
                    elif label_w > avail:
                        clean = clamp_row(clean, max(1, avail - 1)) + "…"
            elif visible_width(clean) > avail:
                clean = clamp_row(clean, max(1, avail - 1)) + "…"
            line = Text(gutter + number, style=resolved.style("warning" if selected else "dim", bold=selected))
            line.append(
                clean,
                style=resolved.style(
                    "warning" if selected else (tone_slot or "text"),
                    color=None if selected else fg,
                    background=None if selected else bg,
                    bold=selected,
                ),
            )
            if detail_clean:
                line.append(detail_clean, style=resolved.style("dim"))
            return line

        if max_rows is None:
            start, end = 0, len(filtered)
        else:
            budget = max(3, max_rows - chrome)
            visible = budget
            if len(filtered) > budget:
                visible = budget - 2  # both overflow markers
            start = max(0, min(self.selected_index, max(0, len(filtered) - max(1, visible))))
            end = min(len(filtered), start + max(1, visible))
            # One-sided overflow gives its unused marker row back to options.
            if len(filtered) > budget and (start == 0 or end == len(filtered)) and end - start < budget - 1:
                if start == 0:
                    end = min(len(filtered), start + budget - 1)
                else:
                    start = max(0, end - (budget - 1))
        hidden_above = start
        hidden_below = len(filtered) - end
        text = Text()
        text.append(f"Choose an option ({len(filtered)}/{total}):\n", style=resolved.style(tone_slot or "accent", color=fg, background=bg, bold=True))
        if hidden_above:
            text.append(Text(f"  ↑ {hidden_above} more\n", style=resolved.style("dim")))
        for i in range(start, end):
            text.append(row(filtered[i], i, selected=i == self.selected_index))
            text.append("\n")
        if hidden_below:
            text.append(Text(f"  ↓ {hidden_below} more\n", style=resolved.style("dim")))
        if not filtered:
            if self.view.options:
                text.append(f"  No matches for {escape_terminal_controls(self.filter)!r}.\n", style=resolved.style("dim"))
            else:
                text.append("  No options.\n", style=resolved.style("dim"))
        if preview_lines:
            text.append("─" * min(inner, 60) + "\n", style=resolved.style("border", dim=True))
            for pline in preview_lines:
                text.append(f"  {pline}\n", style=resolved.style("dim"))
        if self.filter:
            text.append(f"Filter: {escape_terminal_controls(self.filter)}\n", style=resolved.style("dim"))
        else:
            text.append("Type to filter · ↑/↓ select · Enter · Esc\n", style=resolved.style("dim"))
        return frame_overlay_panel(
            text,
            title=self.title,
            width=width,
            styles=resolved,
            panel_box=panel_box,
            border_slot=tone_slot or "warning",
            border_color=fg,
            border_bg=bg,
            max_rows=max_rows,
        )


class InteractiveModelPicker(InteractiveChoices):
    """Local model selection, not a plugin command action."""

    def __init__(self, *, revision_id: str) -> None:
        self.is_loading = True
        super().__init__(ChoicesViewData(options=(), action="tui.select_model"), revision_id=revision_id, title="Choose a model")

    def populate(self, models: tuple[str, ...], *, current: str, partial: bool = False) -> None:
        self.is_loading = False
        self.title = "Choose a model · partial catalog" if partial else "Choose a model"
        options = tuple(ChoiceOption(id=model, label=f"{model} [current]" if model == current else model) for model in models)
        self.update_view(replace(self.view, options=options))
        if not self.filter and current in models:
            self.selected_index = models.index(current)

    def handle_key(self, key: Key) -> OverlayCancelled | OverlayActionSelected | None:
        if self.is_loading and key.name == "esc":
            return OverlayCancelled()
        return super().handle_key(key)

    def render_rows(
        self,
        width: int,
        styles: Styles | None = None,
        *,
        max_rows: int | None = None,
        panel_box: rich_box.Box | None = None,
    ) -> list[str]:
        if not self.is_loading:
            return super().render_rows(width, styles, max_rows=max_rows, panel_box=panel_box)
        resolved = _styles_arg(styles)
        text = Text("Loading model catalog…\n", style=resolved.style("accent", bold=True))
        if self.filter:
            text.append(f"Filter: {escape_terminal_controls(self.filter)}\n", style=resolved.style("dim"))
        text.append("Type to filter · Esc cancel", style=resolved.style("dim"))
        return frame_overlay_panel(
            text,
            title=self.title,
            width=width,
            styles=resolved,
            panel_box=panel_box,
            border_slot="warning",
            max_rows=max_rows,
        )


class InteractiveConfirmation:
    """Interactive confirmation dialog binding request_id."""

    def __init__(self, data: ConfirmationViewData, *, revision_id: str = "") -> None:
        self.view = data
        #: The revision this confirmation was displayed under; the stored
        #: request id stays the identity, this is the generation the user saw.
        self.revision_id = revision_id
        self.selected_index: int | None = None
        self.scroll = 0
        self._max_scroll = 0
        self._page_rows = _PAGE_SCROLL_ROWS
        self._intent_visible = False
        self._intent_painted = False

    @property
    def request_id(self) -> str:
        return self.view.request_id

    @property
    def message(self) -> str:
        return self.view.message

    @property
    def actions(self) -> tuple[str, ...]:
        return self.view.actions

    def acknowledge_painted(self) -> None:
        """Only the actually painted confirmation may be committed."""
        self._intent_painted = self._intent_painted or self._intent_visible

    def handle_key(self, key: Key) -> ConfirmationDecided | None:
        if key.text:
            # A typed or pasted command must never approve the pending action.
            self.selected_index = None
            self._intent_painted = False
            return None
        if key.name in ("tab", "right", "shift+tab", "left") and self.view.actions:
            direction = 1 if key.name in ("tab", "right") else -1
            start = self.selected_index
            if start is None:
                start = -1 if direction == 1 else 0
            self.selected_index = (start + direction) % len(self.view.actions)
            self._intent_painted = False
            return None
        if key.name in ("up", "down", "pageUp", "pageDown", "home", "end"):
            offset = scroll_offset_for_key(key.name, self.scroll, self._max_scroll, page_rows=self._page_rows)
            if offset is not None:
                self.scroll = offset
            return None
        if key.name in ("enter", "return") and self.selected_index is not None:
            if not self._intent_painted:
                return None
            decision = self.view.actions[self.selected_index]
            self.selected_index = None
            self._intent_painted = False
            return ConfirmationDecided(request_id=self.view.request_id, decision=decision)
        self.selected_index = None
        self._intent_painted = False
        if key.name in ("esc", "escape"):
            return ConfirmationDecided(request_id=self.view.request_id, decision="deny")
        return None

    def render_rows(
        self,
        width: int,
        styles: Styles | None = None,
        *,
        panel_box: rich_box.Box | None = None,
        max_rows: int | None = None,
    ) -> list[str]:
        resolved = _styles_arg(styles)
        fg, bg, tone_slot = resolve_component(self.view.style)
        body = Text()
        message = escape_terminal_controls(self.view.message)
        body.append(f"{message}\n", style=resolved.style(tone_slot or "text", color=fg, background=bg, bold=True))
        body.append("Request ID: ", style=resolved.style("dim"))
        body.append(escape_terminal_controls(self.view.request_id), style=resolved.style(tone_slot or "accent", color=fg, background=bg))

        controls = Text()
        if self.selected_index is None:
            controls.append("Choose: ", style=resolved.style("dim"))
        else:
            controls.append("Selected: ", style=resolved.style("text", bold=True))
        for i, act in enumerate(self.view.actions):
            clean = escape_terminal_controls(act)
            is_selected = i == self.selected_index
            if is_selected and act == "allow":
                style = resolved.style("success", bold=True, reverse=True)
            elif is_selected:
                style = resolved.style("error", bold=True, reverse=True)
            else:
                style = resolved.style("dim")
            prefix = "❯" if is_selected else " "
            controls.append(f"{prefix}[{clean.upper()}] ", style=style)
        controls.append("\nTab/←/→ select · Enter confirm\nEsc deny · ↑/↓ PgUp/PgDn scroll", style=resolved.style("dim"))

        # Keep the prompt's subject and action controls separate. A long plugin
        # message must not scroll the confirmation itself off the terminal.
        inner_width = max(1, width - 4)
        body_rows = render_lines(body, inner_width, theme=resolved.rich_theme(), color_system=resolved.color_system)
        control_rows = render_lines(controls, inner_width, theme=resolved.rich_theme(), color_system=resolved.color_system)
        frame_rows = 2 if panel_box is not None else 1
        available = len(body_rows) if max_rows is None else max(1, max_rows - len(control_rows) - frame_rows)
        overflow = len(body_rows) > available
        self._page_rows = max(1, available - int(overflow))
        self._max_scroll = max(0, len(body_rows) - self._page_rows)
        self.scroll = min(self.scroll, self._max_scroll)
        end = min(self.scroll + self._page_rows, len(body_rows))
        text = Text.from_ansi("\n".join(body_rows[self.scroll : end]) + "\n")
        if overflow:
            text.append(f"Lines {self.scroll + 1}–{end}/{len(body_rows)}\n", style=resolved.style("dim"))
        text.append_text(controls)
        rows = frame_overlay_panel(
            text,
            title="Action Confirmation",
            width=width,
            styles=resolved,
            panel_box=panel_box,
            border_slot=tone_slot or "error",
            border_color=fg,
            border_bg=bg,
        )
        self._intent_visible = self.selected_index is not None and (max_rows is None or len(rows) <= max_rows)
        return rows


type _ApprovalChoice = Literal["once", "scope", "session", "deny", "reason"]

_APPROVAL_CHOICE_LABELS: Mapping[_ApprovalChoice, str] = {
    "once": "allow once",
    "scope": "allow scope",
    "session": "allow session",
    "deny": "deny",
    "reason": "deny with reason",
}


class InteractiveApproval:
    """Native tool-approval gate: full arguments plus a diff preview, scrollable.

    The decision outcome: ``{"request_id", "decision", "grant_session_policy", "grant_policy_pattern", "reason"}``.
    """

    def __init__(self, gate: ApprovalGate, *, icon: Icon | None = None) -> None:
        self.gate = gate
        self.icon = icon
        self.request_id = gate.request_id
        self.tool_name = gate.tool_name
        self.arguments: Mapping[str, object] = gate.call.arguments
        self.scoped_pattern: str | None = suggest_scoped_policy_pattern(self.arguments)
        self.scroll = 0
        self._page_step = 10
        self._selected_decision: int | None = None
        self._confirm_grant: Literal["scope", "session"] | None = None
        self._intent_visible = False
        self._intent_painted = False
        self.reason_mode: bool = False
        self.reason_input: str = ""

    def _decisions(self) -> tuple[_ApprovalChoice, ...]:
        scope: tuple[_ApprovalChoice, ...] = ("scope",) if self.scoped_pattern is not None else ()
        return ("once", *scope, "session", "deny", "reason")

    def acknowledge_painted(self) -> None:
        """The app painted the selected action or remembered-grant prompt."""
        self._intent_painted = self._intent_painted or self._intent_visible

    def handle_key(self, key: Key) -> ApprovalDecided | None:
        # Only navigation may select a permission. A bare Enter or printable
        # text (including a pasted slash command) cannot arm a decision.
        if self._confirm_grant is not None:
            if key.name in ("enter", "return"):
                if not self._intent_painted:
                    return None
                self._intent_painted = False
                pattern = self.scoped_pattern if self._confirm_grant == "scope" else None
                self._confirm_grant = None
                self._selected_decision = None
                return ApprovalDecided(request_id=self.request_id, decision="allow", grant_session_policy=True, grant_policy_pattern=pattern)
            if (offset := self._preview_scroll(key)) is not None:
                self.scroll = offset
                return None
            # Disarm even on an unrecognized key: trailing Enter in ordinary
            # text must not accidentally grant a remembered permission.
            self._confirm_grant = None
            self._selected_decision = None
            self._intent_painted = False
            return None

        if self.reason_mode:
            if key.name in ("esc", "escape"):
                self.reason_mode = False
                self.reason_input = ""
                self._selected_decision = None
                return None
            if key.name in ("enter", "return"):
                reason = self.reason_input.strip() or "denied by user"
                return ApprovalDecided(request_id=self.request_id, decision="deny", reason=reason)
            if key.name == "backspace":
                spans = grapheme_spans(self.reason_input)
                if spans:
                    self.reason_input = self.reason_input[: spans[-1][0]]
                return None
            if key.text:
                self.reason_input += key.text
            return None

        if (offset := self._preview_scroll(key)) is not None:
            self.scroll = offset
            return None
        choices = self._decisions()
        if key.name in ("tab", "right", "shift+tab", "left"):
            direction = 1 if key.name in ("tab", "right") else -1
            selected = self._selected_decision
            if selected is None:
                selected = -1 if direction == 1 else 0
            self._selected_decision = (selected + direction) % len(choices)
            self._intent_painted = False
            return None
        if key.name in ("esc", "escape"):
            self._selected_decision = None
            self._intent_painted = False
            return ApprovalDecided(request_id=self.request_id, decision="deny")
        if key.name in ("enter", "return") and self._selected_decision is not None:
            # A single terminal read may contain Tab and Enter (or multiple
            # Enters). Never settle a permission before its distinct decision
            # frame was painted. The next deliberate Enter can confirm it.
            if not self._intent_painted:
                return None
            self._intent_painted = False
            choice = choices[self._selected_decision]
            self._selected_decision = None
            if choice == "once":
                return ApprovalDecided(request_id=self.request_id, decision="allow")
            if choice in ("scope", "session"):
                self._confirm_grant = choice
                self.scroll = 0
                return None
            if choice == "deny":
                return ApprovalDecided(request_id=self.request_id, decision="deny")
            if choice == "reason":
                self.reason_mode = True
                self.reason_input = ""
                return None
        self._selected_decision = None
        self._intent_painted = False
        return None

    def _preview_scroll(self, key: Key) -> int | None:
        if key.name == "up":
            return max(0, self.scroll - 1)
        if key.name == "pageUp":
            return max(0, self.scroll - self._page_step)
        if key.name == "down":
            return self.scroll + 1
        if key.name == "pageDown":
            return self.scroll + self._page_step
        return None

    def _structured_preview(self) -> ApprovalDiffPreview | None:
        """Structured diff preview from gate contract or canonical shape (zero tool-name guessing)."""
        if self.gate.preview is not None:
            return self.gate.preview
        if isinstance(self.arguments, Mapping):
            return extract_diff_preview(self.arguments)
        return None

    def render_rows(self, width: int, styles: Styles | None = None, *, max_rows: int | None = None) -> list[str]:
        resolved = _styles_arg(styles)
        glyph = render_icon(self.icon)
        header = Text.assemble(
            ((f"{glyph} " if glyph else ""), resolved.style("warning")),
            ("Tool approval required", resolved.style("warning", bold=True)),
        )
        header_rows = render_lines(header, width, theme=resolved.rich_theme(), color_system=resolved.color_system)
        header_rows.append(resolved.fg("text", f"  tool: {escape_terminal_controls(self.tool_name)}"))

        body_rows: list[str] = []
        policy = self.gate.policy_context
        if policy is not None:
            evidence = Text()
            evidence.append(f"Policy: {escape_terminal_controls(policy.owner)}\n", style=resolved.style("warning", bold=True))
            evidence.append(escape_terminal_controls(policy.ask.question, preserve_newlines=True), style=resolved.style("text", bold=True))
            if policy.ask.preview is not None:
                evidence.append("\nPolicy preview:\n", style=resolved.style("dim"))
                evidence.append(escape_terminal_controls(policy.ask.preview, preserve_newlines=True), style=resolved.style("text"))
            body_rows.extend(render_lines(evidence, width, theme=resolved.rich_theme(), color_system=resolved.color_system))
        preview = self._structured_preview()
        if preview is not None:
            body_rows.extend(render_diff(DiffViewData(before=preview.before, after=preview.after, path=preview.path), width, resolved))
            covered_keys = frozenset({"path", "oldString", "newString", "edits"})
            display_args: Mapping[str, object] = {
                key: value for key, value in self.arguments.items() if key not in covered_keys and not (key == "content" and value == preview.after)
            }
        else:
            display_args = self.arguments
        if display_args:
            pretty = json.dumps(json_wire_value(display_args), indent=2, ensure_ascii=False, default=str)
            if pretty and pretty != "{}":
                body_rows.append(resolved.fg("dim", "  arguments:"))
                body_rows.extend(
                    render_lines(
                        Syntax(
                            escape_terminal_controls(pretty, preserve_newlines=True, preserve_tabs=True),
                            "json",
                            theme=resolved.syntax_theme(),
                            word_wrap=True,
                        ),
                        width,
                        theme=resolved.rich_theme(),
                        color_system=resolved.color_system,
                    )
                )
        if self._confirm_grant is not None:
            if self._confirm_grant == "scope":
                scope = escape_terminal_controls(self.scoped_pattern or "")
                prompt = f"Grant remembered allow for {scope}?"
            else:
                prompt = f"Grant session-wide allow for tool '{escape_terminal_controls(self.tool_name)}'?"
            # The full scope is scrollable evidence, not a clipped action label.
            body_rows = (
                render_lines(
                    Text(prompt, style=resolved.style("warning", bold=True)),
                    width,
                    theme=resolved.rich_theme(),
                    color_system=resolved.color_system,
                )
                + body_rows
            )
            action_rows = render_lines(
                Text("  Enter grant · Esc back\n  ↑/↓ PgUp/PgDn scroll", style=resolved.style("warning", bold=True)),
                width,
                theme=resolved.rich_theme(),
                color_system=resolved.color_system,
            )
        elif self.reason_mode:
            clean_reason = escape_terminal_controls(self.reason_input)
            reason_budget = max(12, width - 20)
            if visible_width(clean_reason) > reason_budget:
                spans = grapheme_spans(clean_reason)
                kept = ""
                for start, _end in reversed(spans):
                    candidate = clean_reason[start:]
                    if visible_width(candidate) > reason_budget - 1:
                        break
                    kept = candidate
                shown_reason = f"«{kept}"
            else:
                shown_reason = clean_reason
            action_rows = render_lines(
                Text(f"  Denial reason: {shown_reason}█", style=resolved.style("warning")),
                width,
                theme=resolved.rich_theme(),
                color_system=resolved.color_system,
            ) + render_lines(
                Text("  [Enter] submit denial with reason · [Esc] cancel", style=resolved.style("dim")),
                width,
                theme=resolved.rich_theme(),
                color_system=resolved.color_system,
            )
        else:
            choices = self._decisions()
            if self._selected_decision is None:
                decision = "Choose: " + " · ".join(_APPROVAL_CHOICE_LABELS[choice] for choice in choices)
            else:
                i = self._selected_decision
                decision = f"Selected {i + 1}/{len(choices)}: {_APPROVAL_CHOICE_LABELS[choices[i]]}"
            action_rows = render_lines(
                Text(f"  {decision}", style=resolved.style("warning", bold=self._selected_decision is not None)),
                width,
                theme=resolved.rich_theme(),
                color_system=resolved.color_system,
            ) + render_lines(
                Text("  Tab/←/→ select · Enter confirm\n  Esc deny · ↑/↓ PgUp/PgDn scroll", style=resolved.style("text")),
                width,
                theme=resolved.rich_theme(),
                color_system=resolved.color_system,
            )

        self._intent_visible = False
        if max_rows is None:
            visible_body = body_rows[self.scroll :] if self.scroll < len(body_rows) else []
            self._intent_visible = self._selected_decision is not None or (self._confirm_grant is not None and self.scroll == 0)
            return [*header_rows, *visible_body, *action_rows]

        base_budget = max(1, max_rows - len(header_rows) - len(action_rows))
        overflows = len(body_rows) > base_budget
        body_budget = max(1, base_budget - 1) if overflows and base_budget > 1 else base_budget
        self._page_step = body_budget
        max_scroll = max(0, len(body_rows) - body_budget)
        self.scroll = min(max(0, self.scroll), max_scroll)
        visible_body = body_rows[self.scroll : self.scroll + body_budget]
        indicator_rows = []
        if overflows:
            end_row = min(self.scroll + body_budget, len(body_rows))
            indicator_rows.append(resolved.fg("dim", f"  Lines {self.scroll + 1}–{end_row}/{len(body_rows)}"))
        rows = [*header_rows, *visible_body, *indicator_rows, *action_rows]
        # The physical painter retains the tail when a frame is too tall.
        # Do not acknowledge a decision whose identifying context was clipped.
        self._intent_visible = len(rows) <= max_rows and (
            self._selected_decision is not None or (self._confirm_grant is not None and self.scroll == 0)
        )
        return rows
