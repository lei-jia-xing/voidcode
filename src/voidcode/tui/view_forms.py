"""Interactive form and model-question overlays with bounded JSON draft snapshots."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping
from types import MappingProxyType

from rich import box as rich_box
from rich.text import Text

from voidcode.sdk._ask_models import (
    AskMultiSelect,
    AskRequest,
)
from voidcode.sdk.views import FormField, FormViewData, parse_view_data, validate_form_submission

from .composer_text import (
    _bounds_in,
    _cursor_down_in,
    _cursor_up_in,
    _display_width,
    _next_boundary,
    _previous_boundary,
    _snap_right,
    _wrap_display_line,
)
from .keys import Key
from .styles import Styles, resolve_component
from .term import cell_len, clamp_row, escape_terminal_controls
from .view_outcomes import AskAnswered, AskCancelled, AskValue, FormValue, OverlayActionSelected, OverlayCancelled
from .view_overlays import frame_overlay_panel, scroll_offset_for_key
from .view_renderers import _styles_arg, render_static_view


def _draft_json_value(value: object) -> FormValue:
    """Snapshot one plugin-provided draft value, rejecting non-JSON objects."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        owned: dict[str, FormValue] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("form draft object keys must be strings")
            owned[key] = _draft_json_value(item)
        return MappingProxyType(owned)
    if isinstance(value, (list, tuple)):
        return tuple(_draft_json_value(item) for item in value)
    raise ValueError(f"form draft value is not JSON: {type(value).__name__}")


def _form_value_rows(value: str, cursor: int, width: int) -> tuple[list[str], int]:
    """Wrap the editor's exact display text and locate its visible caret row."""
    rows: list[str] = []
    caret_row = 0
    offset = 0
    for line in value.split("\n"):
        if offset <= cursor <= offset + len(line):
            local = cursor - offset
            line_rows, starts = _wrap_display_line(line[:local] + "▏" + line[local:], width)
            caret_row = len(rows) + bisect_right(starts, _display_width(line[:local])) - 1
        else:
            line_rows, _ = _wrap_display_line(line, width)
        rows.extend(line_rows)
        offset += len(line) + 1
    return rows, caret_row


def _edit_text_draft(value: str, cursor: int, key: Key, *, multiline: bool) -> tuple[str, int, bool]:
    """Shared command/ask editor: movement preserves absence, edits snap to graphemes."""
    match key.name:
        case "left":
            return value, _previous_boundary(value, cursor), False
        case "right":
            return value, _next_boundary(value, cursor), False
        case "home":
            return value, _bounds_in(value, cursor)[0], False
        case "end":
            return value, _bounds_in(value, cursor)[1], False
        case "ctrl+home":
            return value, 0, False
        case "ctrl+end":
            return value, len(value), False
        case "up":
            return value, _cursor_up_in(value, cursor), False
        case "down":
            return value, _cursor_down_in(value, cursor), False
        case "backspace":
            start = _previous_boundary(value, cursor)
            if start == cursor:
                return value, cursor, False
            new_value = value[:start] + value[cursor:]
            cursor = start
        case "delete":
            end = _next_boundary(value, cursor)
            if end == cursor:
                return value, cursor, False
            new_value = value[:cursor] + value[end:]
        case _:
            if key.name == "enter" and multiline:
                inserted = "\n"
            elif key.text and not key.name.startswith(("ctrl+", "alt+")):
                inserted = key.text
            else:
                return value, cursor, False
            new_value = value[:cursor] + inserted + value[cursor:]
            cursor += len(inserted)
    return new_value, len(new_value) if cursor == len(new_value) else (_snap_right(new_value, cursor) if cursor else 0), True


class InteractiveForm:
    """Interactive Form View supporting text, multiline, integer, number, boolean."""

    def __init__(
        self, data: FormViewData, *, action_schema: Mapping[str, object] | None = None, revision_id: str = "", title: str = "Command input"
    ) -> None:
        self.title = title
        self.view = data
        #: The revision of the views envelope that rendered this form: the
        #: read prefill and the submit both travel under it.
        self.revision_id = revision_id
        self.load_error: str | None = None
        self._action_schema = action_schema
        self._field_names = frozenset(field.name for field in data.fields)

        self.values: dict[str, FormValue] = {}
        if isinstance(data.initial_values, Mapping):
            for key, value in data.initial_values.items():
                if key in self._field_names:
                    self.values[key] = _draft_json_value(value)

        # No field is materialised: a missing optional value stays missing so it
        # can be omitted, cleared (null) or explicitly set at submit time.

        self.active_index = 0
        self.scroll_offset = 0
        self._cursors: dict[str, int] = {}
        self._value_scroll: dict[str, int] = {}
        self.dirty_fields: set[str] = set()
        self.validation_error: str | None = None

    @property
    def action(self) -> str:
        return self.view.action

    @property
    def load_action(self) -> str | None:
        return self.view.load_action

    def populate_from_load_action(self, loaded_data: Mapping[str, object]) -> None:
        """Prefill from load_action; fields the user already edited keep their draft."""
        for key, value in loaded_data.items():
            if key in self._field_names and key not in self.dirty_fields:
                self.values[key] = _draft_json_value(value)
                self._cursors.pop(key, None)
                self._value_scroll.pop(key, None)

    def _cursor(self, name: str, value: str) -> int:
        return min(self._cursors.get(name, len(value)), len(value))

    def _edit_text(self, key: Key, field: FormField, raw: FormValue) -> None:
        name = field.name
        value = "" if raw is None else str(raw)
        new_value, cursor, changed = _edit_text_draft(value, self._cursor(name, value), key, multiline=field.field_type == "multiline")
        self._cursors[name] = cursor
        if changed:
            self.values[name] = new_value
            self.dirty_fields.add(name)

    def handle_key(self, key: Key) -> OverlayCancelled | OverlayActionSelected | None:
        self.validation_error = None
        if key.name == "esc":
            return OverlayCancelled()
        if key.name in ("ctrl+s", "ctrl+enter"):
            return self._submit()
        if not self.view.fields:
            return None

        current_field = self.view.fields[self.active_index]
        # Tab is always a field switch. Multiline fields use arrows to move
        # within their value; other fields retain the existing Up/Down shortcuts.
        multiline = current_field.field_type == "multiline"
        if key.name == "tab" or (key.name == "down" and not multiline):
            self.active_index = (self.active_index + 1) % len(self.view.fields)
            return None
        if key.name == "shift+tab" or (key.name == "up" and not multiline):
            self.active_index = (self.active_index - 1) % len(self.view.fields)
            return None

        name = current_field.name
        ftype = current_field.field_type
        val = self.values.get(name, "")

        if current_field.options is not None:
            options = [option.id for option in current_field.options]
            if options and key.name in ("left", "right", "space"):
                index = options.index(val) if isinstance(val, str) and val in options else (-1 if key.name != "left" else 0)
                self.values[name] = options[(index + (-1 if key.name == "left" else 1)) % len(options)]
                self.dirty_fields.add(name)
                return None
            if key.name != "enter":
                if key.text:
                    match = next((option.id for option in current_field.options if option.label.casefold().startswith(key.text.casefold())), None)
                    if match is None:
                        match = next((option for option in options if option.casefold().startswith(key.text.casefold())), None)
                    if match is not None:
                        self.values[name] = match
                        self.dirty_fields.add(name)
                return None

        if ftype == "boolean":
            if key.name in ("space", "enter"):
                # Tri-state cycle: unset -> true -> false -> unset.
                self.values[name] = {None: True, True: False, False: None}.get(self.values.get(name) if name in self.values else None)
                self.dirty_fields.add(name)
            return None

        if key.name == "enter" and ftype != "multiline":
            if self.active_index == len(self.view.fields) - 1:
                return self._submit()
            self.active_index += 1
            return None

        self._edit_text(key, current_field, val)
        return None

    def _submit(self) -> OverlayActionSelected | None:
        try:
            arguments = validate_form_submission(self.view, self.values, action_schema=self._action_schema)
        except ValueError as exc:
            self.validation_error = str(exc)
            return None
        return OverlayActionSelected(action=self.view.action, arguments=arguments)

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
        text = Text(no_wrap=True, overflow="crop")
        rail_width = cell_len(resolved.symbol("rail") or "▎") + int(width >= 3)
        body_width = max(1, width - (4 if panel_box is not None else rail_width))
        style = resolved.style(tone_slot or "dim", color=fg, background=bg)
        total_fields = len(self.view.fields)

        # One terminal row per inactive field, and a bounded visual-row viewport
        # for the focused value. Reserve its space before rendering any messages.
        header = ["Tab/Shift+Tab field", "Ctrl+S submit · Esc cancel"]
        if total_fields:
            current = self.view.fields[self.active_index]
            if current.options is not None:
                header.append("←/→ select")
            elif current.field_type == "boolean":
                header.append("Space toggle")
            else:
                header.append("←/→ Home/End edit")
                if current.field_type == "multiline":
                    header.append("↑/↓ line · Enter newline")
        errors = [
            row
            for kind, message in (("Load failure", self.load_error), ("Validation", self.validation_error))
            if message
            for row in _wrap_display_line(f"{kind}: {message}", body_width)[0]
        ]
        available = max_rows - (2 if panel_box is not None else 1) if max_rows is not None else None
        if available is not None:
            # Keep the active editor visible even when validation text wraps.
            header_limit = max(0, available - (3 if total_fields else 0))
            errors = errors[:header_limit]
            header = header[: max(0, header_limit - len(errors))]
        for line in header:
            text.append(clamp_row(line, body_width) + "\n", style=style)
        for line in errors:
            text.append(clamp_row(line, body_width) + "\n", style=resolved.style("error", bold=True))

        budget = max(1, available - len(header) - len(errors)) if available is not None else None
        # In a short viewport keep field labels reachable without letting a long
        # inactive value push the selected editor out of the frame.
        window = min(total_fields, max(1, budget - 1)) if budget is not None else total_fields
        if total_fields > window:
            window = max(1, window - 1)
        self.scroll_offset = min(max(0, self.active_index - window + 1), max(0, total_fields - window))
        end_index = min(total_fields, self.scroll_offset + window)
        above = self.scroll_offset
        below = total_fields - end_index
        show_overflow = bool(above or below) and (budget is None or budget >= 3)
        active_budget = max(1, budget - max(0, window - 1) - show_overflow) if budget is not None else None
        for i in range(self.scroll_offset, end_index):
            field = self.view.fields[i]
            raw = self.values.get(field.name, "")
            value = "" if raw is None else str(raw)
            active = i == self.active_index
            label = escape_terminal_controls(field.label or field.name)
            prefix = f"{'> ' if active else '  '}{label}{'*' if field.required else ''}: "
            label_style = resolved.style(tone_slot or ("accent" if active else "text"), color=fg, background=bg, bold=active)
            value_style = resolved.style("warning" if active else "dim")

            if field.options is not None:
                summary = next((option.label for option in field.options if option.id == raw), "(unset)")
            elif field.field_type == "boolean":
                summary = "[X] True" if raw is True else "[ ] False" if raw is False else "[ ] (unset)"
            elif active:
                # Use the composer's grapheme-safe layout primitives; the
                # printed caret is a view-only cell and never enters the draft.
                cursor = self._cursor(field.name, value)
                marked = value[:cursor] + "▏" + value[cursor:]
                if "\n" not in marked and _display_width(prefix + marked) <= body_width:
                    text.append(prefix, style=label_style)
                    text.append(_wrap_display_line(marked, body_width)[0][0] + "\n", style=value_style)
                    continue
                if active_budget == 1:
                    # Extremely short terminal: put a bounded value segment
                    # beside the field label rather than clipping away the caret.
                    compact_prefix = clamp_row(prefix, body_width // 2)
                    line_width = max(1, body_width - cell_len(compact_prefix))
                    rows, caret_row = _form_value_rows(value, cursor, line_width)
                    text.append(compact_prefix, style=label_style)
                    text.append(rows[caret_row] + "\n", style=value_style)
                    continue
                text.append(clamp_row(prefix.rstrip(), body_width) + "\n", style=label_style)
                line_width = max(1, body_width - 2)
                rows, caret_row = _form_value_rows(value, cursor, line_width)
                capacity = max(1, active_budget - 1) if active_budget is not None else len(rows)
                offset = self._value_scroll.get(field.name, 0)
                offset = min(max(0, min(offset, caret_row)), max(0, len(rows) - capacity))
                if caret_row >= offset + capacity:
                    offset = caret_row - capacity + 1
                self._value_scroll[field.name] = offset
                for row_index, row in enumerate(rows[offset : offset + capacity], start=offset):
                    if row_index == offset and offset:
                        marker = "↑ "
                    elif row_index == offset + capacity - 1 and row_index + 1 < len(rows):
                        marker = "↓ "
                    else:
                        marker = "  "
                    text.append(marker + row + "\n", style=value_style)
                continue
            else:
                summary = value
            summary = escape_terminal_controls(summary, preserve_newlines=False)
            clipped = prefix + summary
            if cell_len(clipped) > body_width:
                clipped = clamp_row(clipped, max(0, body_width - 1)) + "…"
            text.append(clamp_row(clipped, body_width) + "\n", style=label_style)
        if show_overflow:
            indicators = [f"↑ {above} more above"] if above else []
            if below:
                indicators.append(f"↓ {below} more below")
            text.append(clamp_row(" · ".join(indicators), body_width) + "\n", style=style)

        return frame_overlay_panel(
            text,
            title=self.title,
            width=width,
            styles=resolved,
            panel_box=panel_box,
            border_slot=tone_slot or "accent",
            border_color=fg,
            border_bg=bg,
            max_rows=max_rows,
        )


class InteractiveAsk:
    """Interactive Ask dialog collecting answers for one model-initiated AskRequest."""

    def __init__(self, request: AskRequest, *, revision_id: str = "") -> None:
        self.request = request
        self.revision_id = revision_id
        self.request_id = request.request_id
        self.title = request.title
        self.questions = request.questions
        self.active_index = 0
        self.scroll_offset = 0
        self.values: dict[str, AskValue] = {}
        self.multiselect_focused_opt: dict[str, int] = {}
        self._cursors: dict[str, int] = {}
        self.validation_error: str | None = None
        self._context_views = tuple(parse_view_data(block.view_type, block.data) for block in request.context)
        self._reading_context = False
        self._context_scroll = 0
        self._context_max_scroll = 0
        self._context_page_rows = 1

        for q in self.questions:
            if isinstance(q, AskMultiSelect):
                recommended_index = next((index for index, option in enumerate(q.options) if option.recommended), None)
                self.values[q.name] = [q.options[recommended_index].id] if recommended_index is not None else []
                self.multiselect_focused_opt[q.name] = recommended_index if recommended_index is not None else 0
            elif q.options:
                recommended = next((option for option in q.options if option.recommended), None)
                if recommended is not None:
                    self.values[q.name] = recommended.id

    def _selections(self, name: str) -> list[str]:
        """The current multi-select ids; a malformed draft degrades to none."""
        value = self.values.get(name)
        return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []

    def handle_key(self, key: Key) -> AskAnswered | AskCancelled | None:
        if self._reading_context:
            if key.name in ("esc", "ctrl+o"):
                self._reading_context = False
            elif (
                offset := scroll_offset_for_key(key.name, self._context_scroll, self._context_max_scroll, page_rows=self._context_page_rows)
            ) is not None:
                self._context_scroll = offset
            # Reading evidence cannot select/submit/cancel an answer.
            return None
        if key.name == "ctrl+o":
            self._reading_context = True
            self._context_scroll = 0
            return None
        self.validation_error = None
        current_question = self.questions[self.active_index] if self.questions else None
        multiline = isinstance(current_question, FormField) and current_question.options is None and current_question.field_type == "multiline"
        if key.name == "tab" or (key.name == "down" and not multiline):
            if self.questions:
                self.active_index = (self.active_index + 1) % len(self.questions)
            return None
        if key.name == "shift+tab" or (key.name == "up" and not multiline):
            if self.questions:
                self.active_index = (self.active_index - 1) % len(self.questions)
            return None
        if key.name == "esc":
            return AskCancelled(request_id=self.request_id)
        if key.name in ("ctrl+s", "ctrl+enter"):
            return self._submit()

        if not self.questions:
            return None

        current = self.questions[self.active_index]
        name = current.name

        if isinstance(current, AskMultiSelect):
            if not current.options:
                if key.name == "enter":
                    if self.active_index == len(self.questions) - 1:
                        return self._submit()
                    self.active_index += 1
                return None
            opt_idx = self.multiselect_focused_opt.get(name, 0) % len(current.options)
            if key.name in ("left", "h"):
                self.multiselect_focused_opt[name] = (opt_idx - 1) % len(current.options)
                return None
            if key.name in ("right", "l"):
                self.multiselect_focused_opt[name] = (opt_idx + 1) % len(current.options)
                return None
            if key.name in ("space", "x"):
                chosen = self._selections(name)
                opt_id = current.options[opt_idx].id
                if opt_id in chosen:
                    chosen.remove(opt_id)
                else:
                    chosen.append(opt_id)
                self.values[name] = chosen
                return None
            if key.name == "enter":
                if self.active_index == len(self.questions) - 1:
                    return self._submit()
                self.active_index += 1
                return None
            return None

        ftype = current.field_type
        val = self.values.get(name, "")
        if current.options is not None:
            options = [option.id for option in current.options]
            if options and key.name in ("left", "right", "space"):
                index = options.index(val) if isinstance(val, str) and val in options else (-1 if key.name != "left" else 0)
                self.values[name] = options[(index + (-1 if key.name == "left" else 1)) % len(options)]
                return None
            if key.name != "enter":
                return None

        if ftype == "boolean":
            if key.name in ("space", "enter"):
                self.values[name] = not bool(self.values.get(name, False))
            return None

        if key.name == "enter" and ftype != "multiline":
            if self.active_index == len(self.questions) - 1:
                return self._submit()
            self.active_index += 1
            return None

        value = "" if val is None else str(val)
        cursor = min(self._cursors.get(name, len(value)), len(value))
        new_value, cursor, changed = _edit_text_draft(value, cursor, key, multiline=multiline)
        self._cursors[name] = cursor
        if changed:
            self.values[name] = new_value
        return None

    def _submit(self) -> AskAnswered | None:
        for q in self.questions:
            if isinstance(q, AskMultiSelect):
                chosen = self._selections(q.name)
                if q.required and not chosen:
                    self.validation_error = f"'{q.label}' requires at least 1 selection"
                    return None
                if len(chosen) < q.min_selections:
                    self.validation_error = f"'{q.label}' requires at least {q.min_selections} selections"
                    return None
                if q.max_selections is not None and len(chosen) > q.max_selections:
                    self.validation_error = f"'{q.label}' allows at most {q.max_selections} selections"
                    return None
            else:
                val = self.values.get(q.name)
                if q.required and (val is None or val == ""):
                    self.validation_error = f"'{q.label}' is required"
                    return None
        return AskAnswered(request_id=self.request_id, values=self.values)

    def _time_limit(self) -> str | None:
        if (timeout := self.request.timeout_ms) is None:
            return None
        seconds, milliseconds = divmod(timeout, 1000)
        duration = f"{seconds}.{milliseconds:03d}".rstrip("0") if milliseconds else str(seconds)
        # A configured request-relative budget, never a client-clock countdown.
        return f"Time limit: {duration}s from request"

    def _context_rows(self, width: int, styles: Styles) -> list[Text]:
        rows: list[Text] = []
        for data in self._context_views:
            rendered = render_static_view(data, width, styles)
            if rendered is None:
                # AskContextKind accepts static views only. No action dispatch.
                rows.append(Text("Unsupported question context", style=styles.style("error")))
            else:
                rows.extend(Text.from_ansi(row) for row in rendered)
        for reference in self.request.media:
            label = f"[{reference.media_type}, {reference.bytes} bytes: {reference.uri}]"
            rows.extend(Text(row, style=styles.style("dim")) for row in _wrap_display_line(label, width)[0])
        return rows

    def _render_context(self, width: int, body_width: int, styles: Styles, *, panel_box: rich_box.Box | None, max_rows: int | None) -> list[str]:
        rows = self._context_rows(body_width, styles)
        # Details also expose a complete question and option labels whose
        # focused preview may be taller than the terminal. No action can run.
        current = self.questions[self.active_index]
        selected = self.values.get(current.name)
        chosen = self._selections(current.name) if isinstance(current, AskMultiSelect) else [selected] if isinstance(selected, str) else []
        rows.extend(Text(row, style=styles.style("accent", bold=True)) for row in _wrap_display_line(current.label, body_width)[0])
        for option in current.options or ():
            marker = "[x]" if option.id in chosen else "[ ]"
            suffix = " (recommended)" if option.recommended else ""
            rows.extend(Text(row, style=styles.style("text")) for row in _wrap_display_line(f"{marker} {option.label}{suffix}", body_width)[0])
        time_limit = self._time_limit()
        hint = "↑/↓ PgUp/PgDn scroll · Esc back"
        header = [row for row in _wrap_display_line(hint, body_width)[0] if row]
        if time_limit:
            header.insert(0, time_limit)
        room = max(1, max_rows - (2 if panel_box is not None else 1) - len(header) - 1) if max_rows is not None else max(1, len(rows))
        self._context_page_rows = room
        self._context_max_scroll = max(0, len(rows) - room)
        self._context_scroll = min(self._context_scroll, self._context_max_scroll)
        window = rows[self._context_scroll : self._context_scroll + room]
        text = Text(no_wrap=True, overflow="crop")
        for line in header:
            text.append(clamp_row(line, body_width) + "\n", style=styles.style("dim"))
        for row in window:
            text.append(row)
            text.append("\n")
        text.append(f"Lines {min(self._context_scroll + 1, len(rows))}–{self._context_scroll + len(window)}/{len(rows)}", style=styles.style("dim"))
        return frame_overlay_panel(
            text, title="Question details", width=width, styles=styles, panel_box=panel_box, border_slot="accent", max_rows=max_rows
        )

    def render_rows(
        self,
        width: int,
        styles: Styles | None = None,
        *,
        panel_box: rich_box.Box | None = None,
        max_rows: int | None = None,
    ) -> list[str]:
        resolved = _styles_arg(styles)
        rail_width = cell_len(resolved.symbol("rail") or "▎") + int(width >= 3)
        body_width = max(1, width - (4 if panel_box is not None else rail_width))
        if self._reading_context:
            return self._render_context(width, body_width, resolved, panel_box=panel_box, max_rows=max_rows)
        body: list[Text] = []
        focus_row = 0
        focus_end = 0

        def append(value: str, slot: str = "text", *, bold: bool = False) -> None:
            for line in value.split("\n"):
                for row in _wrap_display_line(line, body_width)[0]:
                    body.append(Text(clamp_row(row, body_width), style=resolved.style(slot, bold=bold)))

        body.extend(self._context_rows(body_width, resolved))
        for i, q in enumerate(self.questions):
            active = i == self.active_index
            if active:
                focus_row = len(body)
                focus_end = focus_row
            append(f"{'> ' if active else '  '}{q.label}{'*' if q.required else ''}:", "accent" if active else "dim", bold=active)
            if isinstance(q, AskMultiSelect) or (q.options is not None):
                if isinstance(q, AskMultiSelect):
                    chosen = self._selections(q.name)
                    focused = self.multiselect_focused_opt.get(q.name, 0)
                else:
                    raw = self.values.get(q.name)
                    chosen = [raw] if isinstance(raw, str) else []
                    focused = next((j for j, option in enumerate(q.options or ()) if option.id == raw), -1)
                if q.options:
                    for j, option in enumerate(q.options):
                        option_active = active and j == focused
                        if option_active:
                            focus_row = len(body)
                        marker = "[x]" if option.id in chosen else "[ ]"
                        suffix = " (recommended)" if option.recommended else ""
                        append(
                            f"{'> ' if option_active else '  '}{marker} {option.label}{suffix}",
                            "warning" if option_active else "dim",
                            bold=option_active,
                        )
                        if option_active:
                            focus_end = len(body) - 1
                else:
                    append("(no options)", "dim")
                if isinstance(q, AskMultiSelect) and q.context:
                    append(q.context, "dim")
            elif q.field_type == "boolean":
                raw = self.values.get(q.name)
                if active:
                    focus_end = len(body)
                append("[X] True" if raw is True else "[ ] False" if raw is False else "[ ] (unset)", "warning" if active else "dim")
            else:
                raw = self.values.get(q.name)
                value = "" if raw is None else str(raw)
                if active:
                    cursor = min(self._cursors.get(q.name, len(value)), len(value))
                    rows, caret_row = _form_value_rows(value, cursor, body_width)
                    focus_row = len(body) + caret_row
                    focus_end = focus_row
                    body.extend(Text(clamp_row(row, body_width), style=resolved.style("warning")) for row in rows)
                else:
                    append(value, "dim")

        # Reserve the footer *before* clipping questions. Its key hints describe
        # the active control, not a second keymap or hidden overflow region.
        current = self.questions[self.active_index] if self.questions else None
        hints = ["Ctrl+S submit · Esc cancel"]
        hints.append("Ctrl+O details")
        if len(self.questions) > 1:
            hints.append("Tab/Shift+Tab question")
        if isinstance(current, AskMultiSelect):
            hints.append("←/→ focus · Space toggle")
        elif current and current.options is not None:
            hints.append("←/→ select")
        elif current and current.field_type == "boolean":
            hints.append("Space toggle")
        elif current:
            hints.append("←/→ Home/End edit")
            if current.field_type == "multiline":
                hints.append("↑/↓ line · Enter newline")
        errors = _wrap_display_line(self.validation_error, body_width)[0] if self.validation_error else []
        header: list[str] = []
        if (time_limit := self._time_limit()) is not None:
            header.append(time_limit)
        header.append(self.title)
        if current:
            header.append(f"{self.active_index + 1}/{len(self.questions)} · {current.label}")
        footer = [row for hint in hints for row in _wrap_display_line(hint, body_width)[0] if row]
        # Very short regions always show the active input and submit/cancel.
        if max_rows is not None:
            available = max(1, max_rows - (2 if panel_box is not None else 1))
            header = header[: max(0, available - 3)]
            errors = errors[: max(0, available - len(header) - 3)]
            footer = footer[: max(0, available - len(header) - len(errors) - 1)]
            room = max(1, available - len(header) - len(errors) - len(footer))
            if len(body) > room:
                # A single compact scroll indicator leaves the selected option
                # or caret row present even if a preceding option takes many lines.
                visible_rows = max(1, room - int(room >= 2))
                last_focus = min(focus_end, focus_row + visible_rows - 1)
                offset = min(max(0, last_focus - visible_rows + 1), max(0, len(body) - visible_rows))
                if self.scroll_offset <= focus_row <= last_focus < self.scroll_offset + visible_rows:
                    offset = min(self.scroll_offset, max(0, len(body) - visible_rows))
                self.scroll_offset = offset
                window = body[offset : offset + visible_rows]
                if room >= 2:
                    more = f"↑ {offset} above · ↓ {len(body) - offset - len(window)} below"
                    window.append(Text(clamp_row(more, body_width), style=resolved.style("dim")))
                body = window
            else:
                self.scroll_offset = 0

        text = Text(no_wrap=True, overflow="crop")
        for line in header:
            text.append(
                clamp_row(escape_terminal_controls(line, preserve_newlines=False), body_width) + "\n", style=resolved.style("accent", bold=True)
            )
        for line in errors:
            text.append(clamp_row(line, body_width) + "\n", style=resolved.style("error", bold=True))
        for row in body:
            text.append(row)
            text.append("\n")
        for line in footer:
            text.append(clamp_row(line, body_width) + "\n", style=resolved.style("dim"))
        return frame_overlay_panel(
            text, title="Interactive Ask", width=width, styles=resolved, panel_box=panel_box, border_slot="accent", max_rows=max_rows
        )
