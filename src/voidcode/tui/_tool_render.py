"""Tool call, active tool live progress, and tool result card renderers."""

from __future__ import annotations

import json
from collections.abc import Mapping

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

from ._diff_render import _render_diff_body, _styles_arg
from .styles import Styles, render_icon
from .term import clamp_row, escape_terminal_controls, render_lines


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
