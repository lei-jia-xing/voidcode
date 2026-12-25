"""Tool call, active tool live progress, and tool result card renderers."""

from __future__ import annotations

import json
from collections.abc import Mapping

from rich.text import Text

from voidcode.sdk._tool_outputs import content_part_text
from voidcode.sdk.icons import Icon
from voidcode.sdk.json_values import json_wire_value
from voidcode.sdk.tools import (
    TOOL_OUTPUT_BYTES,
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
    ToolSuccess,
)
from voidcode.sdk.views import TableViewData

from ._diff_render import _render_diff_body, _styles_arg
from .formatting import NoticeTone, tone_slot
from .styles import Styles, render_icon
from .term import clamp_row, escape_terminal_controls, render_lines

_TOOL_RESULT_JSON_MEDIA_TYPE = "application/vnd.voidcode.tool-result+json"
_EDIT_ENTRY_KEYS: frozenset[str] = frozenset({"range", "newText", "oldString", "newString"})


def _is_diff_edit_list(value: object) -> bool:
    return (
        isinstance(value, (list, tuple))
        and bool(value)
        and all(isinstance(item, Mapping) and any(key in item for key in _EDIT_ENTRY_KEYS) for item in value)
    )


def _omit_redundant_diff_args(wire: Mapping[str, object]) -> Mapping[str, object]:
    omit: set[str] = set()
    if "oldString" in wire and "newString" in wire:
        omit.add("oldString")
        omit.add("newString")
    if "edits" in wire and _is_diff_edit_list(wire["edits"]):
        omit.add("edits")
    if not omit:
        return wire
    return {key: value for key, value in wire.items() if key not in omit}


def _has_expandable_result_reference(result: ToolResult) -> bool:
    ref = result.result_reference
    if ref is None:
        return False
    bounds = result.output.bounds
    if bounds.truncated or bounds.partial or bounds.reference is not None:
        return True
    if ref.media_type != _TOOL_RESULT_JSON_MEDIA_TYPE:
        return True
    return ref.bytes > TOOL_OUTPUT_BYTES


def _format_line_range(first: int, last: int, total: int | None, *, truncated: bool = False) -> str:
    range_text = f"line {first}" if first == last else f"lines {first}–{last}"
    summary = f"{range_text} of {total}" if total is not None else range_text
    return f"{summary} (truncated)" if truncated else summary


def _quiet_read_summary(result: ToolSuccess[ToolBody]) -> str | None:
    if len(result.coverage) == 1:
        obs = result.coverage[0]
        if obs.whole_file:
            return "1 line" if obs.line_count == 1 else f"{obs.line_count} lines"
        if obs.lines:
            total = obs.line_count if obs.line_count > 0 else None
            return _format_line_range(obs.lines[0], obs.lines[-1], total, truncated=obs.clipped)
    if result.body is None:
        return None
    payload = result.body.as_payload()
    if payload.get("type") != "file":
        return None
    raw_lines = payload.get("lines")
    line_count = payload.get("line_count")
    total = line_count if type(line_count) is int and line_count >= 0 else None
    truncated = payload.get("truncated") is True
    partial = payload.get("partial") is True
    if not isinstance(raw_lines, (list, tuple)):
        return None
    line_numbers: list[int] = []
    for entry in raw_lines:
        if not isinstance(entry, Mapping):
            return None
        line_no = entry.get("line")
        if type(line_no) is not int or line_no < 1:
            return None
        line_numbers.append(line_no)
    if not line_numbers:
        return "0 lines" if total == 0 else None
    first, last = line_numbers[0], line_numbers[-1]
    if not truncated and not partial and first == 1 and total is not None and len(line_numbers) == total:
        return "1 line" if total == 1 else f"{total} lines"
    return _format_line_range(first, last, total, truncated=truncated)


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
        filtered = _omit_redundant_diff_args(wire)
        if not filtered:
            return "", False
        tokens: list[str] = []
        shortened = False
        for key, value in filtered.items():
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
            rows.append(clamp_row(resolved.fg("dim", "… shortened"), width))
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
    *,
    phase: str | None = None,
    current: int | None = None,
    total: int | None = None,
    tone: NoticeTone | None = None,
) -> list[str]:
    """Active tool or command in the Live region: 1-row header (+ phase/progress) + allocated tail rows."""
    resolved = _styles_arg(styles)
    glyph = render_icon(icon)
    spin = f"{spinner} " if spinner else ""
    elapsed = f" [{elapsed_seconds:.1f}s]"
    header = Text()
    header.append(spin, style=resolved.style("spinner"))
    if glyph:
        header.append(f"{glyph} ", style=resolved.style("tool_icon"))
    header.append(escape_terminal_controls(name), style=resolved.style("tool", bold=True))
    if phase:
        phase_slot = tone_slot(tone) if tone is not None else "dim"
        header.append(" · ", style=resolved.style("dim"))
        header.append(escape_terminal_controls(phase), style=resolved.style(phase_slot))
    if current is not None and total is not None and total > 0:
        ratio = max(0.0, min(1.0, current / total))
        bar_width = 10
        filled = round(ratio * bar_width)
        header.append(" ", style=resolved.style("dim"))
        header.append("━" * filled, style=resolved.style("progress_fill"))
        header.append("─" * (bar_width - filled), style=resolved.style("progress_track"))
        header.append(f" {current}/{total}", style=resolved.style("dim"))
    elif current is not None:
        header.append(f" ({current})", style=resolved.style("dim"))
    header.append(elapsed, style=resolved.style("dim"))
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


def _content_part_has_reference(part: ContentPart) -> bool:
    if isinstance(part, (MediaPart, JsonPart)):
        return True
    return isinstance(part, (TextPart, TablePart)) and part.reference is not None


def _render_composite_parts(parts: tuple[ContentPart, ...], width: int, styles: Styles) -> tuple[list[str], bool]:
    """Render ordered composite parts using real tables for ``TablePart`` and SDK text for others."""
    rows: list[str] = []
    artifact_available = False
    panel_bg = styles.surface_bg("panel")
    for idx, part in enumerate(parts):
        artifact_available = artifact_available or _content_part_has_reference(part)
        if idx > 0 and rows:
            rows.append("")
        if isinstance(part, TablePart):
            from .view_renderers import render_table

            if part.presentation:
                rows.extend(
                    render_lines(
                        Text(escape_terminal_controls(part.presentation, preserve_newlines=True), style=styles.style("dim")),
                        width,
                        theme=styles.rich_theme(),
                        color_system=styles.color_system,
                    )
                )
            rows.extend(render_table(TableViewData(columns=part.columns, rows=part.rows), width, styles))
            if part.total_rows is not None and part.total_rows > len(part.rows):
                if part.reference is None:
                    raise ValueError("truncated table requires a reference")
                rows.append(styles.fg("dim", f"[showing {len(part.rows)}/{part.total_rows} rows; full table: {part.reference.uri}]"))
            continue
        if isinstance(part, MediaPart):
            mime_text = part.mime
            label = "Image" if mime_text.startswith("image/") else "Audio" if mime_text.startswith("audio/") else "Media"
            rendered_text = f"[{label}: {mime_text}, {part.reference.bytes} bytes, {part.reference.uri}] {part.presentation}"
        else:
            rendered_text = content_part_text(part)
        if rendered_text:
            rows.extend(
                render_lines(
                    Text(
                        escape_terminal_controls(rendered_text, preserve_newlines=True, preserve_tabs=True),
                        style=styles.style("dim", background=panel_bg),
                    ),
                    width,
                    theme=styles.rich_theme(),
                    color_system=styles.color_system,
                )
            )
    return rows, artifact_available


def render_tool_result(
    result: ToolResult,
    width: int,
    styles: Styles | None = None,
    *,
    interrupted: bool = False,
    sequence: int | None = None,
) -> list[str]:
    """Render tool results declaratively: plugin ``display`` card first, else typed output + diff."""
    resolved = _styles_arg(styles)
    failed = interrupted or isinstance(result, ToolFailure)
    rows: list[str] = []
    output = result.output
    artifact_available = _has_expandable_result_reference(result)
    quiet_success = not failed and not isinstance(output, CompositeOutput) and output.presentation == "" and result.display is None
    if quiet_success:
        diff_rows = _render_diff_body(result.body, width, resolved)
        if diff_rows:
            return diff_rows
        if isinstance(result, ToolSuccess):
            read_summary = _quiet_read_summary(result)
            if read_summary is not None:
                return [resolved.fg("dim", read_summary)]
        return []

    bounds = output.bounds
    flags = [name for name, value in (("truncated", bounds.truncated), ("partial", bounds.partial)) if value]
    artifact_available = artifact_available or bounds.reference is not None
    note = ", ".join([*flags, bounds.source] if bounds.source else flags)
    suffix = f"[{note}]" if note else ""

    display_handled = result.display is not None
    if result.display is not None:
        from .ui_layout import render_ui_view

        rows.extend(render_ui_view(result.display, width, resolved))

    body = ""
    composite_rows: list[str] = []
    if isinstance(output, TextOutput):
        body = output.presentation if output.presentation is not None else output.text
    elif isinstance(output, AttachmentOutput):
        body = f"[{output.mime}]" if output.presentation != "" else ""
    elif isinstance(output, EmptyOutput):
        body = output.presentation or ""
    elif isinstance(output, CompositeOutput):
        if display_handled:
            artifact_available = artifact_available or any(_content_part_has_reference(part) for part in output.parts)
        else:
            composite_rows, part_artifacts = _render_composite_parts(output.parts, width, resolved)
            artifact_available = artifact_available or part_artifacts
    else:
        raise ValueError(f"unsupported tool output: {type(output).__name__}")

    if failed:
        if composite_rows:
            rows.extend(composite_rows)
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
    elif not display_handled:
        if composite_rows:
            rows.extend(composite_rows)
        elif body:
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
        label = "Captured output" if bounds.partial or bounds.truncated else "Full output"
        hint = f"{label}: /output {sequence}" if sequence is not None and bounds.reference is not None else "Artifacts: Ctrl+O"
        rows.append(resolved.fg("dim", hint))
    if suffix:
        rows.append(resolved.fg("dim", suffix))
    return rows
