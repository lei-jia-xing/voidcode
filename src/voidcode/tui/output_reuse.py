"""Output reuse: transcript copy picker (OSC 52) and Markdown/JSONL export."""

from __future__ import annotations

import difflib
import json
import os
import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from rich import box as rich_box
from rich.text import Text

from voidcode.sdk import ui
from voidcode.sdk.provider import ProviderMessage, ProviderTurnResult
from voidcode.sdk.tools import (
    CompositeOutput,
    EmptyOutput,
    TextOutput,
    ToolFailure,
    content_part_text,
    extract_diff_preview,
)
from voidcode.sdk.transcript import (
    TranscriptEntry,
    TranscriptRun,
    TranscriptTool,
    encode_transcript_entry,
)

from .attachments import format_bytes
from .keys import Key
from .picker import fuzzy_filter
from .styles import Styles
from .term import clamp_row, escape_terminal_controls, grapheme_spans, visible_width
from .term_clipboard import OSC52_MAX_RAW_BYTES
from .ui_layout import render_ui_node
from .view_outcomes import CopySnippetSelected, OverlayCancelled
from .view_overlays import frame_overlay_panel, move_list_index

__all__ = [
    "CopyableKind",
    "CopyableSnippet",
    "InteractiveCopyPicker",
    "export_transcript_jsonl",
    "export_transcript_markdown",
    "extract_copy_snippets",
    "extract_fenced_code_blocks",
    "parse_export_args",
    "write_transcript_export",
]

type CopyableKind = Literal["code", "diff", "message", "tool"]

_PAGE_STEP = 6
_PREVIEW_LINES = 6
_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})([^\n]*)$")

_KIND_BADGES: dict[CopyableKind, str] = {
    "code": "code",
    "diff": "diff",
    "message": "reply",
    "tool": "tool",
}


@dataclass(frozen=True, slots=True)
class CopyableSnippet:
    """One clean snippet extracted from committed transcript history."""

    kind: CopyableKind
    label: str
    text: str
    language: str | None = None
    sequence: int = 0
    byte_len: int = 0
    preview: str = ""


def _one_line_preview(text: str, *, max_chars: int = 48) -> str:
    collapsed = " ".join(escape_terminal_controls(text, preserve_tabs=False).split())
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max(1, max_chars - 1)] + "…"


def extract_fenced_code_blocks(markdown_text: str) -> tuple[tuple[str, str], ...]:
    """Extract non-empty fenced code blocks as ``(language, body)`` pairs."""
    if not markdown_text:
        return ()
    blocks: list[tuple[str, str]] = []
    fence_char: str | None = None
    fence_len = 0
    lang = "text"
    buf: list[str] = []

    for line in markdown_text.splitlines():
        if fence_char is None:
            match = _FENCE_OPEN_RE.match(line)
            if match is not None:
                marker, info = match.group(1), match.group(2).strip()
                fence_char = marker[0]
                fence_len = len(marker)
                lang = info.split()[0] if info else "text"
                buf = []
        else:
            stripped = line.strip()
            if stripped and len(stripped) >= fence_len and set(stripped) == {fence_char}:
                body = "\n".join(buf)
                if body.strip():
                    blocks.append((lang, body))
                fence_char = None
                fence_len = 0
                buf = []
            else:
                buf.append(line)
    if fence_char is not None and buf:
        body = "\n".join(buf)
        if body.strip():
            blocks.append((lang, body))
    return tuple(blocks)


def _extract_tool_diff(tool: TranscriptTool) -> tuple[str, str, int, int] | None:
    body = tool.result.body
    if body is not None:
        payload = body.as_payload()
        path = payload.get("path")
        diff_text = payload.get("diff")
        additions = payload.get("additions")
        deletions = payload.get("deletions")
        if isinstance(path, str) and path and isinstance(diff_text, str) and diff_text and type(additions) is int and type(deletions) is int:
            return path, diff_text, additions, deletions
    preview = extract_diff_preview(tool.call.arguments)
    if preview is None:
        return None
    diff_lines = list(
        difflib.unified_diff(
            preview.before.splitlines(keepends=True),
            preview.after.splitlines(keepends=True),
            fromfile=f"a/{preview.path}",
            tofile=f"b/{preview.path}",
        )
    )
    if not diff_lines:
        return None
    diff_text = "".join(diff_lines)
    additions = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    deletions = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    return preview.path, diff_text, additions, deletions


def _tool_plain_output(tool: TranscriptTool) -> str:
    result = tool.result
    output = result.output
    bodies: list[str] = []
    if isinstance(output, TextOutput):
        text = output.presentation if output.presentation else output.text
        if text:
            bodies.append(text)
    elif isinstance(output, EmptyOutput):
        if output.presentation:
            bodies.append(output.presentation)
    elif isinstance(output, CompositeOutput):
        for part in output.parts:
            text = content_part_text(part)
            if text:
                bodies.append(text)
    if isinstance(result, ToolFailure) and result.error:
        bodies.append(result.error)
    return "\n\n".join(bodies).strip()


def _make_snippet(
    *,
    kind: CopyableKind,
    label: str,
    text: str,
    language: str | None,
    sequence: int,
) -> CopyableSnippet:
    return CopyableSnippet(
        kind=kind,
        label=label,
        text=text,
        language=language,
        sequence=sequence,
        byte_len=len(text.encode("utf-8")),
        preview=_one_line_preview(text),
    )


def extract_copy_snippets(entries: Sequence[TranscriptEntry]) -> tuple[CopyableSnippet, ...]:
    """Extract clean code blocks, diffs, replies, and tool text newest-first."""
    snippets: list[CopyableSnippet] = []
    seen: set[tuple[CopyableKind, str]] = set()

    def add(snippet: CopyableSnippet) -> None:
        key = (snippet.kind, snippet.text)
        if key not in seen and snippet.text.strip():
            seen.add(key)
            snippets.append(snippet)

    for entry in reversed(entries):
        content = entry.content
        if isinstance(content, ProviderTurnResult):
            text = content.output or ""
        elif isinstance(content, ProviderMessage) and content.role == "assistant":
            text = content.content or ""
        elif isinstance(content, TranscriptTool):
            diff_info = _extract_tool_diff(content)
            if diff_info is not None:
                path, diff_text, additions, deletions = diff_info
                clean_path = escape_terminal_controls(path, preserve_tabs=False)
                add(
                    _make_snippet(
                        kind="diff",
                        label=f"{clean_path} (+{additions} -{deletions})",
                        text=diff_text,
                        language="diff",
                        sequence=entry.sequence,
                    )
                )
            else:
                tool_text = _tool_plain_output(content)
                if tool_text:
                    tool_name = escape_terminal_controls(content.call.tool_name or "tool", preserve_tabs=False)
                    add(
                        _make_snippet(
                            kind="tool",
                            label=f"{tool_name} · {_one_line_preview(tool_text, max_chars=36)}",
                            text=tool_text,
                            language="text",
                            sequence=entry.sequence,
                        )
                    )
            continue
        else:
            continue

        for lang, code_body in extract_fenced_code_blocks(text):
            line_count = len(code_body.splitlines())
            add(
                _make_snippet(
                    kind="code",
                    label=f"{lang} ({line_count}L) · {_one_line_preview(code_body, max_chars=32)}",
                    text=code_body,
                    language=lang,
                    sequence=entry.sequence,
                )
            )
        if text.strip():
            add(
                _make_snippet(
                    kind="message",
                    label=f"reply ({len(text)}c) · {_one_line_preview(text, max_chars=36)}",
                    text=text,
                    language="markdown",
                    sequence=entry.sequence,
                )
            )

    return tuple(snippets)


def _preview_node(snippet: CopyableSnippet, *, max_lines: int = _PREVIEW_LINES, max_line_chars: int = 400) -> ui.UiNode:
    lines = snippet.text.splitlines()
    clipped_lines = [line if len(line) <= max_line_chars else f"{line[: max_line_chars - 1]}…" for line in lines[:max_lines]]
    clipped = "\n".join(clipped_lines)
    if len(lines) > max_lines:
        clipped = f"{clipped}\n… (+{len(lines) - max_lines} more lines)"
    if snippet.kind in ("code", "diff"):
        content_node: ui.UiNode = ui.code(clipped, language=snippet.language or "text")
    else:
        content_node = ui.text(clipped, wrap="word", highlight="dim")
    return ui.panel(content_node, title=f"Preview · #{snippet.sequence}", padding=0)


class InteractiveCopyPicker:
    """Filterable snippet browser copying clean raw content to OSC 52 on Enter."""

    def __init__(self, snippets: Sequence[CopyableSnippet]) -> None:
        self.title = "Copy Output (/copy)"
        self.revision_id = ""
        self.entries = tuple(snippets)
        self.filter = ""
        self.selected_index = 0

    @property
    def filtered_entries(self) -> tuple[CopyableSnippet, ...]:
        return fuzzy_filter(
            self.entries,
            self.filter,
            lambda item: (item.label, item.kind, item.language or "", item.preview),
        )

    @property
    def hovered_snippet(self) -> CopyableSnippet | None:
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

    def handle_key(self, key: Key) -> CopySnippetSelected | OverlayCancelled | None:
        if key.name == "esc":
            if self.filter:
                self.filter = ""
                self._clamp_selection()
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
                self._clamp_selection()
            return None
        if key.name == "backspace":
            if self.filter:
                spans = grapheme_spans(self.filter)
                self.filter = self.filter[: spans[-1][0]] if spans else ""
                self._clamp_selection()
            return None
        if key.name == "enter":
            snippet = self.hovered_snippet
            return CopySnippetSelected(text=snippet.text, label=snippet.label, byte_len=snippet.byte_len) if snippet is not None else None
        if key.text and not key.name.startswith("ctrl+") and not key.name.startswith("alt+"):
            self.filter += key.text
            self._clamp_selection()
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

        hovered = self.hovered_snippet
        max_preview_rows = max(0, max_rows // 3)
        raw_preview_rows = (
            render_ui_node(_preview_node(hovered), inner, resolved, panel_box=panel_box)
            if hovered is not None and max_rows >= 14 and max_preview_rows >= 3
            else []
        )
        preview_rows = raw_preview_rows[:max_preview_rows]
        # Reserve rows: top border + header + filter/hint + bottom border + preview
        list_budget = max(3, max_rows - 4 - len(preview_rows))
        visible = list_budget if len(filtered) <= list_budget else max(1, list_budget - 2)
        start = max(0, min(self.selected_index, max(0, len(filtered) - visible)))
        end = min(len(filtered), start + visible)

        cursor_glyph = resolved.symbol("nav.cursor") or "❯"
        text = Text()
        text.append(f"Snippets ({len(filtered)}/{len(self.entries)}):\n", style=resolved.style("title", bold=True))
        if start > 0:
            text.append(f"  ↑ {start} more\n", style=resolved.style("dim"))
        for idx in range(start, end):
            entry = filtered[idx]
            selected = idx == self.selected_index
            gutter = f" {cursor_glyph} " if selected else "   "
            kind_tag = f"[{_KIND_BADGES[entry.kind]}] "
            size_note = f" · {format_bytes(entry.byte_len)}"
            if entry.byte_len > OSC52_MAX_RAW_BYTES:
                size_note += " [>OSC52]"
            room = max(1, inner - visible_width(gutter) - visible_width(kind_tag) - visible_width(size_note))
            label_clean = escape_terminal_controls(entry.label, preserve_tabs=False)
            if visible_width(label_clean) > room:
                label_clean = clamp_row(label_clean, max(1, room - 1)) + "…"
            line = Text(gutter, style=resolved.style("selection" if selected else "dim", bold=selected))
            line.append(kind_tag, style=resolved.style("accent" if not selected else "selection", bold=True))
            line.append(label_clean, style=resolved.style("selection" if selected else "text", bold=selected))
            line.append(size_note, style=resolved.style("warning" if entry.byte_len > OSC52_MAX_RAW_BYTES else "dim"))
            text.append(line)
            text.append("\n")
        if end < len(filtered):
            text.append(f"  ↓ {len(filtered) - end} more\n", style=resolved.style("dim"))
        if not filtered:
            text.append(f"  No snippets matching {escape_terminal_controls(self.filter)!r}.\n", style=resolved.style("dim"))
        if preview_rows:
            text.append_text(Text.from_ansi("\n".join(preview_rows)))
            text.append("\n")
        hint = f"Filter: {escape_terminal_controls(self.filter)}" if self.filter else "Type to filter · ↑/↓ preview · Enter copy · Esc"
        text.append(clamp_row(hint, inner), style=resolved.style("dim"))
        return frame_overlay_panel(text, title=self.title, width=width, styles=resolved, panel_box=panel_box, max_rows=max_rows)


def _markdown_fence(text: str, lang: str) -> str:
    longest = 2
    run = 0
    for ch in text:
        if ch == "`":
            run += 1
            if run > longest:
                longest = run
        else:
            run = 0
    fence = "`" * (longest + 1)
    return f"{fence}{lang}\n{text}\n{fence}"


def export_transcript_markdown(session_id: str, entries: Sequence[TranscriptEntry]) -> str:
    """Render committed ``TranscriptEntry`` history as portable Markdown."""
    sections: list[str] = [f"# Session `{session_id}`"]
    for entry in entries:
        content = entry.content
        if isinstance(content, ProviderMessage):
            if content.role == "system":
                continue
            heading = "## User" if content.role == "user" else "## Assistant"
            parts = [heading]
            if content.images:
                parts.append(" ".join(f"`[image: {img.media_type}]`" for img in content.images))
            if content.content and content.content.strip():
                parts.append(content.content.rstrip())
            if len(parts) > 1:
                sections.append("\n\n".join(parts))
        elif isinstance(content, ProviderTurnResult):
            parts = ["## Assistant"]
            if isinstance(content.reasoning, str) and content.reasoning.strip():
                reasoning = content.reasoning.rstrip().replace("</details>", "&lt;/details&gt;")
                parts.append(f"<details>\n<summary>Thinking ({len(content.reasoning)} chars)</summary>\n\n{reasoning}\n\n</details>")
            if isinstance(content.output, str) and content.output.strip():
                parts.append(content.output.rstrip())
            if len(parts) > 1:
                sections.append("\n\n".join(parts))
        elif isinstance(content, TranscriptTool):
            tool_name = content.call.tool_name or "tool"
            status_suffix = " (interrupted)" if content.interrupted else " (failed)" if isinstance(content.result, ToolFailure) else ""
            block = [f"### Tool `{tool_name}`{status_suffix}"]
            diff_info = _extract_tool_diff(content)
            if diff_info is not None:
                path, diff_text, additions, deletions = diff_info
                block.append(f"Diff `{path}` (+{additions} -{deletions}):\n\n{_markdown_fence(diff_text.rstrip(), 'diff')}")
            else:
                text = _tool_plain_output(content)
                if text:
                    block.append(_markdown_fence(text, "text"))
            sections.append("\n\n".join(block))
        elif isinstance(content, TranscriptRun) and content.status != "completed":
            detail = content.error or content.reason or content.status
            sections.append(f"> Run {content.status}: {detail}")
    return "\n\n".join(sections) + "\n"


def export_transcript_jsonl(entries: Sequence[TranscriptEntry]) -> str:
    """Serialize committed ``TranscriptEntry`` history as UTF-8 JSONL."""
    lines = [json.dumps(encode_transcript_entry(entry), ensure_ascii=False) for entry in entries]
    return "\n".join(lines) + ("\n" if lines else "")


def parse_export_args(raw: str) -> tuple[Literal["markdown", "jsonl"], str | None]:
    """Parse ``/export [md|markdown|jsonl] [path]`` strictly."""
    stripped = raw.strip()
    if not stripped:
        return "markdown", None
    try:
        tokens = shlex.split(stripped)
    except ValueError as exc:
        raise ValueError(f"invalid /export arguments: {exc}") from exc
    if not tokens:
        return "markdown", None
    if len(tokens) > 2:
        raise ValueError("usage: /export [md|markdown|jsonl] [path]")
    first = tokens[0]
    lowered = first.casefold()
    if len(tokens) == 1:
        if lowered in ("md", "markdown"):
            return "markdown", None
        if lowered == "jsonl":
            return "jsonl", None
        if "\x00" in first:
            raise ValueError("export path cannot contain NUL bytes")
        if lowered.endswith(".jsonl"):
            return "jsonl", first
        if lowered.endswith((".md", ".markdown")):
            return "markdown", first
        if any(sep in first for sep in ("/", "\\", ".")):
            return "markdown", first
        raise ValueError(f"unsupported export format {first!r}; expected md, markdown, or jsonl")
    second = tokens[1]
    if not second or "\x00" in second:
        raise ValueError("export path must be a non-empty path without NUL bytes")
    if lowered in ("md", "markdown"):
        return "markdown", second
    if lowered == "jsonl":
        return "jsonl", second
    raise ValueError(f"unsupported export format {first!r}; expected md, markdown, or jsonl")


def _write_exclusive(path: Path, data: bytes) -> None:
    if path.is_symlink():
        raise ValueError(f"export refused: target is a symlink ({path})")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        view = memoryview(data)
        written = 0
        while written < len(data):
            written += os.write(fd, view[written:])
    finally:
        os.close(fd)


def write_transcript_export(
    content: str,
    *,
    session_id: str,
    fmt: Literal["markdown", "jsonl"],
    base_dir: Path,
    target_path: str | None,
) -> tuple[Path, int]:
    """Write exported transcript atomically without overwriting existing files."""
    data = content.encode("utf-8")
    if target_path is not None:
        raw_path = Path(target_path).expanduser()
        dest = raw_path if raw_path.is_absolute() else (base_dir / raw_path)
        try:
            _write_exclusive(dest, data)
        except FileExistsError as exc:
            raise ValueError(f"export refused: target already exists ({dest})") from exc
        return dest, len(data)

    short_sid = re.sub(r"[^a-zA-Z0-9._-]", "_", session_id[:8] or "session")
    stamp = datetime.now(tz=UTC).strftime("%Y%m%d-%H%M%S")
    ext = "jsonl" if fmt == "jsonl" else "md"
    for suffix_idx in range(100):
        suffix = "" if suffix_idx == 0 else f"-{suffix_idx + 1}"
        candidate = base_dir / f"voidcode-{short_sid}-{stamp}{suffix}.{ext}"
        try:
            _write_exclusive(candidate, data)
            return candidate, len(data)
        except FileExistsError:
            continue
    raise ValueError("export could not allocate a unique filename")
