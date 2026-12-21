"""Terminal-aware human renderers and JSON/text output negotiation for the CLI."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Literal, TextIO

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


def format_timestamp(epoch_seconds: int | float | None) -> str:
    """Format a Unix timestamp in local wall-clock time."""
    if epoch_seconds is None or epoch_seconds <= 0:
        return "—"
    try:
        return datetime.fromtimestamp(float(epoch_seconds)).strftime("%Y-%m-%d %H:%M")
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


def render_run_progress_event(event_type: str, payload: Mapping[str, object], *, color: bool) -> str | None:
    """Format one concise progress line for stderr during interactive CLI ``run``."""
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
        tool_name = _as_str(payload.get("tool_name"), "tool")
        request_id = _as_str(payload.get("request_id"), "")
        return _style(f"  ⏸ approval required: {tool_name} ({request_id})", "33", color=color)
    if event_type == "core.ask_requested":
        request_id = _as_str(payload.get("request_id"), "")
        return _style(f"  ? input requested ({request_id})", "33", color=color)
    if event_type == "core.child_spawned":
        child_id = _as_str(payload.get("child_session_id"), "")[:10]
        return _dim(f"  ↳ spawned child {child_id}", color=color)
    if event_type == "core.child_finished":
        child_id = _as_str(payload.get("child_session_id"), "")[:10]
        status = _as_str(payload.get("status"), "done")
        return _dim(f"  ↵ child {child_id} ({status})", color=color)
    return None


def render_run_result_human(
    payload: Mapping[str, object],
    *,
    usage: Mapping[str, object] | None = None,
    elapsed_ms: int | None = None,
    color: bool = False,
    err_color: bool = False,
    quiet: bool = False,
) -> tuple[str, str | None]:
    """Render ``run``/``resume`` outcome: clean answer on stdout, compact metadata footer on stderr."""
    status = _as_str(payload.get("status"), "unknown")
    session_id = _as_str(payload.get("session_id"), "")
    output = _as_str(payload.get("output"), "")
    error = _as_str(payload.get("error"), "")
    pending_approval = _as_mapping(payload.get("pending_approval"))
    pending_ask = _as_mapping(payload.get("pending_ask"))

    stdout_parts: list[str] = []
    if output.strip():
        stdout_parts.append(output.rstrip("\n"))
    if error:
        stdout_parts.append(f"{_badge('failed', color=color, label='Error')}: {error}")
    elif not output.strip() and status != "completed":
        stdout_parts.append(_badge(status, color=color))
    stdout_text = "\n".join(stdout_parts)

    if quiet:
        return stdout_text, None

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

    footer_lines = [_dim(" · ".join(meta), color=err_color)]
    if pending_approval is not None:
        req_id = _as_str(pending_approval.get("request_id"), _as_str(pending_approval.get("approval_request_id"), ""))
        tool_name = _as_str(pending_approval.get("tool_name"), "")
        if req_id:
            footer_lines.append(
                _style(
                    f"Approval needed{f' for {tool_name}' if tool_name else ''}: "
                    f"voidcode resume {session_id} --approval-request-id {req_id} --decision allow",
                    "33",
                    color=err_color,
                )
            )
    if pending_ask is not None:
        req_id = _as_str(pending_ask.get("request_id"), "")
        if req_id:
            rev = _as_str(payload.get("revision_id"))
            footer_lines.append(
                _style(
                    f"Ask parked: voidcode rpc answer-ask {session_id} {req_id} --values '{{...}}' --expected-revision {rev}",
                    "33",
                    color=err_color,
                )
            )
    return stdout_text, "\n".join(footer_lines)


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
        rows.append([_cyan(sid[:12], color=color), seq, role, snippet])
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
        parts = [f"{kind}:{name}", _badge(status, color=color), elapsed]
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
            turn = str(_as_int(pt.get("turn")) or 0)
            preview = truncate_one_line(_as_str(pt.get("prompt_preview") or pt.get("content")), 64)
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
            lines.append(f"  - {_as_str(blocker.get('kind'))}: session={b_sess} ref={b_ref}")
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
    return f"{_badge('ok' if status != 'failed' else 'failed', color=color, label=label)} session {_cyan(sid, color=color)}"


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
    applied = bool(payload.get("applied", False))
    total_bytes = sum(_as_int(m.get("bytes")) or 0 for x in (*artifacts, *spool) if (m := _as_mapping(x)) is not None)
    if not artifacts and not spool:
        return _dim("No unreferenced artifacts or expired process spool files found.", color=color)
    mode_label = "Reclaimed" if applied else "Dry-run"
    lines = [
        f"{_badge('ok' if applied else 'warn', color=color, label=mode_label)} · "
        f"{len(artifacts)} artifact(s), {len(spool)} spool group(s) · {format_bytes(total_bytes)}"
    ]
    if not applied:
        lines.append(_dim("Run `voidcode state gc --confirm` after stopping running sessions to delete these files.", color=color))
    return "\n".join(lines)


def render_auth_check_human(payload: Mapping[str, object], *, color: bool) -> str:
    status = _as_str(payload.get("status"), "not_ready")
    provider = _as_str(payload.get("provider"))
    cred_type = _as_str(payload.get("type")) or "—"
    source = _as_str(payload.get("source")) or "—"
    error = _as_str(payload.get("error"))
    msg = f"{_badge(status, color=color)}  {provider:<18} type={cred_type:<8} source={source}"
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


def render_doctor_human(payload: Mapping[str, object], *, color: bool) -> str:
    status = _as_str(payload.get("status"), "ok")
    workspace = _as_str(payload.get("workspace"))
    checks = _as_seq(payload.get("checks"))
    lines = [f"{_bold('VoidCode Doctor', color=color)}  {_badge(status, color=color)}  {_dim(workspace, color=color)}", ""]
    for raw in checks:
        chk = _as_mapping(raw)
        if chk is None:
            continue
        chk_status = _as_str(chk.get("status"), "ok")
        name = _as_str(chk.get("name"))
        summary = _as_str(chk.get("summary"))
        hint = _as_str(chk.get("hint"))
        lines.append(f"  {_badge(chk_status, color=color):<10} {_bold(name, color=color):<16} {summary}")
        if hint:
            lines.append(f"             {_dim(hint, color=color)}")
    return "\n".join(lines)


def render_rpc_human(rpc_command: str, payload: object, *, color: bool) -> str:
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
        header = _bold(f"Catalog (revision {rev[:12]}):", color=color)
        return header + "\n" + render_table(["COMMAND", "OWNER", "DESCRIPTION"], rows, color=color)
    return json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False)
