"""Terminal-aware human renderers and JSON/text output negotiation for the CLI."""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Literal, TextIO

if TYPE_CHECKING:
    from voidcode.sdk._ask_models import AskRequest

type OutputPreference = Literal["auto", "text", "json"]
type CliOutputMode = Literal["text", "json"]

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

_STATUS_COLOR: dict[str, str] = {
    "ok": "32",
    "ready": "32",
    "completed": "32",
    "idle": "32",
    "pass": "32",
    "warn": "33",
    "warning": "33",
    "running": "33",
    "queued": "33",
    "waiting": "33",
    "interrupted": "33",
    "pending_approval": "33",
    "pending_ask": "33",
    "pending_confirmation": "33",
    "error": "31",
    "failed": "31",
    "invalid": "31",
    "not_ready": "31",
    "unknown_provider": "31",
    "fail": "31",
}

_STATUS_GLYPH: dict[str, str] = {
    "ok": "✓",
    "ready": "✓",
    "completed": "✓",
    "idle": "●",
    "warn": "!",
    "warning": "!",
    "running": "◐",
    "queued": "…",
    "waiting": "⏸",
    "pending_approval": "⏸",
    "pending_ask": "?",
    "pending_confirmation": "⏸",
    "interrupted": "⊘",
    "error": "✗",
    "failed": "✗",
    "invalid": "✗",
    "not_ready": "○",
    "unknown_provider": "?",
}


def resolve_output_mode(preference: OutputPreference, *, stream: TextIO | None = None) -> CliOutputMode:
    """Resolve explicit or TTY-adaptive CLI output mode (piped defaults to compact JSON)."""
    if preference == "json":
        return "json"
    if preference == "text":
        return "text"
    target = sys.stdout if stream is None else stream
    return "text" if bool(getattr(target, "isatty", lambda: False)()) else "json"


def should_colorize(stream: TextIO | None = None, *, mode: CliOutputMode = "text") -> bool:
    """Whether ANSI styling should be emitted to ``stream``."""
    if mode != "text":
        return False
    if os.environ.get("NO_COLOR", "") != "" or os.environ.get("TERM") == "dumb":
        return False
    target = sys.stdout if stream is None else stream
    return bool(getattr(target, "isatty", lambda: False)())


def _style(text: str, code: str, *, color: bool) -> str:
    return f"\033[{code}m{text}\033[0m" if color else text


def _bold(text: str, *, color: bool) -> str:
    return _style(text, "1", color=color)


def _dim(text: str, *, color: bool) -> str:
    return _style(text, "2", color=color)


def _cyan(text: str, *, color: bool) -> str:
    return _style(text, "36", color=color)


def _badge(status: str, *, color: bool, label: str | None = None) -> str:
    glyph = _STATUS_GLYPH.get(status, "•")
    shown = f"{glyph} {status if label is None else label}"
    code = _STATUS_COLOR.get(status)
    return _style(shown, code, color=color) if code is not None else shown


def _visible_len(text: str) -> int:
    return len(_ANSI_RE.sub("", text))


def _pad(text: str, width: int, *, right: bool = False) -> str:
    extra = max(0, width - _visible_len(text))
    return (" " * extra) + text if right else text + (" " * extra)


def _as_str(value: object, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _as_int(value: object) -> int | None:
    return value if type(value) is int else None


def _as_float(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _as_mapping(value: object) -> Mapping[str, object] | None:
    return value if isinstance(value, Mapping) else None


def _as_seq(value: object) -> Sequence[object]:
    return value if isinstance(value, (list, tuple)) else ()


def format_bytes(num_bytes: int | None) -> str:
    """Format byte counts concisely for human readers."""
    if num_bytes is None:
        return "—"
    value = float(max(0, num_bytes))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{num_bytes} B"


def format_tokens(count: int | None) -> str:
    """Format token counts with thousands separators or an unknown marker."""
    return "—" if count is None else f"{count:,}"


def format_duration_ms(elapsed_ms: int | float | None) -> str:
    """Format millisecond durations into compact human units."""
    if elapsed_ms is None:
        return "—"
    ms = max(0.0, float(elapsed_ms))
    if ms < 1000.0:
        return f"{int(round(ms))}ms"
    seconds = ms / 1000.0
    if seconds < 60.0:
        return f"{seconds:.1f}s"
    minutes, rem = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m{rem:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def format_timestamp(epoch_ms: int | float | None) -> str:
    """Format a Unix epoch-millisecond timestamp in local wall-clock time."""
    if epoch_ms is None or epoch_ms <= 0:
        return "—"
    try:
        return datetime.fromtimestamp(float(epoch_ms) / 1000.0).strftime("%Y-%m-%d %H:%M")
    except OSError, OverflowError, ValueError:
        return "—"


def format_cost(cost_usd: float | None) -> str:
    if cost_usd is None:
        return "—"
    return f"${cost_usd:.4f}" if cost_usd < 1.0 else f"${cost_usd:.2f}"


def truncate_one_line(text: str, width: int = 72) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= width:
        return collapsed
    return collapsed[: max(1, width - 1)] + "…"


def render_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    right_align: frozenset[int] = frozenset(),
    color: bool = False,
) -> str:
    """Render an aligned borderless CLI table with ANSI-aware column padding."""
    if not headers:
        return ""
    widths = [_visible_len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            if idx < len(widths):
                widths[idx] = max(widths[idx], _visible_len(cell))
    header_line = "  ".join(_bold(_pad(h, widths[idx], right=idx in right_align), color=color) for idx, h in enumerate(headers))
    sep_line = _dim("  ".join("─" * widths[idx] for idx in range(len(headers))), color=color)
    lines = [header_line, sep_line]
    for row in rows:
        lines.append("  ".join(_pad(row[idx] if idx < len(row) else "", widths[idx], right=idx in right_align) for idx in range(len(headers))))
    return "\n".join(lines)


def emit_json(payload: object, *, stream: TextIO | None = None, flush: bool = False) -> None:
    target = sys.stdout if stream is None else stream
    target.write(json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n")
    if flush:
        target.flush()


def render_error_human(message: str, *, color: bool) -> str:
    return f"{_badge('error', color=color, label='Error')}: {message}"


def _tool_target_hint(arguments: object) -> str:
    args = _as_mapping(arguments)
    if args is None:
        return ""
    for key in ("path", "pattern", "command", "cmd", "url", "query", "session_id"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return truncate_one_line(val.strip(), 56)
    edits = args.get("edits")
    if isinstance(edits, (list, tuple)) and edits:
        first = _as_mapping(edits[0])
        if first is not None and isinstance(first.get("path"), str):
            suffix = f" (+{len(edits) - 1})" if len(edits) > 1 else ""
            return truncate_one_line(f"{first['path']}{suffix}", 56)
    return ""


def _safe_terminal_line(text: str) -> str:
    """Keep untrusted text on one safe terminal line."""
    return "".join(ch if ch.isprintable() else repr(ch)[1:-1] for ch in text)


def _ask_request(envelope: Mapping[str, object]) -> AskRequest | None:
    request = _as_mapping(envelope.get("request"))
    if request is None:
        return None
    from voidcode.sdk._ask_models import AskRequest

    try:
        return AskRequest.from_payload(request)
    except TypeError, ValueError:
        return None


def _ask_question_lines(request: AskRequest) -> list[str]:
    from voidcode.sdk._ask_models import AskMultiSelect

    lines = [f"Question: {_safe_terminal_line(request.title)}"]
    if request.timeout_ms is not None:
        lines.append(f"  Time limit: {request.timeout_ms} ms from request")
    for question in request.questions:
        key = _safe_terminal_line(json.dumps(question.name, ensure_ascii=False))
        requirement = "required" if question.required else "optional"
        if isinstance(question, AskMultiSelect):
            kind = "list of choice ids"
            if question.min_selections:
                requirement += f", min {question.min_selections}"
            if question.max_selections is not None:
                requirement += f", max {question.max_selections}"
        else:
            kind = "choice id" if question.options is not None else question.field_type
        lines.append(f"  {key} ({kind}; {requirement}): {_safe_terminal_line(question.label)}")
        if isinstance(question, AskMultiSelect) and question.context:
            lines.append(f"    {_safe_terminal_line(question.context)}")
        for option in question.options or ():
            option_id = _safe_terminal_line(json.dumps(option.id, ensure_ascii=False))
            recommended = " (recommended)" if option.recommended else ""
            lines.append(f"    {option_id}: {_safe_terminal_line(option.label)}{recommended}")
    return lines


def render_run_progress_event(event_type: str, payload: Mapping[str, object], *, color: bool) -> str | None:
    """Format one concise progress line for stderr during interactive CLI ``run``."""
    if event_type == "core.provider_retry":
        from .projections.provider_retry import provider_retry_text

        text = provider_retry_text(payload)
        return _dim(f"  {text}", color=color) if text else None
    if event_type == "core.model_turn":
        result = _as_mapping(payload.get("result"))
        if result is None:
            return None
        calls = _as_seq(result.get("tool_calls"))
        if calls:
            tool_names = [_as_str(m.get("tool_name"), "tool") for call in calls[:4] if (m := _as_mapping(call)) is not None]
            names = ", ".join(tool_names) if tool_names else "tool"
            more = f" +{len(calls) - 4}" if len(calls) > 4 else ""
            return _dim(f"  → calling {names}{more}", color=color)
        return None
    if event_type == "core.tool_completed":
        call = _as_mapping(payload.get("call")) or {}
        result = _as_mapping(payload.get("result")) or {}
        tool_name = _as_str(call.get("tool_name"), "tool")
        hint = _tool_target_hint(call.get("arguments"))
        suffix = f" {hint}" if hint else ""
        status = _as_str(result.get("status"), "ok")
        if status == "ok":
            return _dim(f"  ✓ {tool_name}{suffix}", color=color)
        return _style(f"  ✗ {tool_name}{suffix} ({status})", "31", color=color)
    if event_type == "core.tool_interrupted":
        call = _as_mapping(payload.get("call")) or {}
        tool_name = _as_str(call.get("tool_name"), "tool")
        return _style(f"  ⊘ {tool_name} (interrupted)", "33", color=color)
    if event_type == "core.approval_requested":
        call = _as_mapping(payload.get("call")) or {}
        tool_name = _as_str(call.get("tool_name"), _as_str(payload.get("tool_name"), "tool"))
        request_id = _as_str(payload.get("request_id"), "")
        return _style(f"  ⏸ approval required: {tool_name} ({request_id})", "33", color=color)
    if event_type == "core.ask_requested":
        request = _ask_request(payload)
        if request is None:
            nested = _as_mapping(payload.get("request")) or {}
            request_id = _as_str(nested.get("request_id"), "")
            detail = f" ({_safe_terminal_line(request_id)})" if request_id else ""
            return _style(f"  ? input requested{detail}", "33", color=color)
        return _style(f"  ? input requested: {_safe_terminal_line(request.title)} ({_safe_terminal_line(request.request_id)})", "33", color=color)
    if event_type == "core.child_spawned":
        child_id = _as_str(payload.get("child_session_id"), "")[:10]
        return _dim(f"  ↳ spawned child {child_id}", color=color)
    if event_type == "core.child_finished":
        child_id = _as_str(payload.get("child_session_id"), "")[:10]
        status = _as_str(payload.get("status"), "done")
        return _dim(f"  ↵ child {child_id} ({status})", color=color)
    return None


def _shell_command(arguments: Sequence[str]) -> str:
    # PowerShell is the Windows terminal convention for these examples. Its
    # literal strings escape an apostrophe by doubling it; POSIX shells use
    # shlex. Keep the fixed executable name unquoted.
    if sys.platform == "win32":
        return " ".join(arg if re.fullmatch(r"[a-zA-Z0-9_./:-]+", arg) else "'" + arg.replace("'", "''") + "'" for arg in arguments)
    return shlex.join(arguments)


def render_recovery_hints(payload: Mapping[str, object], prefix: Sequence[str] = ("voidcode",)) -> dict[str, str]:
    """Present recovery commands from one resolved CLI context, without mutating the wire receipt."""
    if payload.get("state_retained") is False:
        return {}
    session_id = _as_str(payload.get("session_id"), "")
    if not session_id:
        return {}
    hints: dict[str, str] = {}
    pending = _as_mapping(payload.get("pending_approval"))
    if pending is not None:
        req_id = _as_str(pending.get("request_id"), _as_str(pending.get("approval_request_id"), ""))
        call = _as_mapping(pending.get("call")) or {}
        tool = _as_str(call.get("tool_name"), _as_str(pending.get("tool_name"), ""))
        if req_id:
            command = _shell_command((*prefix, "resume", session_id, "--approval-request-id", req_id, "--decision", "allow"))
            hints["approval"] = f"Approval needed{f' for {tool}' if tool else ''}: {command}"
    ask = _as_mapping(payload.get("pending_ask"))
    if ask is not None:
        request = _as_mapping(ask.get("request")) or {}
        req_id = _as_str(request.get("request_id"), "")
        revision = _as_str(payload.get("revision_id"), "")
        if req_id and revision:
            command = _shell_command((*prefix, "rpc", "answer-ask", session_id, req_id, "--values", "{...}", "--expected-revision", revision))
            hints["ask"] = f"Ask parked: {command}"
    budget = _as_mapping(payload.get("budget_exhaustion"))
    if budget is not None:
        continue_with = _as_str(budget.get("continue_with"))
        option = {"resume_with_max_steps": "--max-steps", "extend_root_actions": "--extend-root-actions"}.get(continue_with)
        if option:
            hints["budget"] = _shell_command((*prefix, "resume", session_id, option)) + " <N>"
        elif continue_with:
            hints["budget"] = continue_with
    return hints


def render_run_result_human(
    payload: Mapping[str, object],
    *,
    usage: Mapping[str, object] | None = None,
    elapsed_ms: int | None = None,
    err_color: bool = False,
    quiet: bool = False,
    recovery_prefix: Sequence[str] = ("voidcode",),
) -> tuple[str, str | None]:
    """Render ``run``/``resume`` outcome: clean answer on stdout, compact metadata footer on stderr."""
    status = _as_str(payload.get("status"), "unknown")
    session_id = _as_str(payload.get("session_id"), "")
    output = _as_str(payload.get("output"), "")
    error = _as_str(payload.get("error"), "")
    pending_approval = _as_mapping(payload.get("pending_approval"))
    pending_ask = _as_mapping(payload.get("pending_ask"))
    budget_exhaustion = _as_mapping(payload.get("budget_exhaustion"))
    hints = render_recovery_hints(payload, recovery_prefix)

    stdout_text = output.rstrip("\n") if output.strip() else ""
    stderr_lines: list[str] = []
    if error:
        stderr_lines.append(f"{_badge('failed', color=err_color, label='Error')}: {error}")

    if quiet:
        return stdout_text, "\n".join(stderr_lines) if stderr_lines else None

    if not error and not stdout_text and status != "completed":
        stderr_lines.append(_badge(status, color=err_color))

    meta: list[str] = [_badge(status, color=err_color)]
    if session_id:
        meta.append(f"session {session_id[:12]}")
    if usage is not None:
        turns = _as_int(usage.get("turn_count"))
        in_tok = _as_int(usage.get("input_tokens"))
        out_tok = _as_int(usage.get("output_tokens"))
        cost = _as_float(usage.get("total_cost_usd"))
        if turns is not None and turns > 0:
            meta.append(f"{turns} turn{'s' if turns != 1 else ''}")
        if in_tok is not None and out_tok is not None and (in_tok or out_tok):
            meta.append(f"{format_tokens(in_tok)} in / {format_tokens(out_tok)} out")
        if cost is not None and cost > 0:
            meta.append(format_cost(cost))
    if elapsed_ms is not None:
        meta.append(format_duration_ms(elapsed_ms))

    stderr_lines.append(_dim(" · ".join(meta), color=err_color))
    if pending_approval is not None:
        from .sdk.hooks import PolicyApprovalContext

        try:
            policy = PolicyApprovalContext.from_payload(pending_approval)
        except ValueError as exc:
            stderr_lines.append(f"Invalid policy approval context: {_safe_terminal_line(str(exc))}. Inspect the JSON receipt before deciding.")
            hints.pop("approval", None)
        else:
            if policy is not None:
                stderr_lines.append(f"Policy: {_safe_terminal_line(policy.owner)}")
                stderr_lines.extend(_safe_terminal_line(line) for line in policy.ask.question.split("\n"))
                if policy.ask.preview is not None:
                    stderr_lines.append("Policy preview:")
                    stderr_lines.extend(f"  {_safe_terminal_line(line)}" for line in policy.ask.preview.split("\n"))
        if hint := hints.get("approval"):
            stderr_lines.append(_style(hint, "33", color=err_color))
    if pending_ask is not None:
        if (ask := _ask_request(pending_ask)) is not None:
            stderr_lines.extend(_ask_question_lines(ask))
        if hint := hints.get("ask"):
            stderr_lines.append(_style(hint, "33", color=err_color))
    if budget_exhaustion is not None:
        dimension = _as_str(budget_exhaustion.get("dimension"), "budget")
        consumed = budget_exhaustion.get("consumed")
        limit = budget_exhaustion.get("limit")
        hint = hints.get("budget")
        summary = f"Limit reached ({dimension}: {consumed}/{limit})"
        stderr_lines.append(_style(f"{summary}. Continue with: {hint}" if hint else f"{summary}.", "33", color=err_color))
    return stdout_text, "\n".join(stderr_lines)


def _child_parent_tag(row: Mapping[str, object], *, color: bool) -> str:
    parent = _as_str(row.get("parent_session_id"))
    if not parent:
        return ""
    return _cyan(f"child of {_safe_terminal_line(parent[:8])}", color=color) + " "


def render_session_list_human(payload: Mapping[str, object], *, color: bool) -> str:
    rows_raw = _as_seq(payload.get("sessions"))
    if not rows_raw:
        return _dim("No sessions found for this workspace.", color=color)
    table_rows: list[list[str]] = []
    for item in rows_raw:
        row = _as_mapping(item)
        if row is None:
            continue
        sid = _as_str(row.get("session_id"))
        status = _as_str(row.get("status"), "unknown")
        if row.get("archived_at") is not None:
            status_cell = _dim(f"{status} [archived]", color=color)
        else:
            status_cell = _badge(status, color=color)
        turn = str(_as_int(row.get("turn")) or 0)
        seq = str(_as_int(row.get("last_event_sequence")) or 0)
        updated = format_timestamp(_as_int(row.get("updated_at")))
        summary = _as_str(row.get("summary"))
        fork_src = _as_str(row.get("forked_from_session_id"))
        fork_seq = _as_int(row.get("forked_through_sequence"))
        note = truncate_one_line(summary, 52) if summary else _dim("(empty)", color=color)
        if fork_src:
            fork_tag = f"↳ {fork_src[:8]}@{fork_seq}" if fork_seq is not None else f"↳ {fork_src[:8]}"
            note = f"{_cyan(fork_tag, color=color)} {note}"
        note = _child_parent_tag(row, color=color) + note
        table_rows.append([_cyan(sid[:12], color=color), status_cell, f"{turn}/{seq}", updated, note])
    return render_table(["SESSION", "STATUS", "TURN/SEQ", "UPDATED", "SUMMARY"], table_rows, right_align=frozenset({2}), color=color)


def render_session_search_human(payload: Mapping[str, object], *, color: bool) -> str:
    query = _as_str(payload.get("query"))
    hits = _as_seq(payload.get("hits"))
    if not hits:
        return _dim(f"No matches for {query!r}.", color=color)
    rows: list[list[str]] = []
    for item in hits:
        hit = _as_mapping(item)
        if hit is None:
            continue
        sess = _as_mapping(hit.get("session")) or {}
        sid = _as_str(sess.get("session_id"))
        seq = str(_as_int(hit.get("match_sequence")) or 0)
        role = _as_str(hit.get("match_role"))
        snippet = truncate_one_line(_as_str(hit.get("snippet")), 72)
        rows.append([_cyan(sid[:12], color=color), seq, role, _child_parent_tag(sess, color=color) + snippet])
    return render_table(["SESSION", "SEQ", "ROLE", "SNIPPET"], rows, right_align=frozenset({1}), color=color)


def render_session_show_human(payload: Mapping[str, object], *, color: bool) -> str:
    sid = _as_str(payload.get("session_id"))
    status = _as_str(payload.get("status"), "unknown")
    revision_id = _as_str(payload.get("revision_id"))
    run_id = _as_str(payload.get("run_id")) or "—"
    turn = _as_int(payload.get("turn")) or 0
    last_seq = _as_int(payload.get("last_event_sequence")) or 0
    checkpoint = _as_mapping(payload.get("checkpoint"))
    archived_at = _as_int(payload.get("archived_at"))

    lines = [
        f"{_bold('Session', color=color)}    {_cyan(sid, color=color)}",
        f"{_bold('Status', color=color)}     {_badge(status, color=color)}",
        f"{_bold('Revision', color=color)}   {revision_id[:16] if revision_id else '—'}",
        f"{_bold('Turn/Seq', color=color)}   turn {turn} · last sequence {last_seq}",
        f"{_bold('Active Run', color=color)} {run_id}",
    ]
    if checkpoint is not None:
        lines.append(f"{_bold('Checkpoint', color=color)} {_as_str(checkpoint.get('kind'))}")
    if archived_at is not None:
        lines.append(f"{_bold('Archived', color=color)}   {format_timestamp(archived_at)}")

    events = _as_seq(payload.get("events"))
    if events:
        lines.append("")
        lines.append(_bold(f"Events ({len(events)}):", color=color))
        for raw_ev in events:
            ev = _as_mapping(raw_ev)
            if ev is None:
                continue
            seq = _as_int(ev.get("sequence")) or 0
            ev_type = _as_str(ev.get("type"))
            ev_payload = _as_mapping(ev.get("payload")) or {}
            detail = _summarize_event_for_show(ev_type, ev_payload)
            lines.append(f"  {_dim(f'#{seq:<4}', color=color)} {ev_type:<26} {detail}")
    return "\n".join(lines)


def _summarize_event_for_show(event_type: str, payload: Mapping[str, object]) -> str:
    if event_type == "core.user_message":
        return truncate_one_line(_as_str(payload.get("content")), 64)
    if event_type == "core.model_turn":
        res = _as_mapping(payload.get("result")) or {}
        calls = _as_seq(res.get("tool_calls"))
        out = _as_str(res.get("output"))
        if calls:
            tool_names = [_as_str(m.get("tool_name"), "tool") for c in calls[:3] if (m := _as_mapping(c)) is not None]
            names = ", ".join(tool_names) if tool_names else "tool"
            return f"calls: {names}" + ("..." if len(calls) > 3 else "")
        return truncate_one_line(out, 64)
    if event_type in ("core.tool_completed", "core.tool_interrupted"):
        call = _as_mapping(payload.get("call")) or {}
        res = _as_mapping(payload.get("result")) or {}
        name = _as_str(call.get("tool_name"), "tool")
        hint = _tool_target_hint(call.get("arguments"))
        status = _as_str(res.get("status"), "interrupted" if event_type == "core.tool_interrupted" else "ok")
        return f"{name} ({status})" + (f" · {hint}" if hint else "")
    if event_type == "core.run_failed":
        return truncate_one_line(_as_str(payload.get("error")), 64)
    if event_type == "core.run_interrupted":
        return truncate_one_line(_as_str(payload.get("reason")) or _as_str(payload.get("stop_cause")), 64)
    return ""


def render_session_usage_human(payload: Mapping[str, object], *, color: bool) -> str:
    sid = _as_str(payload.get("session_id"))
    turns = _as_int(payload.get("turn_count")) or 0
    in_tok = _as_int(payload.get("input_tokens"))
    uncached = _as_int(payload.get("uncached_input_tokens"))
    cache_read = _as_int(payload.get("cache_read_tokens"))
    out_tok = _as_int(payload.get("output_tokens"))
    cost = _as_float(payload.get("total_cost_usd"))
    elapsed_sec = _as_float(payload.get("elapsed_seconds"))
    unknown = bool(payload.get("has_unknown_usage", False))
    rows = [
        ["Session", _cyan(sid, color=color)],
        ["Turns", str(turns)],
        ["Input tokens", format_tokens(in_tok)],
        ["Uncached input", format_tokens(uncached)],
        ["Cache read", format_tokens(cache_read)],
        ["Output tokens", format_tokens(out_tok)],
        ["Total cost", format_cost(cost)],
        ["Elapsed", format_duration_ms(None if elapsed_sec is None else elapsed_sec * 1000.0)],
    ]
    text = render_table(["METRIC", "VALUE"], rows, color=color)
    if unknown:
        text += "\n" + _dim("Note: at least one provider turn did not report token usage.", color=color)
    return text


def render_session_trace_human(payload: Mapping[str, object], *, color: bool) -> str:
    sid = _as_str(payload.get("session_id"))
    span_count = _as_int(payload.get("span_count")) or 0
    trunc = _as_mapping(payload.get("truncation")) or {}
    total_tools = _as_int(trunc.get("total_tool_calls")) or 0
    truncated = _as_int(trunc.get("truncated_results")) or 0
    recovered = _as_int(trunc.get("recovered_truncated_results")) or 0
    rereads = _as_int(trunc.get("reread_tool_calls")) or 0

    lines = [
        f"{_bold('Trace', color=color)} {_cyan(sid[:12], color=color)} · {span_count} spans · "
        f"{total_tools} tool calls · {truncated} truncated · {recovered} recovered ({rereads} rereads)"
    ]
    spans = _as_seq(payload.get("spans"))
    if not spans:
        lines.append(_dim("  (no spans recorded in range)", color=color))
        return "\n".join(lines)

    def _walk(node_raw: object, prefix: str, is_last: bool) -> None:
        node = _as_mapping(node_raw)
        if node is None:
            return
        connector = "└─ " if is_last else "├─ "
        kind = _as_str(node.get("kind"))
        name = _as_str(node.get("name"))
        status = _as_str(node.get("status"), "completed")
        elapsed = format_duration_ms(_as_int(node.get("elapsed_ms")))
        ttft = _as_int(node.get("ttft_ms"))
        in_tok = _as_int(node.get("input_tokens"))
        out_tok = _as_int(node.get("output_tokens"))
        label = name if name.startswith(f"{kind}:") else f"{kind}:{name}" if name else kind
        parts = [label, _badge(status, color=color), elapsed]
        if ttft is not None:
            parts.append(f"ttft={format_duration_ms(ttft)}")
        if in_tok is not None or out_tok is not None:
            parts.append(f"tok={format_tokens(in_tok)}/{format_tokens(out_tok)}")
        if node.get("truncated"):
            parts.append(_style("[truncated]", "33", color=color))
        if node.get("reread"):
            parts.append(_cyan("[reread]", color=color))
        if node.get("error_kind"):
            parts.append(_style(f"[{_as_str(node.get('error_kind'))}]", "31", color=color))
        lines.append(f"{prefix}{connector}{' · '.join(parts)}")
        children = _as_seq(node.get("children"))
        child_prefix = prefix + ("   " if is_last else "│  ")
        for idx, child in enumerate(children):
            _walk(child, child_prefix, idx == len(children) - 1)

    for idx, root in enumerate(spans):
        _walk(root, "", idx == len(spans) - 1)
    return "\n".join(lines)


def render_session_mutation_human(action: str, payload: Mapping[str, object], *, color: bool) -> str:
    if action == "rewind_points":
        sid = _as_str(payload.get("session_id"))
        pts = _as_seq(payload.get("points"))
        if not pts:
            return _dim(f"No rewind points available for {sid[:12]}.", color=color)
        rows: list[list[str]] = []
        for raw_pt in pts:
            pt = _as_mapping(raw_pt)
            if pt is None:
                continue
            seq = str(_as_int(pt.get("sequence")) or 0)
            turn = str(_as_int(pt.get("turn_index") if "turn_index" in pt else pt.get("turn")) or 0)
            preview = truncate_one_line(_as_str(pt.get("prompt") or pt.get("prompt_preview") or pt.get("content")), 64)
            rows.append([seq, turn, preview])
        return render_table(["SEQ", "TURN", "PROMPT"], rows, right_align=frozenset({0, 1}), color=color)

    if action == "prune_plan":
        sid = _as_str(payload.get("session_id"))
        blockers = _as_seq(payload.get("known_blockers"))
        status_label = _badge("warn" if blockers else "ok", color=color, label=f"{len(blockers)} blocker(s)" if blockers else "pruneable")
        payload_bytes = format_bytes(_as_int(payload.get("event_payload_bytes")))
        sess_cnt = _as_int(payload.get("session_count")) or 0
        evt_cnt = _as_int(payload.get("event_count")) or 0
        lines = [
            f"{_bold('Prune Plan', color=color)} {_cyan(sid[:12], color=color)} · {status_label}",
            f"  Sessions: {sess_cnt} · Events: {evt_cnt} · Payload: {payload_bytes}",
        ]
        for raw_b in blockers:
            blocker = _as_mapping(raw_b)
            if blocker is None:
                continue
            b_sess = _as_str(blocker.get("session_id")) or "—"
            b_ref = _as_str(blocker.get("reference_id")) or _as_str(blocker.get("state_file")) or "—"
            detail = _as_str(blocker.get("detail"))
            suffix = f" · {detail!r}" if detail else ""
            lines.append(f"  - {_as_str(blocker.get('kind'))}: session={b_sess} ref={b_ref}{suffix}")
        return "\n".join(lines)

    sid = _as_str(payload.get("session_id") or payload.get("forked_session_id") or payload.get("source_session_id"))
    status = _as_str(payload.get("status"), "ok")

    def _active_work_warning(effects: Mapping[str, object], source_id: str, *, note: str) -> str | None:
        active_children = _as_seq(effects.get("source_active_children"))
        active_procs = _as_seq(effects.get("source_active_processes"))
        if not active_children and not active_procs:
            return None
        return (
            f"  {_badge('warn', color=color, label='Warning')} "
            f"Source branch {source_id[:8]} still has active work{note}: "
            f"{len(active_children)} subagent(s), {len(active_procs)} process(es) — "
            f"switch back to {source_id[:8]} to stop them if needed."
        )

    if action == "rewind_plan":
        through = _as_int(payload.get("through_sequence"))
        seq_note = f" @seq {through}" if through is not None else ""
        lines = [f"{_bold('Rewind Plan', color=color)} {_cyan(sid, color=color)}{seq_note}"]
        effects = _as_mapping(payload.get("effects")) or {}
        warning = _active_work_warning(effects, sid, note=" (unaffected by rewind)")
        if warning is not None:
            lines.append(warning)
        state_actions = _as_seq(effects.get("state_actions"))
        if state_actions:
            owners = ", ".join(dict.fromkeys(_as_str(m.get("owner")) for a in state_actions if (m := _as_mapping(a)) is not None))
            if owners:
                lines.append(f"  Plugin states: {owners}")
        ext_effects = _as_seq(effects.get("irreversible_effects"))
        if ext_effects:
            names = ", ".join(dict.fromkeys(_as_str(m.get("tool_name")) for e in ext_effects if (m := _as_mapping(e)) is not None))
            if names:
                lines.append(f"  External side-effect boundary: {names}")
        ext_reads = _as_seq(effects.get("external_reads"))
        if ext_reads:
            read_names = ", ".join(dict.fromkeys(_as_str(m.get("tool_name")) for e in ext_reads if (m := _as_mapping(e)) is not None))
            if read_names:
                lines.append(f"  Read-only external lookups: {read_names}")
        return "\n".join(lines)

    if action == "rewind":
        fork = _as_mapping(payload.get("session")) or {}
        new_id = _as_str(fork.get("session_id"), sid)
        src_id = _as_str(payload.get("source_session_id"), sid)
        through = _as_int(payload.get("through_sequence"))
        seq_note = f" @seq {through}" if through is not None else ""
        lines = [f"{_badge('ok', color=color, label='Rewound')} → session {_cyan(new_id, color=color)}{seq_note}"]
        effects = _as_mapping(payload.get("effects")) or {}
        warning = _active_work_warning(effects, src_id, note="")
        if warning is not None:
            lines.append(warning)
        file_restore = _as_mapping(payload.get("file_restore"))
        if file_restore is not None:
            lines.append(f"  File restore: {_as_str(file_restore.get('status'), 'ok')}")
        return "\n".join(lines)

    label = {"new": "Created", "archive": "Archived", "unarchive": "Restored", "prune": "Pruned"}.get(action, action.capitalize())
    text = f"{_badge('ok' if status != 'failed' else 'failed', color=color, label=label)} session {_cyan(sid, color=color)}"
    if action == "prune" and (warning := _as_str(payload.get("scratch_cleanup_warning"))):
        text += f"\n  {_badge('warn', color=color, label='Warning')} {warning}"
    return text


def render_state_usage_human(payload: Mapping[str, object], *, color: bool) -> str:
    rows: list[list[str]] = []
    for label, key in (
        ("Database", "database"),
        ("Artifacts", "artifacts"),
        ("Process spool", "process_spool"),
        ("Other", "other"),
        ("Total", "total"),
    ):
        bucket = _as_mapping(payload.get(key))
        if bucket is None:
            continue
        rows.append([label, str(_as_int(bucket.get("files")) or 0), format_bytes(_as_int(bucket.get("bytes")))])
    text = render_table(["CATEGORY", "FILES", "SIZE"], rows, right_align=frozenset({1, 2}), color=color)
    if (state_dir := payload.get("state_dir")) is not None:
        text = f"State directory: {state_dir!r}\n{text}"
    freelist = _as_int(payload.get("sqlite_freelist_bytes"))
    if freelist:
        text += "\n" + _dim(f"SQLite reclaimable freelist: {format_bytes(freelist)} (run `voidcode state compact`)", color=color)
    mentions = _as_mapping(payload.get("artifact_mentions"))
    if mentions is not None:
        m = _as_mapping(mentions.get("mentioned")) or {}
        u = _as_mapping(mentions.get("unmentioned")) or {}
        text += "\n" + _dim(
            f"Artifact references: mentioned={_as_int(m.get('files')) or 0} ({format_bytes(_as_int(m.get('bytes')))}), "
            f"unmentioned={_as_int(u.get('files')) or 0} ({format_bytes(_as_int(u.get('bytes')))})",
            color=color,
        )
    return text


def render_state_compact_human(payload: Mapping[str, object], *, color: bool) -> str:
    before = _as_int(payload.get("sqlite_bytes_before")) or 0
    after = _as_int(payload.get("sqlite_bytes_after")) or 0
    saved = max(0, before - after)
    return f"{_badge('ok', color=color, label='Compacted database')} · {format_bytes(before)} → {format_bytes(after)} (saved {format_bytes(saved)})"


def render_state_gc_human(payload: Mapping[str, object], *, color: bool) -> str:
    artifacts = _as_seq(payload.get("artifacts"))
    spool = _as_seq(payload.get("process_spool"))
    scratch = _as_seq(payload.get("local_scratch"))
    applied = bool(payload.get("applied", False))
    total_bytes = sum(_as_int(m.get("bytes")) or 0 for x in (*artifacts, *scratch, *spool) if (m := _as_mapping(x)) is not None)
    if not artifacts and not scratch and not spool:
        return _dim("No unreferenced artifacts, orphan scratch directories, or expired process spool files found.", color=color)
    mode_label = "Reclaimed" if applied else "Dry-run"
    lines = [
        f"{_badge('ok' if applied else 'warn', color=color, label=mode_label)} · "
        f"{len(artifacts)} artifact(s), {len(scratch)} scratch dir(s), {len(spool)} spool group(s) · {format_bytes(total_bytes)} (file sizes)"
    ]
    if not applied:
        lines.append(
            _dim("Re-run this command with --confirm after stopping all Cores; the plan is recomputed and busy log groups are skipped.", color=color)
        )
    return "\n".join(lines)


def render_auth_check_human(payload: Mapping[str, object], *, color: bool) -> str:
    status = _as_str(payload.get("status"), "not_ready")
    provider = _as_str(payload.get("provider"))
    cred_type = _as_str(payload.get("type")) or "—"
    source = _as_str(payload.get("source")) or "—"
    error = _as_str(payload.get("error"))
    msg = f"{_badge(status, color=color)}  {_pad(provider, 18)}  type={_pad(cred_type, 8)}  source={source}"
    return f"{msg} ({error})" if error else msg


def render_auth_status_human(payload: Mapping[str, object], *, color: bool) -> str:
    entries = _as_seq(payload.get("providers"))
    if not entries:
        return _dim("No configured or stored provider credentials found.", color=color)
    rows: list[list[str]] = []
    for raw in entries:
        item = _as_mapping(raw)
        if item is None:
            continue
        status = _as_str(item.get("status"), "not_ready")
        provider = _as_str(item.get("provider"))
        label = _as_str(item.get("label")) or provider
        cred_type = _as_str(item.get("type")) or "—"
        source = _as_str(item.get("source")) or "—"
        rows.append([provider, label, _badge(status, color=color), cred_type, source])
    return render_table(["PROVIDER", "NAME", "STATUS", "TYPE", "SOURCE"], rows, color=color)


def render_auth_mutation_human(payload: Mapping[str, object], *, color: bool) -> str:
    status = _as_str(payload.get("status"), "ok")
    provider = _as_str(payload.get("provider"))
    if "removed" in payload:
        removed = bool(payload.get("removed"))
        detail = "credential removed" if removed else "no stored credential found"
        return f"{_badge(status, color=color)} {provider}: {detail}"
    method = _as_str(payload.get("method"), "credential")
    note = _as_str(payload.get("note"))
    text = f"{_badge(status, color=color)} {provider}: stored ({method})"
    return f"{text}\n{_dim(note, color=color)}" if note else text


def render_state_adopt_human(payload: Mapping[str, object], *, color: bool) -> str:
    src = _as_str(payload.get("from_revision_id"), "—")
    dst = _as_str(payload.get("to_revision_id"), "—")
    deactivated = [_as_str(item) for item in _as_seq(payload.get("deactivated_owners")) if _as_str(item)]
    line = f"{_badge('ok', color=color, label='Adopted revision')}  {src[:12]} → {dst[:12]} ({dst})"
    if deactivated:
        line += "\n" + _dim(f"  Deactivated plugins: {', '.join(deactivated)}", color=color)
    return line


def render_doctor_human(payload: Mapping[str, object], *, color: bool) -> str:
    status = _as_str(payload.get("status"), "ok")
    workspace = _as_str(payload.get("workspace"))
    checks = _as_seq(payload.get("checks"))
    lines = [f"{_bold('VoidCode Doctor', color=color)}  {_badge(status, color=color)}  {_dim(workspace, color=color)}", ""]
    status_width = 10
    name_width = max((18, *(_visible_len(_as_str(m.get("name"))) for raw in checks if (m := _as_mapping(raw)) is not None)))
    indent = " " * (2 + status_width + 1 + name_width + 1)
    for raw in checks:
        chk = _as_mapping(raw)
        if chk is None:
            continue
        chk_status = _as_str(chk.get("status"), "ok")
        name = _as_str(chk.get("name"))
        summary = _as_str(chk.get("summary"))
        hint = _as_str(chk.get("hint"))
        summary_lines = summary.splitlines() or [""]
        lines.append(f"  {_pad(_badge(chk_status, color=color), status_width)} {_pad(_bold(name, color=color), name_width)} {summary_lines[0]}")
        for extra in summary_lines[1:]:
            lines.append(f"{indent}{extra}")
        if hint:
            lines.append(f"{indent}{_dim(hint, color=color)}")
    return "\n".join(lines)


def render_rewind_restore_preview_human(payload: Mapping[str, object], *, color: bool) -> str:
    cmd = _as_str(payload.get("command_name"), "snapshots.restore")
    req_id = _as_str(payload.get("request_id"), "")
    suffix = f" ({req_id[:12]})" if req_id else ""
    return _dim(f"  Confirming {cmd}{suffix}…", color=color)


def _format_command_result_human(mapping: Mapping[str, object], *, color: bool) -> str:
    status = _as_str(mapping.get("status"), "ok")
    lines = [_badge(status, color=color)]
    output = _as_str(mapping.get("output"))
    error = _as_str(mapping.get("error"))
    if output.strip():
        lines.append(output.rstrip("\n"))
    if error:
        lines.append(render_error_human(error, color=color))
    confirmation = _as_mapping(mapping.get("confirmation"))
    if confirmation is not None:
        req_id = _as_str(confirmation.get("request_id"))
        cmd = _as_str(confirmation.get("command_name"))
        if req_id:
            label = f" for {cmd}" if cmd else ""
            lines.append(_style(f"Confirmation required{label}: request_id={req_id}", "33", color=color))
    data = mapping.get("data")
    if data is not None and data != {}:
        lines.append(_dim(json.dumps(data, ensure_ascii=False, allow_nan=False), color=color))
    return "\n".join(lines)


def render_rpc_human(rpc_command: str, payload: object, *, color: bool, recovery_prefix: Sequence[str] = ("voidcode",)) -> str:
    mapping = _as_mapping(payload)
    if rpc_command == "catalog" and mapping is not None:
        cmds = _as_seq(mapping.get("commands"))
        rev = _as_str(mapping.get("revision_id"))
        rows: list[list[str]] = []
        for raw in cmds:
            cmd = _as_mapping(raw)
            if cmd is None:
                continue
            name = _as_str(cmd.get("name"))
            owner = _as_str(cmd.get("owner"))
            desc = truncate_one_line(_as_str(cmd.get("description")), 60)
            rows.append([name, owner, desc])
        header = _bold(f"Catalog (revision {rev}):", color=color)
        return header + "\n" + render_table(["COMMAND", "OWNER", "DESCRIPTION"], rows, color=color)
    if rpc_command in ("invoke", "confirm") and mapping is not None:
        return _format_command_result_human(mapping, color=color)
    if rpc_command in ("answer-ask", "cancel-ask") and mapping is not None:
        out_text, err_text = render_run_result_human(mapping, err_color=color, recovery_prefix=recovery_prefix)
        return "\n".join(part for part in (out_text, err_text) if part)
    if rpc_command == "views" and mapping is not None:
        rev = _as_str(mapping.get("revision_id"))
        views = _as_seq(mapping.get("views"))
        if not views:
            return _dim(f"No plugin views (revision {rev}).", color=color)
        rows = []
        for raw in views:
            view = _as_mapping(raw)
            if view is None:
                continue
            data_str = truncate_one_line(json.dumps(view.get("data"), ensure_ascii=False, allow_nan=False), 48)
            rows.append([_as_str(view.get("owner")), _as_str(view.get("name")), _as_str(view.get("view_type")), data_str])
        header = _bold(f"Views (revision {rev}):", color=color)
        return header + "\n" + render_table(["OWNER", "NAME", "TYPE", "DATA"], rows, color=color)
    if rpc_command == "drain" and mapping is not None:
        items = _as_seq(mapping.get("continuations"))
        if not items:
            return _dim("No pending continuations drained.", color=color)
        lines = [_bold(f"Drained {len(items)} continuation(s):", color=color)]
        for raw in items:
            item = _as_mapping(raw)
            if item is None:
                continue
            status = _as_str(item.get("status"), "unknown")
            cid = _as_str(item.get("continuation_id") or item.get("run_id"))[:12]
            detail = _as_str(item.get("error")) or truncate_one_line(_as_str(item.get("output")), 60)
            suffix = f" · {detail}" if detail else ""
            lines.append(f"  {_badge(status, color=color)} {cid}{suffix}")
        return "\n".join(lines)
    if rpc_command == "approval-policies":
        if mapping is not None and "revoked" in mapping:
            revoked = bool(mapping.get("revoked"))
            return _badge("ok" if revoked else "warn", color=color, label="Revoked policy" if revoked else "Policy not found")
        policies = _as_seq(payload)
        if not policies:
            return _dim("No active approval policies.", color=color)
        rows = []
        for raw in policies:
            pol = _as_mapping(raw)
            if pol is None:
                continue
            rows.append(
                [
                    _as_str(pol.get("rule_id")),
                    _as_str(pol.get("tool_name")),
                    _as_str(pol.get("pattern")) or "—",
                    format_timestamp(_as_int(pol.get("created_at"))),
                ]
            )
        return render_table(["RULE ID", "TOOL", "PATTERN", "CREATED"], rows, color=color)
    return json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False)
