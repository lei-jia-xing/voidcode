"""The ``wait`` convergence tool for child sessions and supervised background processes."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import ClassVar

from voidcode.capabilities.worktrees import load_worktree_for_child
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.resources import ResourceReadRequest, ResourceUnavailable
from voidcode.sdk.services import ChildWaitCycleError, PluginServices
from voidcode.sdk.tools import (
    PydanticTool,
    TextOutput,
    ToolDefinition,
    ToolEffect,
    ToolResult,
    ToolSuccess,
)

from .args import WaitArgsModel
from .bodies import WaitBody, _failure, _stopped_failure
from .child import _parent_stopped, emit_progress_note
from .output import _resource_caller
from .rendering import _header, _pending_entries, _pending_text, _render_outcomes
from .state import _store
from .worktrees import _settle_child_worktree, _worktree_changes, _worktree_lines

_WAIT_PROCESS_DEFAULT_TIMEOUT = 30.0
_WAIT_PROCESS_POLL_SECONDS = 0.05
_WAIT_PROCESS_PREVIEW_BYTES = 4096


def _read_process_snapshot(process_id: str, *, services: PluginServices, fetch_preview: bool) -> tuple[dict[str, object], bool]:
    """Read one ``proc://`` snapshot and indicate whether it is still running."""
    uri = f"proc://{process_id}"
    page = services.read_resource(ResourceReadRequest(uri=uri, byte_offset=0, byte_limit=_WAIT_PROCESS_PREVIEW_BYTES))
    if page is None:
        return (
            {
                "process_id": process_id,
                "resource_uri": uri,
                "status": "not_found",
                "running": None,
                "logs_available": False,
            },
            False,
        )
    body = dict(page.body) if page.body is not None else {}
    status_val = body.get("status")
    if status_val == "evicted":
        return (
            {
                "process_id": process_id,
                "resource_uri": uri,
                "status": "evicted",
                "running": False,
                "exit_code": body.get("exit_code"),
                "logs_available": False,
                "tail_preview": body.get("tail_preview"),
                "evicted_at": body.get("evicted_at"),
            },
            False,
        )
    if status_val == "unknown_not_supervised":
        snap: dict[str, object] = {
            "process_id": process_id,
            "resource_uri": uri,
            "status": "unknown_not_supervised",
            "running": None,
            "exit_code": body.get("last_recorded_exit_code"),
            "last_recorded_state": body.get("last_recorded_state"),
            "logs_available": False,
        }
        if body.get("restart_orphan"):
            snap["restart_orphan"] = True
        return snap, False

    running = bool(body.get("running"))
    if running and not fetch_preview:
        return {"process_id": process_id, "resource_uri": uri, "status": "running", "running": True}, True

    total_bytes = body.get("total_bytes")
    tail_body = body
    if isinstance(total_bytes, int) and total_bytes > _WAIT_PROCESS_PREVIEW_BYTES:
        tail_offset = max(0, total_bytes - _WAIT_PROCESS_PREVIEW_BYTES)
        tail_page = services.read_resource(ResourceReadRequest(uri=uri, byte_offset=tail_offset, byte_limit=_WAIT_PROCESS_PREVIEW_BYTES))
        if tail_page is not None and tail_page.body is not None:
            tail_body = dict(tail_page.body)
            running = bool(tail_body.get("running", running))

    raw = tail_body.get("raw_content")
    hex_val = tail_body.get("hex_content")
    preview = raw if isinstance(raw, str) else (hex_val if isinstance(hex_val, str) else "")
    offset_used = tail_body.get("offset")
    displayed = tail_body.get("displayed_byte_count")
    truncated = (isinstance(offset_used, int) and offset_used > 0) or tail_body.get("next_byte_offset") is not None
    return (
        {
            "process_id": process_id,
            "resource_uri": uri,
            "status": "running" if running else "exited",
            "running": running,
            "exit_code": tail_body.get("exit_code"),
            "logs_available": True,
            "total_bytes": tail_body.get("total_bytes"),
            "byte_offset": offset_used,
            "displayed_bytes": displayed,
            "truncated": bool(truncated),
            "encoding": tail_body.get("encoding"),
            "output_preview": preview,
        },
        running,
    )


def _poll_wait_processes(
    process_ids: tuple[str, ...],
    *,
    timeout_seconds: float,
    context: ToolContext,
    services: PluginServices,
) -> tuple[tuple[dict[str, object], ...], bool, bool]:
    """Poll requested ``proc://`` resources until settled or timeout; returns (rows, timed_out, cancelled)."""
    deadline = time.monotonic() + timeout_seconds
    settled: dict[str, dict[str, object]] = {}
    pending_ids = list(process_ids)

    while pending_ids:
        if _parent_stopped(context):
            for pid in pending_ids:
                snap, _ = _read_process_snapshot(pid, services=services, fetch_preview=True)
                settled[pid] = snap
            return tuple(settled[pid] for pid in process_ids), False, True

        remaining_ids: list[str] = []
        now = time.monotonic()
        timed_out_now = now >= deadline
        for pid in pending_ids:
            snap, still_running = _read_process_snapshot(pid, services=services, fetch_preview=timed_out_now)
            if not still_running or timed_out_now:
                settled[pid] = snap
                emit_progress_note(context, f"proc://{pid}: {snap.get('status')}\n", status=str(snap.get("status") or ""))
            else:
                remaining_ids.append(pid)

        if not remaining_ids:
            return tuple(settled[pid] for pid in process_ids), False, False
        if timed_out_now:
            return tuple(settled[pid] for pid in process_ids), True, False

        pending_ids = remaining_ids
        time.sleep(min(_WAIT_PROCESS_POLL_SECONDS, max(0.0, deadline - time.monotonic())))

    return tuple(settled[pid] for pid in process_ids), False, False


def _render_process_line(proc: Mapping[str, object]) -> str:
    uri = str(proc.get("resource_uri") or f"proc://{proc.get('process_id')}")
    status = str(proc.get("status") or "unknown")
    if status == "evicted":
        tail = proc.get("tail_preview") or "(empty)"
        return f"- {uri}: evicted (exit_code={proc.get('exit_code')}, evicted_at={proc.get('evicted_at')}); tail preview:\n{tail}"
    if status == "unknown_not_supervised":
        orphan = " [restart orphan]" if proc.get("restart_orphan") else ""
        return (
            f"- {uri}: unknown_not_supervised (last_recorded_state={proc.get('last_recorded_state')}, "
            f"exit_code={proc.get('last_recorded_exit_code')}){orphan}"
        )
    if status == "not_found":
        return f"- {uri}: not_found (no active or recorded process visible to this session)"
    total_bytes = proc.get("total_bytes")
    byte_offset = proc.get("byte_offset")
    exit_code = proc.get("exit_code")
    header = f"- {uri}: {status} (exit_code={exit_code}, bytes={total_bytes})"
    if proc.get("truncated"):
        header += f" [truncated preview from byte_offset={byte_offset}; read {uri} for full stream]"
    preview = str(proc.get("output_preview") or "")
    return f"{header}\n{preview}" if preview else header


class WaitTool(PydanticTool[WaitArgsModel]):
    args_model = WaitArgsModel

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="wait",
        icon=Icon(glyph="⧉"),
        description=(
            "Wait for undelivered results from child subagents and/or supervised background processes (proc:// IDs). "
            "With no arguments, waits for child subagents; supply process_ids and optional timeout_seconds to await "
            "background processes in the same convergence step. Approval-parked children remain pending."
        ),
        input_schema=WaitArgsModel.model_json_schema(),
        effects=frozenset({ToolEffect.READ, ToolEffect.SESSION}),
        replay_policy="never",
    )

    def invoke_args(self, args: WaitArgsModel, *, context: ToolContext, services: PluginServices) -> ToolResult:
        context.require_session_id()
        process_rows: tuple[dict[str, object], ...] = ()
        processes_timed_out = False
        if args.process_ids:
            wait_seconds = args.timeout_seconds if args.timeout_seconds is not None else _WAIT_PROCESS_DEFAULT_TIMEOUT
            try:
                process_rows, processes_timed_out, stopped = _poll_wait_processes(
                    args.process_ids,
                    timeout_seconds=wait_seconds,
                    context=context,
                    services=services,
                )
            except ResourceUnavailable as exc:
                return _failure(self.definition.name, f"exec proc:// reader is unavailable: {exc}")
            if stopped:
                return _stopped_failure(self.definition.name, "wait interrupted: parent run was cancelled")

        try:
            state, _version = _store(services).load()
            child_ids = tuple(state.children)
            should_wait_children = bool(child_ids)
            if should_wait_children and processes_timed_out:
                child_id_set = set(child_ids)
                snapshots = [snap for snap in services.list_descendants() if snap.session_id in child_id_set]
                should_wait_children = len(snapshots) < len(child_ids) or any(snap.status not in ("running", "waiting") for snap in snapshots)
            outcomes = services.wait_children(child_ids) if should_wait_children else ()
        except (ValueError, ChildWaitCycleError) as exc:
            return _failure(self.definition.name, str(exc))
        delivered_ids = {outcome.child_session_id for outcome in outcomes}
        worktrees = {
            outcome.child_session_id: _settle_child_worktree(
                context,
                services,
                task_id=outcome.child_session_id,
                status=outcome.status,
            )
            for outcome in outcomes
        }
        extra_worktrees: list[dict[str, object]] = []
        extra_lines: list[str] = []
        for child_id, record in state.children.items():
            if child_id in delivered_ids:
                continue
            pending_wt = load_worktree_for_child(context.workspace, child_id)
            if pending_wt is None or pending_wt.merge_status != "pending":
                continue
            extra_outcome = services.join_child(child_id, timeout_seconds=0)
            if extra_outcome.status in ("running", "waiting", "idle"):
                continue
            settled = _settle_child_worktree(
                context,
                services,
                task_id=child_id,
                status=extra_outcome.status,
            )
            if settled is not None:
                extra_worktrees.append({"task_id": child_id, **settled})
                extra_lines.append(_header(child_id, record.label, record.subagent_type))
                extra_lines.extend(_worktree_lines(settled))
        children, rendered = _render_outcomes(outcomes, state, services, _resource_caller(context), worktrees=worktrees)
        descendants = services.list_descendants()
        pending = _pending_entries(state, descendants, set(state.children))
        if not children and not pending and not extra_worktrees and not process_rows:
            text = "Nothing to wait for."
        else:
            if process_rows and not children and not pending and not extra_worktrees:
                lines = [f"Checked {len(process_rows)} background process(es)."]
            elif process_rows:
                lines = [
                    f"Delivered {len(children)} child result(s), checked {len(process_rows)} process(es); "
                    f"{len(pending)} current child run(s) remain pending."
                ]
            else:
                lines = [f"Delivered {len(children)} child result(s); {len(pending)} current child run(s) remain pending."]
            lines.extend(_pending_text(pending))
            lines.extend(rendered)
            if process_rows:
                lines.append("Background process status:")
                lines.extend(_render_process_line(proc) for proc in process_rows)
            if extra_lines:
                lines.append("Settled isolated worktree(s) from previously delivered child runs:")
                lines.extend(extra_lines)
            text = "\n\n".join(lines)
        return ToolSuccess(
            self.definition.name,
            TextOutput(text),
            body=WaitBody(children=children, pending=pending, worktrees=tuple(extra_worktrees), processes=process_rows),
            changes=_worktree_changes([*worktrees.values(), *extra_worktrees]),
        )
