"""Pure append-only event projection for ``session.trace`` (span tree + truncation re-read rate)."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from voidcode.core.events import EventType
from voidcode.core.execution import wire_object
from voidcode.core.storage.store import SessionRecord, SessionStatus, SqliteStore
from voidcode.sdk.codec import decode_provider_result, decode_tool_call, decode_tool_result
from voidcode.sdk.services import ArtifactReference
from voidcode.sdk.trace import (
    SessionTraceReport,
    TraceSpan,
    TraceSpanKind,
    TraceSpanStatus,
    TruncationMetrics,
)

logger = logging.getLogger(__name__)


@dataclass
class _MutableSpan:
    span_id: str
    parent_span_id: str | None
    kind: TraceSpanKind
    name: str
    session_id: str
    run_id: str | None
    start_sequence: int
    end_sequence: int | None = None
    status: TraceSpanStatus = "completed"
    elapsed_ms: int | None = None
    ttft_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cost_usd: float | None = None
    owner: str | None = None
    truncated: bool = False
    reread: bool = False
    error_kind: str | None = None
    retry_count: int = 0
    retry_backoff_ms: int = 0
    child_session_id: str | None = None
    degraded: bool = False
    children: list[_MutableSpan] = field(default_factory=list)


@dataclass
class _TruncationAccumulator:
    total_tool_calls: int = 0
    truncated_results: int = 0
    recovered_truncated_results: int = 0
    reread_tool_calls: int = 0

    def to_metrics(self) -> TruncationMetrics:
        truncation_rate = (self.truncated_results / self.total_tool_calls) if self.total_tool_calls > 0 else None
        reread_rate = (self.recovered_truncated_results / self.truncated_results) if self.truncated_results > 0 else None
        return TruncationMetrics(
            total_tool_calls=self.total_tool_calls,
            truncated_results=self.truncated_results,
            recovered_truncated_results=self.recovered_truncated_results,
            reread_tool_calls=self.reread_tool_calls,
            truncation_rate=truncation_rate,
            reread_rate=reread_rate,
        )


def _int_or_none(value: object) -> int | None:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _float_or_none(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _normalize_target_key(raw: str) -> str:
    stripped = raw.strip()
    if not stripped:
        return ""
    if stripped.startswith("proc://"):
        base = stripped.removeprefix("proc://").removesuffix("/stderr").rstrip("/")
        return f"proc://{base}" if base else stripped
    return stripped


def _extract_input_targets(tool_name: str, arguments: Mapping[str, object]) -> set[str]:
    targets: set[str] = set()
    for key in ("path", "uri", "file", "target"):
        val = arguments.get(key)
        if isinstance(val, str) and (norm := _normalize_target_key(val)):
            targets.add(norm)
    pid = arguments.get("process_id")
    if isinstance(pid, str) and (norm := _normalize_target_key(pid)):
        targets.add(norm if norm.startswith("proc://") else f"proc://{norm}")
    pids = arguments.get("process_ids")
    if isinstance(pids, (list, tuple)):
        for item in pids:
            if isinstance(item, str) and (norm := _normalize_target_key(item)):
                targets.add(norm if norm.startswith("proc://") else f"proc://{norm}")
    _ = tool_name
    return targets


def _extract_output_targets(
    payload: Mapping[str, object],
    metadata: Mapping[str, object],
    input_targets: set[str],
) -> tuple[bool, set[str], bool]:
    """Return ``(is_truncated, recoverable_target_keys, degraded)`` from durable tool metadata.

    ``degraded`` marks an undecodable result payload: truncation/targets then
    come from metadata alone and the span must say so via its degraded flag.
    """
    meta_reads = metadata.get("reads")
    clipped_read = False
    produced_targets: set[str] = set(input_targets)
    if isinstance(meta_reads, (list, tuple)):
        for item in meta_reads:
            if not isinstance(item, Mapping):
                continue
            if item.get("clipped") is True:
                clipped_read = True
            path = item.get("path")
            if isinstance(path, str) and (norm := _normalize_target_key(path)):
                produced_targets.add(norm)
    resource_paths = metadata.get("resource_paths")
    if isinstance(resource_paths, (list, tuple)):
        for item in resource_paths:
            if isinstance(item, str) and (norm := _normalize_target_key(item)):
                produced_targets.add(norm)

    is_truncated = bool(metadata.get("truncated")) or clipped_read
    degraded = False
    raw_result = payload.get("result")
    if isinstance(raw_result, Mapping):
        try:
            decoded = decode_tool_result(wire_object(raw_result, "tool result"))
        except TypeError, ValueError:
            decoded = None
            degraded = True
        if decoded is not None:
            if decoded.output.bounds.truncated:
                is_truncated = True
            if decoded.result_reference is not None:
                produced_targets.add(decoded.result_reference.uri)
            ref = decoded.output.bounds.reference
            if isinstance(ref, ArtifactReference):
                produced_targets.add(ref.uri)
            elif isinstance(ref, str) and ref:
                produced_targets.add(_normalize_target_key(ref))
            # Also collect body.resource_uri or process_id (e.g., background/auto-background handoff).
            if decoded.body is not None:
                body_map = decoded.body.as_payload()
                for body_key in ("resource_uri", "output_uri", "history_uri", "agent_uri"):
                    val = body_map.get(body_key)
                    if isinstance(val, str) and (norm := _normalize_target_key(val)):
                        produced_targets.add(norm)
                raw_out = body_map.get("stdout")
                if isinstance(raw_out, Mapping):
                    sha = raw_out.get("sha256")
                    if isinstance(sha, str) and len(sha) == 64:
                        produced_targets.add(f"artifact://{sha}")
    return is_truncated, produced_targets, degraded


def _freeze_span(node: _MutableSpan) -> TraceSpan:
    frozen_children = tuple(_freeze_span(child) for child in sorted(node.children, key=lambda c: (c.start_sequence, c.span_id)))
    return TraceSpan(
        span_id=node.span_id,
        parent_span_id=node.parent_span_id,
        kind=node.kind,
        name=node.name,
        session_id=node.session_id,
        run_id=node.run_id,
        start_sequence=node.start_sequence,
        end_sequence=node.end_sequence,
        status=node.status,
        elapsed_ms=node.elapsed_ms,
        ttft_ms=node.ttft_ms,
        input_tokens=node.input_tokens,
        output_tokens=node.output_tokens,
        cache_read_tokens=node.cache_read_tokens,
        cost_usd=node.cost_usd,
        owner=node.owner,
        truncated=node.truncated,
        reread=node.reread,
        error_kind=node.error_kind,
        retry_count=node.retry_count,
        retry_backoff_ms=node.retry_backoff_ms,
        child_session_id=node.child_session_id,
        degraded=node.degraded,
        children=frozen_children,
    )


def _count_spans(spans: Sequence[TraceSpan]) -> int:
    return sum(1 + _count_spans(span.children) for span in spans)


class TraceProjector:
    """Compute one session's hierarchical Span/TTFT & truncation-reread trace from ``session_events``."""

    def __init__(self, store: SqliteStore) -> None:
        self._store = store

    def report(
        self,
        session: SessionRecord,
        *,
        since_sequence: int = 0,
        until_sequence: int | None = None,
        include_children: bool = True,
    ) -> SessionTraceReport:
        """Project immutable session events into a read-only ``SessionTraceReport``."""
        acc = _TruncationAccumulator()
        visited = {session.session_id}
        roots = self._project_session_roots(
            session,
            parent_span_id=None,
            since_sequence=since_sequence,
            until_sequence=until_sequence,
            include_children=include_children,
            visited=visited,
            acc=acc,
        )
        frozen_roots = tuple(_freeze_span(node) for node in roots)
        return SessionTraceReport(
            session_id=session.session_id,
            since_sequence=since_sequence,
            until_sequence=until_sequence,
            through_sequence=session.last_event_sequence,
            include_children=include_children,
            spans=frozen_roots,
            span_count=_count_spans(frozen_roots),
            truncation=acc.to_metrics(),
        )

    def _project_session_roots(
        self,
        session: SessionRecord,
        *,
        parent_span_id: str | None,
        since_sequence: int,
        until_sequence: int | None,
        include_children: bool,
        visited: set[str],
        acc: _TruncationAccumulator,
    ) -> list[_MutableSpan]:
        session_id = session.session_id
        effective_until = session.last_event_sequence
        if until_sequence is not None and until_sequence < effective_until:
            effective_until = until_sequence
        events = (
            list(
                self._store.events(
                    session_id,
                    after_sequence=since_sequence,
                    until_sequence=effective_until,
                )
            )
            if effective_until > since_sequence
            else []
        )

        roots: list[_MutableSpan] = []
        run_spans: dict[str, _MutableSpan] = {}
        turn_by_dispatch_seq: dict[int, _MutableSpan] = {}
        turn_by_turn_seq: dict[int, _MutableSpan] = {}
        tool_by_invocation: dict[str, _MutableSpan] = {}
        tool_spans_chronological: list[_MutableSpan] = []
        truncated_target_owners: dict[str, set[str]] = {}
        recovered_truncated_spans: set[str] = set()

        def ensure_run(run_id: str, seq: int) -> _MutableSpan:
            existing = run_spans.get(run_id)
            if existing is not None:
                return existing
            status: TraceSpanStatus = "completed"
            if session.run_id == run_id and session.status in (SessionStatus.RUNNING, SessionStatus.WAITING):
                status = "waiting" if session.status is SessionStatus.WAITING else "running"
            node = _MutableSpan(
                span_id=f"run:{session_id}:{run_id}",
                parent_span_id=parent_span_id,
                kind="run",
                name=f"run:{run_id[:8]}",
                session_id=session_id,
                run_id=run_id,
                start_sequence=seq,
                end_sequence=None,
                status=status,
            )
            run_spans[run_id] = node
            roots.append(node)
            return node

        def attach_under_run(run_id: str, child: _MutableSpan) -> None:
            if run_id:
                parent_run = ensure_run(run_id, child.start_sequence)
                child.parent_span_id = parent_run.span_id
                parent_run.children.append(child)
            else:
                child.parent_span_id = parent_span_id
                roots.append(child)

        for ev in events:
            et = ev.event_type
            payload = ev.payload
            run_id = ev.run_id

            if et in (EventType.USER_MESSAGE, EventType.RUN_RESUMED):
                if run_id:
                    run_node = ensure_run(run_id, ev.sequence)
                    run_node.start_sequence = min(run_node.start_sequence, ev.sequence)
                continue

            if et in (EventType.RUN_COMPLETED, EventType.RUN_FAILED, EventType.RUN_INTERRUPTED):
                if run_id:
                    run_node = ensure_run(run_id, ev.sequence)
                    run_node.end_sequence = ev.sequence
                    run_node.status = "completed" if et == EventType.RUN_COMPLETED else "failed" if et == EventType.RUN_FAILED else "interrupted"
                    if (ms := _int_or_none(payload.get("elapsed_ms"))) is not None:
                        run_node.elapsed_ms = ms
                continue

            if et == EventType.PROVIDER_INTENT:
                provider = _str_or_none(payload.get("provider")) or "provider"
                model = _str_or_none(payload.get("model")) or "model"
                node = _MutableSpan(
                    span_id=f"turn:{session_id}:{ev.sequence}",
                    parent_span_id=None,
                    kind="provider_turn",
                    name=f"{provider}/{model}",
                    session_id=session_id,
                    run_id=run_id or None,
                    start_sequence=ev.sequence,
                    status="running" if session.status is SessionStatus.RUNNING and session.run_id == run_id else "interrupted",
                )
                turn_by_dispatch_seq[ev.sequence] = node
                attach_under_run(run_id, node)
                continue

            if et == EventType.PROVIDER_RETRY:
                disp_seq = _int_or_none(payload.get("dispatch_sequence"))
                turn_node = turn_by_dispatch_seq.get(disp_seq) if disp_seq is not None else None
                if turn_node is not None:
                    turn_node.retry_count += 1
                    delay_ms = _int_or_none(payload.get("delay_ms"))
                    if delay_ms is not None and delay_ms > 0:
                        turn_node.retry_backoff_ms += delay_ms
                continue

            if et in (EventType.MODEL_TURN, EventType.PROVIDER_INTERRUPTED):
                disp_seq = _int_or_none(payload.get("dispatch_sequence"))
                turn_node = turn_by_dispatch_seq.get(disp_seq) if disp_seq is not None else None
                if turn_node is None:
                    provider = _str_or_none(payload.get("provider")) or "provider"
                    model = _str_or_none(payload.get("model")) or "model"
                    turn_node = _MutableSpan(
                        span_id=f"turn:{session_id}:{disp_seq or ev.sequence}",
                        parent_span_id=None,
                        kind="provider_turn",
                        name=f"{provider}/{model}",
                        session_id=session_id,
                        run_id=run_id or None,
                        start_sequence=disp_seq or ev.sequence,
                    )
                    attach_under_run(run_id, turn_node)
                turn_node.end_sequence = ev.sequence
                turn_node.elapsed_ms = _int_or_none(payload.get("elapsed_ms"))
                if et == EventType.PROVIDER_INTERRUPTED:
                    turn_node.status = "interrupted"
                    turn_node.error_kind = "provider_error"
                else:
                    turn_node.status = "completed"
                    turn_node.ttft_ms = _int_or_none(payload.get("ttft_ms"))
                    try:
                        decoded_turn = decode_provider_result(wire_object(payload["result"], "model turn"))
                    except KeyError, TypeError, ValueError:
                        decoded_turn = None
                        turn_node.degraded = True
                    if decoded_turn is not None and decoded_turn.usage is not None:
                        usage = decoded_turn.usage
                        turn_node.input_tokens = usage.input_tokens
                        turn_node.output_tokens = usage.output_tokens
                        turn_node.cache_read_tokens = usage.cache_read_tokens
                        turn_node.cost_usd = _float_or_none(payload.get("cost_usd"))
                        if turn_node.cost_usd is None:
                            turn_node.cost_usd = _float_or_none(usage.cost_usd)
                turn_by_turn_seq[ev.sequence] = turn_node
                continue

            if et == EventType.MODEL_QUERY:
                provider = _str_or_none(payload.get("provider")) or "provider"
                model = _str_or_none(payload.get("model")) or "model"
                raw_usage = payload.get("usage")
                q_node = _MutableSpan(
                    span_id=f"query:{session_id}:{ev.sequence}",
                    parent_span_id=None,
                    kind="model_query",
                    name=f"{provider}/{model}",
                    session_id=session_id,
                    run_id=run_id or None,
                    start_sequence=ev.sequence,
                    end_sequence=ev.sequence,
                    status="completed",
                    elapsed_ms=_int_or_none(payload.get("elapsed_ms")),
                    owner=_str_or_none(payload.get("owner")),
                    input_tokens=_int_or_none(raw_usage.get("input_tokens")) if isinstance(raw_usage, Mapping) else None,
                    output_tokens=_int_or_none(raw_usage.get("output_tokens")) if isinstance(raw_usage, Mapping) else None,
                    cache_read_tokens=_int_or_none(raw_usage.get("cache_read_tokens")) if isinstance(raw_usage, Mapping) else None,
                    cost_usd=_float_or_none(payload.get("cost_usd"))
                    or (_float_or_none(raw_usage.get("cost_usd")) if isinstance(raw_usage, Mapping) else None),
                )
                attach_under_run(run_id, q_node)
                continue

            if et == EventType.TOOL_INTENT:
                inv_id = _str_or_none(payload.get("invocation_id")) or f"seq:{ev.sequence}"
                tool_name = "tool"
                intent_degraded = False
                raw_call = payload.get("call")
                if isinstance(raw_call, Mapping):
                    try:
                        decoded_call = decode_tool_call(wire_object(raw_call, "tool call"))
                        tool_name = decoded_call.tool_name
                    except TypeError, ValueError:
                        intent_degraded = True
                        tool_name = _str_or_none(raw_call.get("tool_name")) or "tool"
                batch_seq = _int_or_none(payload.get("batch_sequence"))
                parent_turn = turn_by_turn_seq.get(batch_seq) if batch_seq is not None else None
                tool_node = _MutableSpan(
                    span_id=f"tool:{session_id}:{inv_id}",
                    parent_span_id=parent_turn.span_id if parent_turn is not None else None,
                    kind="tool",
                    name=tool_name,
                    session_id=session_id,
                    run_id=run_id or None,
                    start_sequence=ev.sequence,
                    status="running",
                    owner=_str_or_none(payload.get("owner")),
                    degraded=intent_degraded,
                )
                tool_by_invocation[inv_id] = tool_node
                tool_spans_chronological.append(tool_node)
                if parent_turn is not None:
                    parent_turn.children.append(tool_node)
                else:
                    attach_under_run(run_id, tool_node)
                continue

            if et in (EventType.TOOL_COMPLETED, EventType.TOOL_INTERRUPTED):
                inv_id = _str_or_none(payload.get("invocation_id"))
                raw_call = payload.get("call")
                tool_name = "tool"
                call_args: Mapping[str, object] = {}
                call_degraded = False
                if isinstance(raw_call, Mapping):
                    try:
                        decoded_call = decode_tool_call(wire_object(raw_call, "tool call"))
                        tool_name = decoded_call.tool_name
                        call_args = decoded_call.arguments
                    except TypeError, ValueError:
                        call_degraded = True
                        tool_name = _str_or_none(raw_call.get("tool_name")) or "tool"
                        raw_args = raw_call.get("arguments")
                        if isinstance(raw_args, Mapping):
                            call_args = raw_args
                tool_node = tool_by_invocation.get(inv_id) if inv_id is not None else None
                if tool_node is None:
                    batch_seq = _int_or_none(payload.get("batch_sequence"))
                    parent_turn = turn_by_turn_seq.get(batch_seq) if batch_seq is not None else None
                    tool_node = _MutableSpan(
                        span_id=f"tool:{session_id}:{inv_id or ev.sequence}",
                        parent_span_id=parent_turn.span_id if parent_turn is not None else None,
                        kind="tool",
                        name=tool_name,
                        session_id=session_id,
                        run_id=run_id or None,
                        start_sequence=ev.sequence,
                    )
                    tool_spans_chronological.append(tool_node)
                    if parent_turn is not None:
                        parent_turn.children.append(tool_node)
                    else:
                        attach_under_run(run_id, tool_node)

                raw_meta = payload.get("fact_metadata")
                meta: Mapping[str, object] = raw_meta if isinstance(raw_meta, Mapping) else {}
                tool_node.end_sequence = ev.sequence
                tool_node.elapsed_ms = _int_or_none(payload.get("elapsed_ms"))
                tool_node.owner = tool_node.owner or _str_or_none(meta.get("owner"))
                error_kind = _str_or_none(meta.get("error_kind"))
                tool_node.error_kind = error_kind
                if et == EventType.TOOL_INTERRUPTED:
                    tool_node.status = "interrupted"
                else:
                    tool_node.status = "failed" if error_kind is not None else "completed"

                input_targets = _extract_input_targets(tool_name, call_args)
                is_truncated, output_targets, result_degraded = _extract_output_targets(payload, meta, input_targets)

                # Re-read recovery attribution: if this tool's inputs/reads address a target previously
                # truncated by an earlier tool call in the same session, mark both sides truthfully.
                prior_owners: set[str] = set()
                read_or_input_keys = set(input_targets)
                if isinstance((meta_reads := meta.get("reads")), (list, tuple)):
                    for read_entry in meta_reads:
                        if isinstance(read_entry, Mapping) and isinstance((p := read_entry.get("path")), str):
                            if norm := _normalize_target_key(p):
                                read_or_input_keys.add(norm)
                for key in read_or_input_keys:
                    owners = truncated_target_owners.get(key)
                    if owners:
                        prior_owners.update(o for o in owners if o != tool_node.span_id)

                is_reread = bool(prior_owners)
                tool_node.degraded = tool_node.degraded or call_degraded or result_degraded
                tool_node.truncated = is_truncated
                tool_node.reread = is_reread

                acc.total_tool_calls += 1
                if is_reread:
                    acc.reread_tool_calls += 1
                    for prior_id in prior_owners:
                        if prior_id not in recovered_truncated_spans:
                            recovered_truncated_spans.add(prior_id)
                            acc.recovered_truncated_results += 1

                if is_truncated:
                    acc.truncated_results += 1
                    for target_key in output_targets:
                        truncated_target_owners.setdefault(target_key, set()).add(tool_node.span_id)
                continue

            if et == EventType.CHILD_SPAWNED and include_children:
                logical_child_id = _str_or_none(payload.get("child_session_id"))
                if logical_child_id is None:
                    continue
                child_id = self._store.resolve_child_binding(session_id, logical_child_id)
                if child_id in visited:
                    continue
                try:
                    child_session = self._store.session(child_id)
                except Exception:
                    # Unresolvable child binding: absent from this trace, not fatal,
                    # but never silent — a missing subtree must leave a log trace.
                    logger.warning("trace omits child %s of session %s: session lookup failed", child_id, session_id, exc_info=True)
                    continue
                visited.add(child_id)
                label = _str_or_none(payload.get("label")) or logical_child_id[:8]
                # Associate with the spawning tool span in the same run if still active/matching range.
                parent_tool = next(
                    (
                        t
                        for t in reversed(tool_spans_chronological)
                        if t.run_id == (run_id or None)
                        and t.start_sequence <= ev.sequence
                        and (t.end_sequence is None or ev.sequence <= t.end_sequence)
                    ),
                    None,
                )
                child_status: TraceSpanStatus = (
                    "completed"
                    if child_session.status is SessionStatus.COMPLETED
                    else "failed"
                    if child_session.status is SessionStatus.FAILED
                    else "interrupted"
                    if child_session.status is SessionStatus.INTERRUPTED
                    else "waiting"
                    if child_session.status is SessionStatus.WAITING
                    else "running"
                )
                child_node = _MutableSpan(
                    span_id=f"child:{session_id}:{child_id}",
                    parent_span_id=None,
                    kind="child_session",
                    name=f"child:{label}",
                    session_id=child_id,
                    run_id=child_session.run_id,
                    start_sequence=ev.sequence,
                    end_sequence=ev.sequence,
                    status=child_status,
                    child_session_id=child_id,
                )
                if parent_tool is not None:
                    child_node.parent_span_id = parent_tool.span_id
                    parent_tool.children.append(child_node)
                else:
                    attach_under_run(run_id, child_node)
                sub_roots = self._project_session_roots(
                    child_session,
                    parent_span_id=child_node.span_id,
                    since_sequence=0,
                    until_sequence=None,
                    include_children=True,
                    visited=visited,
                    acc=acc,
                )
                child_node.children.extend(sub_roots)
                # Populate child_session elapsed_ms from single child run if present.
                if len(sub_roots) == 1 and sub_roots[0].elapsed_ms is not None:
                    child_node.elapsed_ms = sub_roots[0].elapsed_ms

        return roots
