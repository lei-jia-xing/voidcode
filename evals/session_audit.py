"""Read-only telemetry audit over VoidCode SQLite session databases (inspired by OMP session-stats)."""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TypeIs
from urllib.parse import quote

_EDIT_TOOL_NAMES = frozenset({"edit", "write", "range_edit", "ast_grep_replace", "lsp_apply"})
_FOLLOWUP_WINDOW_CALLS = 2


@dataclass(frozen=True, slots=True)
class ToolAuditRow:
    """Aggregate call reliability, latency, truncation, and top errors for one tool."""

    tool_name: str
    calls: int
    succeeded: int
    failed: int
    success_rate: float
    truncated: int
    avg_elapsed_ms: float
    top_errors: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class SessionHotspot:
    """High-cost or high-retry session surfaced for transcript review."""

    session_id: str
    status: str
    turns: int
    failed_tools: int
    input_tokens: int
    output_tokens: int
    cost_usd: float
    summary: str


@dataclass(frozen=True, slots=True)
class SessionAuditReport:
    """System-level telemetry digest over a VoidCode ``voidcode.db`` store."""

    db_path: str
    sessions: int
    completed_sessions: int
    failed_sessions: int
    interrupted_sessions: int
    turns: int
    total_input_tokens: int
    total_output_tokens: int
    total_cache_read_tokens: int
    cache_hit_rate: float
    total_cost_usd: float
    avg_turn_ms: float
    avg_tool_schema_chars: float
    schema_to_prompt_ratio: float
    edit_calls: int
    edit_followup_repairs: int
    stale_read_blocks: int
    tools: tuple[ToolAuditRow, ...]
    error_reasons: tuple[tuple[str, int], ...]
    hotspots: tuple[SessionHotspot, ...]
    avg_ttft_ms: float = 0.0
    has_unknown_usage_turns: int = 0

    def as_payload(self) -> dict[str, object]:
        return asdict(self)


def _is_int(value: object) -> TypeIs[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: object) -> TypeIs[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _summarize_prompt(content: object, *, limit: int = 80) -> str:
    if not isinstance(content, str):
        return ""
    collapsed = " ".join(content.split())
    if len(collapsed) > limit:
        return collapsed[: limit - 3] + "..."
    return collapsed


def _extract_tool_name(payload: Mapping[str, object]) -> str:
    call = payload.get("call")
    if isinstance(call, Mapping):
        name = call.get("tool_name")
        if isinstance(name, str) and name:
            return name
    result = payload.get("result")
    if isinstance(result, Mapping):
        name = result.get("tool_name")
        if isinstance(name, str) and name:
            return name
    return "unknown"


def extract_tool_error_reason(payload: Mapping[str, object]) -> str:
    """Extract a concise diagnostic reason from a ``core.tool_completed`` payload."""
    result = payload.get("result")
    if isinstance(result, Mapping):
        diag = result.get("diagnostics")
        if isinstance(diag, Mapping):
            details = diag.get("details")
            if isinstance(details, Mapping):
                reason = details.get("reason")
                if isinstance(reason, str) and reason:
                    return reason
            kind = diag.get("kind")
            if isinstance(kind, str) and kind:
                return kind
    fact_meta = payload.get("fact_metadata")
    if isinstance(fact_meta, Mapping):
        error_kind = fact_meta.get("error_kind")
        if isinstance(error_kind, str) and error_kind:
            return error_kind
    if isinstance(result, Mapping):
        error = result.get("error")
        if isinstance(error, str) and error.strip():
            first_line = " ".join(error.splitlines()[0].split())
            if first_line:
                return first_line[:60]
    return "unknown"


def _extract_tool_paths(payload: Mapping[str, object]) -> tuple[str, ...]:
    paths: list[str] = []
    fact_meta = payload.get("fact_metadata")
    if isinstance(fact_meta, Mapping):
        raw_changes = fact_meta.get("changes")
        if isinstance(raw_changes, list):
            for item in raw_changes:
                if isinstance(item, Mapping):
                    path = item.get("path")
                    if isinstance(path, str) and path:
                        paths.append(path)
    call = payload.get("call")
    if isinstance(call, Mapping):
        args = call.get("arguments")
        if isinstance(args, Mapping):
            arg_path = args.get("path")
            if isinstance(arg_path, str) and arg_path:
                paths.append(arg_path)
            raw_edits = args.get("edits")
            if isinstance(raw_edits, list):
                for item in raw_edits:
                    if isinstance(item, Mapping):
                        edit_path = item.get("path")
                        if isinstance(edit_path, str) and edit_path:
                            paths.append(edit_path)
    return tuple(dict.fromkeys(paths))


def audit_session_db(db_path: Path | str, *, limit_sessions: int | None = None, top_hotspots: int = 10) -> SessionAuditReport:
    """Compute tool reliability, cache hit rate, edit-followup repairs, and session hotspots strictly read-only."""
    resolved = Path(db_path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"session database does not exist: {resolved}")
    uri = f"file:{quote(str(resolved), safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        sess_query = "SELECT session_id, status FROM sessions ORDER BY updated_at DESC"
        params: tuple[object, ...] = ()
        if limit_sessions is not None:
            if limit_sessions < 1:
                raise ValueError("limit_sessions must be >= 1")
            sess_query += " LIMIT ?"
            params = (limit_sessions,)
        session_rows = conn.execute(sess_query, params).fetchall()
        selected_ids = [str(row[0]) for row in session_rows]
        session_status = {str(row[0]): str(row[1]) for row in session_rows}
        session_summary: dict[str, str] = {}

        completed_sessions = sum(1 for status in session_status.values() if status == "completed")
        failed_sessions = sum(1 for status in session_status.values() if status == "failed")
        interrupted_sessions = sum(1 for status in session_status.values() if status == "interrupted")

        turns = 0
        total_in = 0
        total_out = 0
        total_cache = 0
        total_cost = 0.0
        unknown_usage_turns = 0
        turn_elapsed_total = 0.0
        turn_elapsed_count = 0
        ttft_total = 0.0
        ttft_count = 0
        schema_chars_total = 0
        prompt_chars_total = 0
        intent_count = 0

        tool_calls: Counter[str] = Counter()
        tool_ok: Counter[str] = Counter()
        tool_fail: Counter[str] = Counter()
        tool_trunc: Counter[str] = Counter()
        tool_elapsed_sum: dict[str, float] = defaultdict(float)
        tool_elapsed_count: Counter[str] = Counter()
        tool_errors: dict[str, Counter[str]] = defaultdict(Counter)
        all_errors: Counter[str] = Counter()

        per_sess_turns: Counter[str] = Counter()
        per_sess_fail_tools: Counter[str] = Counter()
        per_sess_in: Counter[str] = Counter()
        per_sess_out: Counter[str] = Counter()
        per_sess_cost: dict[str, float] = defaultdict(float)

        edit_calls = 0
        edit_followup_repairs = 0
        stale_read_blocks = 0
        recent_edits: dict[str, list[tuple[int, set[str]]]] = defaultdict(list)
        sess_tool_index: Counter[str] = Counter()

        if selected_ids:
            placeholders = ",".join("?" for _ in selected_ids)
            event_rows = conn.execute(
                f"""
                SELECT session_id, sequence, event_type, payload_json
                FROM session_events
                WHERE session_id IN ({placeholders})
                  AND event_type IN ('core.user_message', 'core.provider_intent', 'core.model_turn', 'core.tool_completed')
                ORDER BY session_id, sequence
                """,
                tuple(selected_ids),
            ).fetchall()
        else:
            event_rows = []

        for raw_sid, _seq, event_type, raw_payload in event_rows:
            sid = str(raw_sid)
            payload = json.loads(str(raw_payload))
            if not isinstance(payload, dict):
                continue
            if event_type == "core.user_message":
                if sid not in session_summary:
                    summary = _summarize_prompt(payload.get("content"))
                    if summary:
                        session_summary[sid] = summary
            elif event_type == "core.provider_intent":
                window = payload.get("request_window")
                if isinstance(window, Mapping):
                    raw_schema_chars = window.get("tool_schema_characters")
                    raw_msg_chars = window.get("message_characters")
                    schema_chars = raw_schema_chars if _is_int(raw_schema_chars) else 0
                    msg_chars = raw_msg_chars if _is_int(raw_msg_chars) else 0
                    schema_chars_total += schema_chars
                    prompt_chars_total += schema_chars + msg_chars
                    intent_count += 1
            elif event_type == "core.model_turn":
                turns += 1
                per_sess_turns[sid] += 1
                elapsed = payload.get("elapsed_ms")
                if _is_finite_number(elapsed):
                    turn_elapsed_total += float(elapsed)
                    turn_elapsed_count += 1
                ttft = payload.get("ttft_ms")
                if _is_finite_number(ttft):
                    ttft_total += float(ttft)
                    ttft_count += 1
                raw_result = payload.get("result")
                usage: object = raw_result.get("usage") if isinstance(raw_result, Mapping) else None
                if not isinstance(usage, Mapping):
                    usage = payload.get("usage")
                raw_top_cost = payload.get("cost_usd")
                if isinstance(usage, Mapping):
                    raw_in = usage.get("input_tokens")
                    raw_out = usage.get("output_tokens")
                    raw_cache = usage.get("cache_read_tokens")
                    raw_cost = usage.get("cost_usd")
                    if _is_int(raw_in):
                        total_in += raw_in
                        per_sess_in[sid] += raw_in
                    if _is_int(raw_out):
                        total_out += raw_out
                        per_sess_out[sid] += raw_out
                    if _is_int(raw_cache):
                        total_cache += raw_cache
                    cost_value = raw_cost if _is_finite_number(raw_cost) else (raw_top_cost if _is_finite_number(raw_top_cost) else None)
                    if cost_value is not None:
                        total_cost += float(cost_value)
                        per_sess_cost[sid] += float(cost_value)
                    if not (_is_int(raw_in) and _is_int(raw_out) and cost_value is not None):
                        unknown_usage_turns += 1
                else:
                    if _is_finite_number(raw_top_cost):
                        total_cost += float(raw_top_cost)
                        per_sess_cost[sid] += float(raw_top_cost)
                    unknown_usage_turns += 1
            elif event_type == "core.tool_completed":
                idx = sess_tool_index[sid]
                sess_tool_index[sid] = idx + 1
                name = _extract_tool_name(payload)
                result = payload.get("result")
                result_ok = isinstance(result, Mapping) and result.get("status") == "ok"
                tool_calls[name] += 1
                if result_ok:
                    tool_ok[name] += 1
                else:
                    tool_fail[name] += 1
                    per_sess_fail_tools[sid] += 1
                    reason = extract_tool_error_reason(payload)
                    tool_errors[name][reason] += 1
                    all_errors[reason] += 1
                    if reason == "stale_read":
                        stale_read_blocks += 1
                fact_meta = payload.get("fact_metadata")
                if isinstance(fact_meta, Mapping) and fact_meta.get("truncated") is True:
                    tool_trunc[name] += 1
                elapsed = payload.get("elapsed_ms")
                if _is_finite_number(elapsed):
                    tool_elapsed_sum[name] += float(elapsed)
                    tool_elapsed_count[name] += 1
                if name in _EDIT_TOOL_NAMES:
                    edit_calls += 1
                    touched = set(_extract_tool_paths(payload))
                    if touched:
                        prior = recent_edits[sid]
                        if any(idx - prev_idx <= _FOLLOWUP_WINDOW_CALLS and (touched & prev_paths) for prev_idx, prev_paths in prior):
                            edit_followup_repairs += 1
                        prior.append((idx, touched))
                        # Keep only the active followup window per session.
                        recent_edits[sid] = [item for item in prior if idx - item[0] <= _FOLLOWUP_WINDOW_CALLS]

        tool_rows = tuple(
            ToolAuditRow(
                tool_name=name,
                calls=calls,
                succeeded=tool_ok[name],
                failed=tool_fail[name],
                success_rate=(tool_ok[name] / calls) if calls else 0.0,
                truncated=tool_trunc[name],
                avg_elapsed_ms=(tool_elapsed_sum[name] / tool_elapsed_count[name]) if tool_elapsed_count[name] else 0.0,
                top_errors=tuple(tool_errors[name].most_common(3)),
            )
            for name, calls in tool_calls.most_common()
        )
        hotspots = tuple(
            sorted(
                (
                    SessionHotspot(
                        session_id=sid,
                        status=session_status[sid],
                        turns=per_sess_turns[sid],
                        failed_tools=per_sess_fail_tools[sid],
                        input_tokens=per_sess_in[sid],
                        output_tokens=per_sess_out[sid],
                        cost_usd=per_sess_cost[sid],
                        summary=session_summary.get(sid, ""),
                    )
                    for sid in selected_ids
                    if per_sess_turns[sid] > 0 or per_sess_fail_tools[sid] > 0
                ),
                key=lambda item: (item.failed_tools, item.cost_usd, item.input_tokens),
                reverse=True,
            )[: max(0, top_hotspots)]
        )
        return SessionAuditReport(
            db_path=str(resolved),
            sessions=len(selected_ids),
            completed_sessions=completed_sessions,
            failed_sessions=failed_sessions,
            interrupted_sessions=interrupted_sessions,
            turns=turns,
            total_input_tokens=total_in,
            total_output_tokens=total_out,
            total_cache_read_tokens=total_cache,
            cache_hit_rate=(total_cache / total_in) if total_in > 0 else 0.0,
            total_cost_usd=total_cost,
            avg_turn_ms=(turn_elapsed_total / turn_elapsed_count) if turn_elapsed_count else 0.0,
            avg_tool_schema_chars=(schema_chars_total / intent_count) if intent_count else 0.0,
            schema_to_prompt_ratio=(schema_chars_total / prompt_chars_total) if prompt_chars_total else 0.0,
            edit_calls=edit_calls,
            edit_followup_repairs=edit_followup_repairs,
            stale_read_blocks=stale_read_blocks,
            tools=tool_rows,
            error_reasons=tuple(all_errors.most_common(10)),
            hotspots=hotspots,
            avg_ttft_ms=(ttft_total / ttft_count) if ttft_count else 0.0,
            has_unknown_usage_turns=unknown_usage_turns,
        )
    finally:
        conn.close()


def format_session_audit(report: SessionAuditReport) -> str:
    """Render a compact human-readable Markdown digest of a ``SessionAuditReport``."""
    ttft_suffix = f" · avg ttft `{report.avg_ttft_ms:.0f} ms`" if report.avg_ttft_ms > 0 else ""
    cost_label = f"`${report.total_cost_usd:.4f}`"
    if report.has_unknown_usage_turns > 0:
        cost_label += f" ({report.has_unknown_usage_turns} turns unknown usage)"
    lines = [
        f"## Session Audit: `{report.db_path}`",
        "",
        (
            f"- **Sessions**: {report.sessions} "
            f"(completed={report.completed_sessions}, failed={report.failed_sessions}, interrupted={report.interrupted_sessions})"
        ),
        f"- **Turns**: {report.turns} · avg turn `{report.avg_turn_ms:.0f} ms`{ttft_suffix}",
        (
            f"- **Tokens**: in=`{report.total_input_tokens}` · out=`{report.total_output_tokens}` "
            f"· cache=`{report.total_cache_read_tokens}` (`{report.cache_hit_rate * 100:.1f}%` hit) · cost={cost_label}"
        ),
        f"- **Schema tax**: avg `{report.avg_tool_schema_chars:.0f}` chars/intent (`{report.schema_to_prompt_ratio * 100:.1f}%` of prompt window)",
        (
            f"- **Edit health**: `{report.edit_calls}` calls · `{report.edit_followup_repairs}` "
            f"same-file followup repairs (within {_FOLLOWUP_WINDOW_CALLS} calls) · `{report.stale_read_blocks}` stale_read blocks"
        ),
    ]
    if report.tools:
        lines.extend(["", "| Tool | Calls | OK% | Failed | Trunc | Avg ms | Top errors |", "| --- | ---: | ---: | ---: | ---: | ---: | --- |"])
        for row in report.tools:
            errs = ", ".join(f"{reason}({count})" for reason, count in row.top_errors) or "-"
            lines.append(
                f"| `{row.tool_name}` | {row.calls} | {row.success_rate * 100:.0f}% | "
                f"{row.failed} | {row.truncated} | {row.avg_elapsed_ms:.0f} | {errs} |"
            )
    if report.error_reasons:
        lines.extend(["", "**Top Error Reasons**: " + ", ".join(f"`{reason}`={count}" for reason, count in report.error_reasons)])
    if report.hotspots:
        lines.extend(
            [
                "",
                "| Hotspot Session | Status | Turns | Fail Tools | In Tok | Cost | Summary |",
                "| --- | --- | ---: | ---: | ---: | ---: | --- |",
            ]
        )
        for item in report.hotspots:
            lines.append(
                f"| `{item.session_id[:12]}` | {item.status} | {item.turns} | "
                f"{item.failed_tools} | {item.input_tokens} | ${item.cost_usd:.4f} | {item.summary} |"
            )
    return "\n".join(lines)
