"""Shared tone, prefix, padding, and receipt formatting for the TUI.

One implementation per rule: notices, run status, command receipts, and the
footer all use the same tone vocabulary; width math delegates to ``term``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from enum import StrEnum
from typing import Final, Literal

from voidcode.config import NON_REMAPPABLE_EDITOR_KEYS
from voidcode.sdk._client_common import HealthModel
from voidcode.sdk._client_run_models import QueuedFollowup
from voidcode.sdk.commands import CommandDescriptor, CommandResult
from voidcode.sdk.services import NoticeLevel
from voidcode.sdk.views import PluginViewDescriptor

from .styles import Styles
from .term import clamp_row, escape_terminal_controls, visible_width, wrap_plain

type NoticeTone = NoticeLevel


class StatusLineKind(StrEnum):
    """Why the status line is showing; branch on this, never on its text."""

    NOTICE = "notice"
    LOADING = "loading"
    FOLLOWUP_QUEUED = "followup_queued"
    CONNECTION = "connection"


TONE_PREFIX: dict[NoticeTone | str, str] = {"warning": "Warning: ", "error": "Error: "}
TONE_SLOT: dict[NoticeTone | str, str] = {
    "info": "accent",
    "success": "success",
    "ok": "success",
    "warning": "warning",
    "error": "error",
}

#: App/editor keys a catalog shortcut may never claim; the client keeps them.
#: Compared case-insensitively: catalog chords are lowercase (``alt+pageup``)
#: Reserved chords derived from ``NON_REMAPPABLE_EDITOR_KEYS``, navigation keys, and default client shortcuts.
_NAVIGATION_KEYS: Final[frozenset[str]] = frozenset(
    {"space", "backspace", "delete", "up", "down", "left", "right", "home", "end", "pageup", "pagedown"}
)

CLIENT_ACTION_IDS: Final[frozenset[str]] = frozenset(
    {
        "artifacts.open",
        "composer.edit",
        "copy.picker",
        "followup.withdraw",
        "image.attach_path",
        "image.attach_clipboard",
        "image.remove_last",
        "live_view.open",
        "palette.open",
        "theme.picker",
        "thinking.toggle",
    }
)

DEFAULT_CLIENT_SHORTCUTS: Final[dict[str, str]] = {
    "ctrl+o": "artifacts.open",
    "ctrl+g": "composer.edit",
    "ctrl+t": "thinking.toggle",
    "alt+up": "followup.withdraw",
    "alt+i": "image.attach_path",
    "alt+l": "live_view.open",
    "alt+p": "palette.open",
    "alt+v": "image.attach_clipboard",
    "alt+r": "image.remove_last",
}

RESERVED_SHORTCUTS: Final[frozenset[str]] = NON_REMAPPABLE_EDITOR_KEYS | _NAVIGATION_KEYS | frozenset(DEFAULT_CLIENT_SHORTCUTS)


def safe(value: object) -> str:
    """One-line, control-free rendering of any plugin- or model-provided value."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    return escape_terminal_controls(text, preserve_tabs=False)


def json_safe(value: object) -> object:
    """Round-trip unknown payload pieces through JSON so anything is serializable."""
    from voidcode.sdk.json_values import json_wire_value

    try:
        return json.loads(json.dumps(json_wire_value(value), ensure_ascii=False, allow_nan=False, default=str))
    except TypeError, ValueError:
        return str(value)


def tone_prefix(tone: NoticeTone | str) -> str:
    """Canonical visible prefix for a tone; ordinary info has none."""
    return TONE_PREFIX.get(tone, "")


def tone_slot(tone: NoticeTone | str) -> str:
    """Canonical style slot for a tone (unknown tones read as ordinary text)."""
    return TONE_SLOT.get(tone, "accent")


def notice_row(text: object, tone: NoticeTone | str, styles: Styles) -> str:
    """One status/notice row with the shared prefix and slot."""
    return styles.fg(tone_slot(tone), f"{tone_prefix(tone)}{safe(text)}")


def prefixed_rows(prefix: str, text: str, styles: Styles, *, slot: str) -> list[str]:
    """Prefix sanitized multiline text, one row per explicit line.

    Terminal owns physical width wrapping, so this helper never clips content.
    """
    label = f"{styles.render(slot, prefix, bold=True)} "
    clean = escape_terminal_controls(text, preserve_newlines=True, preserve_tabs=True)
    rows: list[str] = []
    for index, line in enumerate(clean.split("\n")):
        head = label if index == 0 else " " * visible_width(prefix) + " "
        rows.append(f"{head}{line}")
    return rows or [label]


def pad_visible_row(text: str, width: int) -> str:
    """Pad an ANSI-styled row to ``width`` visible cells (never shrink it)."""
    return text + " " * max(0, width - visible_width(text))


def slash_display(name: str) -> str:
    """Human slash spelling for a machine command id (result rows, notices, status)."""
    return name.replace(".", " ")


def command_result_text(result: CommandResult) -> str:
    """One command result's human text: error, then output, then pretty data.

    ``CommandResult`` carries both human text (``output``) and machine data
    (``data``). The TUI renders the human text when present and falls back to
    JSON for data-only receipts (for example the core ``show`` command). The
    fallback preserves an empty mapping and nested falsy values because it
    serializes the value itself, never a truthiness test.
    """
    if result.status == "error" and isinstance(result.error, str) and result.error:
        return result.error
    if isinstance(result.output, str) and result.output:
        return result.output
    if result.data is not None:
        return json.dumps(json_safe(result.data), indent=2, ensure_ascii=False)
    return ""


def command_result_rows(name: str, result: CommandResult, styles: Styles, width: int = 80) -> list[str]:
    """Render direct receipts and durable command results consistently."""
    from .views import render_plugin_view

    label = safe(slash_display(name) or "command")
    text = command_result_text(result)
    if result.status == "error":
        return prefixed_rows(f"Error: /{label}:", text or "Command failed", styles, slot="error")
    if result.status == "pending_confirmation":
        return [styles.fg("warning", f"Confirmation required: /{label}")]
    if result.status == "ok":
        presentation = result.presentation
        if presentation is not None:
            if presentation.view_type in ("choices", "form"):
                return escape_terminal_controls(text, preserve_newlines=True, preserve_tabs=True).split("\n") if text else []
            return render_plugin_view(
                PluginViewDescriptor(owner="command", name=name, title=presentation.title, view_type=presentation.view_type, data=presentation.data),
                width,
                styles,
            )
        return escape_terminal_controls(text, preserve_newlines=True, preserve_tabs=True).split("\n") if text else []
    return prefixed_rows(f"Warning: /{label} ({result.status or 'unknown'}):", text, styles, slot="warning")


_CHORD_MODIFIERS: tuple[str, ...] = ("shift", "ctrl", "alt", "super")
_CHORD_MODIFIER_SET: frozenset[str] = frozenset(_CHORD_MODIFIERS)


def normalize_chord(name: str) -> str:
    """Case-insensitive and canonical modifier order so ``alt+shift+e`` matches ``shift+alt+e``."""
    clean = name.strip().lower()
    if "+" not in clean:
        return clean
    *modifiers, base = clean.split("+")
    if not base or not modifiers or any(mod not in _CHORD_MODIFIER_SET for mod in modifiers):
        return clean
    ordered = tuple(mod for mod in _CHORD_MODIFIERS if mod in modifiers)
    if len(ordered) != len(modifiers):
        return clean
    return "+".join([*ordered, base])


def queue_edit_limit(item: QueuedFollowup) -> str | None:
    """The text editor cannot re-submit attachments, a step cap, or a structured output schema."""
    if item.image_count:
        return "images"
    if item.max_steps is not None:
        return "step limit"
    if item.has_output_schema:
        return "output schema"
    return None


def display_chord(chord: str) -> str:
    return "+".join(part.capitalize() for part in chord.split("+"))


def action_hint(resolve: Callable[[str], str], action: str, label: str) -> str:
    """A contextual hint exists only if the action has an effective binding."""
    chord = resolve(action)
    return "" if chord == action else f" · {display_chord(chord)} {label}"


def resolve_keymaps(
    descriptors: tuple[CommandDescriptor, ...],
    *,
    overrides: Mapping[str, str | Literal[False]] | None = None,
) -> tuple[dict[str, CommandDescriptor], dict[str, tuple[str, ...]], dict[str, str], dict[str, str]]:
    """Resolve catalog shortcuts + client defaults + ``[tui.keys]`` overrides.

    Returns ``(command_bindings, conflicts, client_bindings, action_to_chord)``.
    """
    claimants: dict[str, list[CommandDescriptor]] = {}
    by_name = {descriptor.name: descriptor for descriptor in descriptors}
    for descriptor in descriptors:
        chord = descriptor.default_shortcut
        if not chord:
            continue
        normalized = normalize_chord(chord)
        if normalized in RESERVED_SHORTCUTS:
            continue
        claimants.setdefault(normalized, []).append(descriptor)

    bindings: dict[str, CommandDescriptor] = {}
    conflicts: dict[str, tuple[str, ...]] = {}
    for chord, entries in claimants.items():
        if len(entries) == 1:
            bindings[chord] = entries[0]
        else:
            conflicts[chord] = tuple(entry.name for entry in entries)

    client_bindings = dict(DEFAULT_CLIENT_SHORTCUTS)
    if overrides:
        for raw_chord, target in overrides.items():
            chord = normalize_chord(raw_chord)
            if target is False:
                client_bindings.pop(chord, None)
                bindings.pop(chord, None)
                conflicts.pop(chord, None)
            elif target in CLIENT_ACTION_IDS:
                bindings.pop(chord, None)
                conflicts.pop(chord, None)
                client_bindings[chord] = target
            elif target in by_name:
                client_bindings.pop(chord, None)
                conflicts.pop(chord, None)
                bindings[chord] = by_name[target]

    action_to_chord: dict[str, str] = {}
    for chord, action_id in client_bindings.items():
        action_to_chord[action_id] = chord
    for chord, descriptor in bindings.items():
        action_to_chord[descriptor.name] = chord
    return bindings, conflicts, client_bindings, action_to_chord


def unknown_key_overrides(
    overrides: Mapping[str, str | Literal[False]] | None,
    descriptors: tuple[CommandDescriptor, ...],
) -> dict[str, str]:
    """Return ``[tui.keys]`` targets that match neither a client action nor an admitted command."""
    if not overrides:
        return {}
    known_commands = {descriptor.name for descriptor in descriptors}
    unknown: dict[str, str] = {}
    for raw_chord, target in overrides.items():
        if target is False:
            continue
        if target not in CLIENT_ACTION_IDS and target not in known_commands:
            unknown[normalize_chord(raw_chord)] = target
    return unknown


def shortcut_bindings(descriptors: tuple[CommandDescriptor, ...]) -> tuple[dict[str, CommandDescriptor], dict[str, tuple[str, ...]]]:
    """Map one chord to one descriptor; a chord with 2+ claimants binds nobody.

    Reserved app/editor keys never bind. Returns ``(bindings, conflicts)`` where
    conflicts names every claimant so the client can say so explicitly.
    """
    bindings, conflicts, _, _ = resolve_keymaps(descriptors)
    return bindings, conflicts


def model_segment(model: HealthModel | None) -> str:
    """`provider/model`, elif raw, else `no model` — from the frozen health.model DTO only."""
    if model is None:
        return "no model"
    if model.provider and model.model:
        return f"{model.provider}/{model.model}"
    if model.raw:
        return model.raw
    return "no model"


def effort_segment(model: HealthModel | None) -> str | None:
    """reasoning_effort verbatim; None hides the segment (no marker)."""
    if model is None:
        return None
    return model.reasoning_effort or None


def levels_text(model: HealthModel | None) -> str:
    """Supported levels verbatim, generic over the DTO; empty/unknown stays honest."""
    if model is not None and model.reasoning_levels:
        return ", ".join(model.reasoning_levels)
    return "unknown"


def short_workspace(path: str, *, local: bool) -> str:
    """`~`-shorten only when the path is known local; server paths stay full (crop handles width)."""
    if not local:
        return path
    home = os.path.expanduser("~")
    if home and home != "~" and (path == home or path.startswith(home + os.sep)):
        return "~" + path[len(home) :]
    return path


def format_cost_usd(cost_usd: float, *, approx: bool = False, compact: bool = False) -> str:
    """Format a non-negative USD cost with adaptive precision and optional ``~`` prefix."""
    prefix = "~" if approx else ""
    value = max(0.0, float(cost_usd))
    if compact:
        if value == 0.0:
            return f"{prefix}$0"
        if value < 0.01:
            return f"{prefix}${value:.3f}"
        if value < 10.0:
            return f"{prefix}${value:.2f}"
        return f"{prefix}${value:.1f}"
    if value == 0.0:
        return f"{prefix}$0.00"
    if value < 0.01:
        return f"{prefix}${value:.4f}"
    if value < 1.0:
        return f"{prefix}${value:.3f}"
    return f"{prefix}${value:.2f}"


def format_tokens_per_second(tps: float, *, compact: bool = False) -> str:
    """Format a measured positive token/second rate without inventing missing readings."""
    if tps <= 0.0:
        return ""
    if compact:
        return f"{tps:.0f}/s" if tps >= 10.0 else f"{tps:.1f}/s"
    return f"{tps:.0f} tok/s" if tps >= 100.0 else f"{tps:.1f} tok/s"


def format_help_rows(text: str, width: int) -> list[str]:
    """Wrap plain help lines with hanging indents while respecting display width."""
    clean = escape_terminal_controls(text, preserve_newlines=True, preserve_tabs=True)
    lines = clean.split("\n")
    if width <= 0:
        return lines
    out: list[str] = []
    for line in lines:
        stripped = line.lstrip(" ")
        leading = len(line) - len(stripped)
        if not stripped or leading == 0 or visible_width(line) <= width:
            out.append(line)
            continue
        first_indent = " " * leading
        cont_indent = " " * min(leading + 2, max(leading, width // 4))
        first_chunks = wrap_plain(stripped, max(1, width - len(first_indent)))
        out.append(first_indent + first_chunks[0])
        if len(first_chunks) > 1:
            rest = " ".join(first_chunks[1:])
            for part in wrap_plain(rest, max(1, width - len(cont_indent))):
                out.append(cont_indent + part)
    return out


def shorten_workspace_tail(workspace: str, room: int) -> str | None:
    """Shorten ``workspace`` along path boundaries as ``…/tail`` or ``basename``; ``None`` drops it."""
    if not workspace or room <= 0:
        return None
    if visible_width(workspace) <= room:
        return workspace
    trimmed = workspace.rstrip("/\\")
    if not trimmed:
        return None
    if "/" in trimmed:
        sep_ch = "/"
    elif "\\" in trimmed:
        sep_ch = "\\"
    else:
        return None
    parts = [part for part in trimmed.split(sep_ch) if part]
    if not parts:
        return None
    for tail_count in range(len(parts) - 1, 0, -1):
        candidate = f"…{sep_ch}{sep_ch.join(parts[-tail_count:])}"
        if visible_width(candidate) <= room:
            return candidate
    basename = parts[-1]
    if visible_width(basename) <= room:
        return basename
    return None


def footer_row(
    workspace: str,
    model: str,
    effort: str | None,
    context: str | None = None,
    usage: str | None = None,
    *,
    session: str | None = None,
    width: int,
    compact: bool,
) -> str:
    """Drop usage, shorten workspace, drop session, shorten/drop workspace, then context."""
    sep = " · "
    if compact:
        return clamp_row(sep.join([s for s in (model, effort) if s]), width)

    # 1. Full: workspace · session · model · effort · context · usage
    full_segments = [s for s in (workspace, session, model, effort, context, usage) if s]
    text = sep.join(full_segments)
    if visible_width(text) <= width:
        return text

    # 2. If too wide, drop usage.
    if usage:
        segments = [s for s in (workspace, session, model, effort, context) if s]
        text = sep.join(segments)
        if visible_width(text) <= width:
            return text

    # 3. Shorten the workspace on path boundaries while retaining session and model context.
    if workspace:
        rest = sep.join(s for s in (session, model, effort, context) if s)
        rest_w = visible_width(sep + rest) if rest else 0
        room = max(0, width - rest_w)
        if visible_width(workspace) > room:
            short = shorten_workspace_tail(workspace, room)
            if short is not None:
                return short + (sep + rest if rest else "")

    # 4. Drop the session before sacrificing workspace or model context.
    if session:
        segments = [s for s in (workspace, model, effort, context) if s]
        text = sep.join(segments)
        if visible_width(text) <= width:
            return text
        if workspace:
            rest = sep.join(s for s in (model, effort, context) if s)
            rest_w = visible_width(sep + rest) if rest else 0
            room = max(0, width - rest_w)
            if visible_width(workspace) > room:
                short = shorten_workspace_tail(workspace, room)
                if short is not None:
                    return short + (sep + rest if rest else "")

    # 5. Drop workspace, then context; the model is the final clamped fallback.
    tail_with_ctx = [s for s in (model, effort, context) if s]
    text = sep.join(tail_with_ctx)
    if visible_width(text) <= width:
        return text
    tail = [s for s in (model, effort) if s]
    text = sep.join(tail)
    if visible_width(text) <= width:
        return text
    return clamp_row(model, width)
