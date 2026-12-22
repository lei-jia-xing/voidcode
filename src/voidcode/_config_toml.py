"""Canonical TOML serialization and surgical table-field updates for ``voidcode.toml``."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping

__all__ = ["dumps_toml", "surgical_section_update"]

_TOML_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")
_TOML_ESCAPE_MAP = str.maketrans(
    {
        "\\": "\\\\",
        '"': '\\"',
        "\b": "\\b",
        "\t": "\\t",
        "\n": "\\n",
        "\f": "\\f",
        "\r": "\\r",
    }
)


def _toml_string(value: str) -> str:
    escaped = value.translate(_TOML_ESCAPE_MAP)
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in escaped):
        escaped = "".join(f"\\u{ord(ch):04x}" if ord(ch) < 0x20 or ord(ch) == 0x7F else ch for ch in escaped)
    return f'"{escaped}"'


def _toml_key(key: object) -> str:
    if not isinstance(key, str) or not key:
        raise ValueError("TOML keys must be non-empty strings")
    return key if _TOML_BARE_KEY.fullmatch(key) is not None else _toml_string(key)


def _toml_value(value: object) -> str:
    if value is None:
        raise ValueError("TOML does not support null values")
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("TOML does not support non-finite floats")
        return repr(value)
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, Mapping):
        return "{" + ", ".join(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in value.items()) + "}"
    raise ValueError(f"unsupported TOML value type: {type(value).__name__}")


def _write_toml_table(lines: list[str], path: tuple[str, ...], table: Mapping[str, object]) -> None:
    scalars: list[tuple[str, object]] = []
    subtables: list[tuple[str, Mapping[str, object]]] = []
    for key, value in table.items():
        if not isinstance(key, str) or not key:
            raise ValueError("TOML keys must be non-empty strings")
        if isinstance(value, Mapping):
            subtables.append((key, value))
        else:
            scalars.append((key, value))
    if path and (scalars or not subtables):
        if lines:
            lines.append("")
        lines.append("[" + ".".join(_toml_key(part) for part in path) + "]")
    for key, value in scalars:
        lines.append(f"{_toml_key(key)} = {_toml_value(value)}")
    for key, subtable in subtables:
        _write_toml_table(lines, (*path, key), subtable)


def dumps_toml(payload: Mapping[str, object]) -> str:
    """Serialize a configuration mapping cleanly to canonical TOML text."""
    if not isinstance(payload, Mapping):
        raise ValueError("config must be a table")
    lines: list[str] = []
    _write_toml_table(lines, (), payload)
    return ("\n".join(lines) + "\n") if lines else ""


def _split_inline_comment(line: str) -> tuple[str, str]:
    """Split a TOML line into ``(code, trailing_comment)``, preserving spacing before ``#``."""
    in_double = False
    in_single = False
    escape = False
    for idx, ch in enumerate(line):
        if in_double:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        elif ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "#":
            start = idx
            while start > 0 and line[start - 1] in (" ", "\t"):
                start -= 1
            return line[:start], line[start:]
    return line, ""


def _table_span_end(lines: list[str], start_idx: int) -> int:
    """Find the next TOML table header outside multiline arrays and quoted strings."""
    segment = r"(?:\"[^\"]+\"|'[^']+'|[A-Za-z0-9_.-]+)"
    table_header_re = re.compile(rf"^\s*\[\[?\s*{segment}(?:\s*\.\s*{segment})*\s*\]\]?\s*(?:#.*)?$")
    bracket_depth = 0
    multiline_delim: str | None = None
    for idx in range(start_idx, len(lines)):
        line = lines[idx]
        if multiline_delim is None and bracket_depth == 0 and table_header_re.match(line):
            return idx
        pos = 0
        length = len(line)
        in_double = False
        in_single = False
        escape = False
        while pos < length:
            if multiline_delim is not None:
                if multiline_delim == '"""' and escape:
                    escape = False
                    pos += 1
                    continue
                if multiline_delim == '"""' and line[pos] == "\\":
                    escape = True
                    pos += 1
                    continue
                if line.startswith(multiline_delim, pos):
                    multiline_delim = None
                    pos += 3
                    continue
                pos += 1
                continue
            ch = line[pos]
            if in_double:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_double = False
            elif in_single:
                if ch == "'":
                    in_single = False
            elif line.startswith('"""', pos):
                multiline_delim = '"""'
                pos += 3
                continue
            elif line.startswith("'''", pos):
                multiline_delim = "'''"
                pos += 3
                continue
            elif ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#":
                break
            elif ch == "[":
                bracket_depth += 1
            elif ch == "]" and bracket_depth > 0:
                bracket_depth -= 1
            pos += 1
    return len(lines)


def surgical_section_update(
    text: str,
    *,
    section_name: str,
    field: str,
    value: object,
    section_present: bool,
    field_present: bool,
) -> str:
    """Rewrite one ``section.field`` assignment in TOML text, preserving everything else.

    Only the canonical table shape (``[section]`` header, bare/quoted ``field =``
    line) is edited. A section/field that exists in the parsed payload but not in
    that shape (inline table, dotted keys) is refused visibly rather than mangled;
    the caller re-parses the result and refuses unless it equals the intended
    payload exactly, so an unhandled shape can never silently corrupt the file.
    """
    rendered = _toml_value(value)
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    header_re = re.compile(rf"^\s*\[\s*(?:\"{re.escape(section_name)}\"|'{re.escape(section_name)}'|{re.escape(section_name)})\s*\]\s*(?:#.*)?$")
    field_re = re.compile(rf"^(\s*)(?:\"{re.escape(field)}\"|'{re.escape(field)}'|{re.escape(field)})\s*=")
    header_idx = next((i for i, line in enumerate(lines) if header_re.match(line)), None)
    assignment = f"{_toml_key(field)} = {rendered}"
    if header_idx is None:
        if section_present:
            raise ValueError(f"[{section_name}] is not written as a table; convert it to table form before switching it from the TUI")
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"[{section_name}]")
        lines.append(assignment)
    else:
        span_end = _table_span_end(lines, header_idx + 1)
        target = next((i for i in range(header_idx + 1, span_end) if field_re.match(lines[i])), None)
        if target is not None:
            match = field_re.match(lines[target])
            assert match is not None
            _, trailing_comment = _split_inline_comment(lines[target])
            lines[target] = f"{match.group(1)}{assignment}{trailing_comment}"
        elif field_present:
            raise ValueError(
                f"[{section_name}] field {field!r} is not written as a plain assignment; convert it to table form before switching it from the TUI"
            )
        else:
            insert_at = span_end
            while insert_at > header_idx + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            lines.insert(insert_at, assignment)
    result = newline.join(lines)
    return result + newline if text.endswith(("\n", "\r")) else result
