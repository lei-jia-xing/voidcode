"""Workspace file snapshot plugin: pre-image CAS capture and `/rewind` file-level undo."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import ClassVar
from uuid import uuid4

from pydantic import Field

from voidcode.sdk import ui
from voidcode.sdk.arguments import Arguments, NoArguments
from voidcode.sdk.commands import (
    CommandDefinition,
    CommandInvocation,
    CommandPresentation,
    CommandResult,
    ConfirmationRequest,
    PydanticCommand,
    SlashEntry,
)
from voidcode.sdk.hooks import (
    InvocationFinishedFact,
    PluginFact,
    RunFinishedFact,
    RunRequestedFact,
    ToolIntent,
)
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import PluginServices, SessionForkOrigin, StateConflict
from voidcode.sdk.tools import Change, ToolEffect
from voidcode.sdk.ui import UiViewData

from .models import (
    SCHEMA_VERSION,
    STATE_SCHEMA,
    CapturedPreImage,
    DiskBaseline,
    SnapshotExternalEntry,
    SnapshotFileEntry,
    SnapshotsConfig,
    SnapshotsState,
    capture_workspace_file,
    extract_candidate_paths,
    normalize_workspace_relative,
    parse_config,
    parse_state,
    sha256_bytes,
    workspace_store,
)
from .planner import (
    RestorePlan,
    RestoreReceipt,
    apply_restore,
    build_diff_plan,
    build_diff_ui,
    build_preview_ui,
    build_snapshots_overview_ui,
    plan_restore,
)

OWNER_ID = "snapshots"


class SnapshotPreviewArgs(Arguments):
    through_sequence: int = Field(ge=0, description="Event sequence cutoff to undo back to.")
    source_session_id: str | None = Field(
        default=None,
        min_length=1,
        description="Optional source session id (defaults to the current session).",
    )
    include_conflicts: bool = Field(
        default=False,
        description="Whether externally modified files are marked for overwrite instead of skipped.",
    )


class SnapshotRestoreArgs(SnapshotPreviewArgs):
    pass


class SnapshotsCoordinator:
    """Thread-safe coordinator holding transient pre-tool captures until observer settlement."""

    def __init__(self, config: SnapshotsConfig) -> None:
        self._config = config
        self._lock = threading.Lock()
        #: Keyed by ``(session_id, run_id, tool_call_id or "")`` -> ``{rel_path: CapturedPreImage}``
        self._pending: dict[tuple[str, str, str], dict[str, CapturedPreImage]] = {}

    def close(self) -> None:
        with self._lock:
            self._pending.clear()

    def pre_tool(self, intent: ToolIntent, context: ToolContext, services: PluginServices) -> str | None:
        """Capture bounded pre-tool file bytes or absence before a root/fork ``WRITE`` tool mutates disk."""
        if services.session_info().parent_session_id is not None:
            return None
        workspace_root = context.workspace.resolve()
        candidates = extract_candidate_paths(intent.arguments, workspace_root)
        captured: dict[str, CapturedPreImage] = {}
        for resolved, rel_path in candidates:
            captured[rel_path] = capture_workspace_file(resolved, rel_path, max_file_bytes=self._config.max_file_bytes)
        if captured:
            key = (context.session_id, context.run_id, intent.tool_call_id or "")
            with self._lock:
                self._pending[key] = captured
        return None

    def _pop_pending(self, session_id: str, run_id: str, tool_call_id: str) -> dict[str, CapturedPreImage]:
        with self._lock:
            return self._pending.pop((session_id, run_id, tool_call_id), {})

    def _clear_run_pending(self, session_id: str, run_id: str) -> None:
        with self._lock:
            stale = [key for key in self._pending if key[0] == session_id and key[1] == run_id]
            for key in stale:
                self._pending.pop(key, None)

    def observe(self, fact: PluginFact, context: ToolContext, services: PluginServices) -> None:
        """Persist CAS pre-images, fork links, and external-command boundaries."""
        if isinstance(fact, RunRequestedFact):
            origin = services.session_info().fork_origin
            if origin is not None:
                _mutate_workspace_state(
                    services,
                    max_entries=self._config.max_entries,
                    transform=lambda state: state.with_fork(fact.session_id, origin),
                )
            return
        if isinstance(fact, RunFinishedFact):
            self._clear_run_pending(fact.session_id, fact.run_id)
            return
        if isinstance(fact, InvocationFinishedFact):
            captured = self._pop_pending(fact.session_id, fact.run_id, fact.tool_call_id or "")
            if services.session_info().parent_session_id is not None:
                return
            self._record_invocation(fact, context.workspace.resolve(), services, captured)

    def _record_invocation(
        self,
        fact: InvocationFinishedFact,
        workspace_root: Path,
        services: PluginServices,
        captured: dict[str, CapturedPreImage],
    ) -> None:
        new_files = self._build_file_entries(fact, workspace_root, services, captured)
        external_entry: SnapshotExternalEntry | None = None
        if (ToolEffect.EXECUTE in fact.effects or ToolEffect.SPAWN in fact.effects) and not new_files:
            external_entry = SnapshotExternalEntry(
                session_id=fact.session_id,
                run_id=fact.run_id,
                sequence=fact.event_sequence,
                tool_name=fact.tool_name,
            )
        if not new_files and external_entry is None:
            return
        touched_paths = {entry.path for entry in new_files}

        def _append(state: SnapshotsState) -> SnapshotsState:
            files = (*state.file_entries, *new_files)
            externals = state.external_entries if external_entry is None else (*state.external_entries, external_entry)
            baselines = (
                {path: base for path, base in state.disk_baselines.items() if path not in touched_paths}
                if touched_paths and state.disk_baselines
                else state.disk_baselines
            )
            return replace(state, file_entries=files, external_entries=externals, disk_baselines=baselines)

        _mutate_workspace_state(services, max_entries=self._config.max_entries, transform=_append)

    def _build_file_entries(
        self,
        fact: InvocationFinishedFact,
        workspace_root: Path,
        services: PluginServices,
        captured: dict[str, CapturedPreImage],
    ) -> tuple[SnapshotFileEntry, ...]:
        entries: list[SnapshotFileEntry] = []
        recorded_paths: set[str] = set()
        for change in fact.changes or ():
            if change.scratch:
                continue
            entries.extend(self._entries_for_change(fact, change, workspace_root, services, captured, recorded_paths))

        # Recover partial on-disk mutations if a write tool failed or was interrupted mid-flight.
        if not entries and captured and fact.status != "ok":
            for rel_path, pre in captured.items():
                if pre.skipped_reason is not None:
                    continue
                target = workspace_root / rel_path
                current_exists = target.is_file() and not target.is_symlink()
                current_sha: str | None = None
                if current_exists:
                    try:
                        current_sha = sha256_bytes(target.read_bytes())
                    except OSError:
                        continue
                if current_exists == pre.existed and current_sha == pre.sha256:
                    continue
                op = "delete" if (pre.existed and not current_exists) else ("create" if not pre.existed else "update")
                before_ref = (
                    services.spill_artifact(pre.data, media_type="application/octet-stream") if pre.existed and pre.data is not None else None
                )
                entries.append(
                    SnapshotFileEntry(
                        session_id=fact.session_id,
                        run_id=fact.run_id,
                        sequence=fact.event_sequence,
                        path=rel_path,
                        operation=op,
                        old_path=None,
                        existed_before=pre.existed,
                        before_artifact=before_ref,
                        after_sha256=current_sha,
                        uncaptured_reason=None,
                    )
                )
        return tuple(entries)

    def _entries_for_change(
        self,
        fact: InvocationFinishedFact,
        change: Change,
        workspace_root: Path,
        services: PluginServices,
        captured: dict[str, CapturedPreImage],
        recorded_paths: set[str],
    ) -> list[SnapshotFileEntry]:
        built: list[SnapshotFileEntry] = []
        if change.operation == "move" and change.old_path:
            old_resolved = normalize_workspace_relative(change.old_path, workspace_root)
            if old_resolved is not None:
                _p, old_rel = old_resolved
                pre_old = captured.get(old_rel)
                before_ref = (
                    services.spill_artifact(pre_old.data, media_type="application/octet-stream")
                    if pre_old is not None and pre_old.existed and pre_old.data is not None
                    else None
                )
                reason = (
                    pre_old.skipped_reason
                    if pre_old is not None and pre_old.skipped_reason
                    else ("untracked_pre_image" if before_ref is None else None)
                )
                built.append(
                    SnapshotFileEntry(
                        session_id=fact.session_id,
                        run_id=fact.run_id,
                        sequence=fact.event_sequence,
                        path=old_rel,
                        operation="delete",
                        old_path=None,
                        existed_before=True,
                        before_artifact=before_ref,
                        after_sha256=None,
                        uncaptured_reason=reason,
                    )
                )
                recorded_paths.add(old_rel)

        resolved = normalize_workspace_relative(change.path, workspace_root)
        if resolved is None:
            return built
        disk_path, rel_path = resolved
        recorded_paths.add(rel_path)

        pre = captured.get(rel_path)
        op = "create" if change.operation == "move" else change.operation
        if op == "create":
            existed_before = pre.existed if pre is not None else False
        else:
            existed_before = pre.existed if pre is not None else True

        before_ref = None
        uncaptured_reason: str | None = None
        if existed_before:
            if pre is not None and pre.data is not None:
                before_ref = services.spill_artifact(pre.data, media_type="application/octet-stream")
            elif pre is not None and pre.skipped_reason is not None:
                uncaptured_reason = pre.skipped_reason
            else:
                uncaptured_reason = "untracked_pre_image"

        after_sha: str | None = None
        if op != "delete":
            if change.content_hash is not None and len(change.content_hash) == 64:
                after_sha = change.content_hash
            elif disk_path.is_file() and not disk_path.is_symlink():
                try:
                    after_sha = sha256_bytes(disk_path.read_bytes())
                except OSError:
                    after_sha = None

        if existed_before and pre is not None and pre.sha256 is not None and pre.sha256 == after_sha:
            return built

        built.append(
            SnapshotFileEntry(
                session_id=fact.session_id,
                run_id=fact.run_id,
                sequence=fact.event_sequence,
                path=rel_path,
                operation=op,
                old_path=None,
                existed_before=existed_before,
                before_artifact=before_ref,
                after_sha256=after_sha,
                uncaptured_reason=uncaptured_reason,
            )
        )
        return built


def _mutate_workspace_state(
    services: PluginServices,
    *,
    max_entries: int,
    transform: Callable[[SnapshotsState], SnapshotsState],
) -> None:
    store = workspace_store(services, max_entries=max_entries)
    try:
        store.update(lambda state: (transform(state), None))
    except StateConflict as exc:
        raise StateConflict("snapshots state conflicted repeatedly across concurrent updates") from exc


def _load_with_fork_backfill(services: PluginServices, target_session_id: str) -> tuple[SnapshotsState, SessionForkOrigin | None]:
    """Commands can run on a new branch before its first run observer has recorded the fork."""
    state, _ = workspace_store(services).load()
    info = services.session_info()
    if info.fork_origin is None or info.session_id in state.fork_links:
        return state, None
    if target_session_id == info.session_id:
        state = state.with_fork(info.session_id, info.fork_origin)
    return state, info.fork_origin


def _format_plan_summary(plan: RestorePlan) -> str:
    parts = [
        f"Snapshot preview for session {plan.session_id[:8]} (cut seq {plan.through_sequence}):",
        f"restorable={plan.restorable_count}, conflicts={plan.conflict_count}, uncaptured={plan.uncaptured_count}.",
    ]
    if plan.external_warnings:
        ext = ", ".join(f"{w.tool_name} x{w.count}" for w in plan.external_warnings)
        parts.append(f"Warning: external execution tools ({ext}) ran after this cut; their side effects are not in tracked file snapshots.")
    for item in plan.files:
        note = f" ({item.reason})" if item.reason else ""
        parts.append(f"- [{item.status}] {item.path}{note}")
    return "\n".join(parts)


def _format_receipt_summary(receipt: RestoreReceipt) -> str:
    parts = [
        f"Workspace files synchronized to session {receipt.session_id[:8]} cut seq {receipt.through_sequence}:",
        f"restored={len(receipt.restored)}, deleted={len(receipt.deleted)}, "
        f"clean={len(receipt.already_clean)}, conflicts_skipped={len(receipt.skipped_conflicts)}, uncaptured={len(receipt.uncaptured)}.",
    ]
    if receipt.external_warnings:
        ext = ", ".join(f"{w.tool_name} x{w.count}" for w in receipt.external_warnings)
        parts.append(f"Notice: external tools ({ext}) also ran after this cut; verify any command/script side effects manually.")
    return "\n".join(parts)


class _SnapshotsOverviewCommand(PydanticCommand[NoArguments]):
    args_model = NoArguments
    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="snapshots",
        description="Inspect tracked workspace file snapshots, external command boundaries, and restore files without rewinding conversation.",
        effects=frozenset({ToolEffect.READ}),
        entry=SlashEntry(path=("snapshots",)),
        busy_gate=False,
    )

    def _build_view(self, context: ToolContext, services: PluginServices) -> tuple[SnapshotsState, dict[str, object], UiViewData]:
        state, _ = _load_with_fork_backfill(services, context.session_id)
        fork_origin = state.fork_links.get(context.session_id)
        recent_file_count = 0
        recent_warnings = ()
        if fork_origin is not None:
            fork_plan = plan_restore(
                context.workspace,
                state,
                session_id=fork_origin.source_session_id,
                through_sequence=fork_origin.through_sequence,
            )
            recent_file_count = fork_plan.restorable_count
            recent_warnings = fork_plan.external_warnings
        else:
            session_plan = plan_restore(context.workspace, state, session_id=context.session_id, through_sequence=0)
            recent_warnings = session_plan.external_warnings
        ui_view = build_snapshots_overview_ui(
            state,
            session_id=context.session_id,
            recent_file_count=recent_file_count,
            recent_warnings=recent_warnings,
            fork_origin=fork_origin,
        )
        data: dict[str, object] = {
            "session_id": context.session_id,
            "file_entry_count": sum(1 for e in state.file_entries if e.session_id == context.session_id),
            "total_file_entries": len(state.file_entries),
            "external_warnings": [w.as_payload() for w in recent_warnings],
            "fork_origin": None if fork_origin is None else fork_origin.as_payload(),
            "fork_restorable_count": recent_file_count,
        }
        return state, data, ui_view

    def prepare_input(self, invocation: CommandInvocation, services: PluginServices) -> CommandPresentation:
        _, _data, ui_view = self._build_view(invocation.context, services)
        return ui.ui_presentation(
            title=f"Workspace Snapshots ({invocation.context.session_id[:8]})",
            root=ui_view.root,
            actions=ui_view.actions,
        )

    def invoke_args(
        self,
        args: NoArguments,
        invocation: CommandInvocation,
        services: PluginServices,
    ) -> CommandResult:
        _ = args
        _state, data, ui_view = self._build_view(invocation.context, services)
        summary = (
            f"Snapshots: {data['file_entry_count']} file record(s) in session {invocation.context.session_id[:8]} "
            f"({data['total_file_entries']} total in workspace)."
        )
        return CommandResult(
            status="ok",
            output=summary,
            data=data,
            presentation=ui.ui_presentation(
                title=f"Workspace Snapshots ({invocation.context.session_id[:8]})",
                root=ui_view.root,
                actions=ui_view.actions,
            ),
        )


class _SnapshotsPreviewCommand(PydanticCommand[SnapshotPreviewArgs]):
    args_model = SnapshotPreviewArgs
    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="snapshots.preview",
        description="Preview workspace file undo actions back to a session sequence cutoff.",
        effects=frozenset({ToolEffect.READ}),
        entry=None,
        busy_gate=False,
    )

    def invoke_args(
        self,
        args: SnapshotPreviewArgs,
        invocation: CommandInvocation,
        services: PluginServices,
    ) -> CommandResult:
        target_sid = args.source_session_id or invocation.context.session_id
        state, _ = _load_with_fork_backfill(services, target_sid)
        plan = plan_restore(
            invocation.context.workspace,
            state,
            session_id=target_sid,
            through_sequence=args.through_sequence,
            include_conflicts=args.include_conflicts,
        )
        preview_ui = build_preview_ui(plan)
        return CommandResult(
            status="ok",
            output=_format_plan_summary(plan),
            data=plan.as_payload(),
            presentation=ui.ui_presentation(
                title=f"File Undo Preview ({target_sid[:8]} @ seq {args.through_sequence})",
                root=preview_ui.root,
                actions=preview_ui.actions,
            ),
        )


class _SnapshotsRestoreCommand(PydanticCommand[SnapshotRestoreArgs]):
    args_model = SnapshotRestoreArgs
    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="snapshots.restore",
        description="Restore tracked workspace files back to their pre-change snapshots without rewinding conversation history.",
        effects=frozenset({ToolEffect.WRITE}),
        entry=None,
        busy_gate=True,
    )

    def __init__(self, max_entries: int) -> None:
        self._max_entries = max_entries

    def invoke_args(
        self,
        args: SnapshotRestoreArgs,
        invocation: CommandInvocation,
        services: PluginServices,
    ) -> CommandResult:
        current_sid = invocation.context.session_id
        target_sid = args.source_session_id or current_sid
        state, discovered_link = _load_with_fork_backfill(services, target_sid)
        plan = plan_restore(
            invocation.context.workspace,
            state,
            session_id=target_sid,
            through_sequence=args.through_sequence,
            include_conflicts=args.include_conflicts,
        )
        if invocation.context.actor != "user" and plan.restorable_count > 0:
            request_id = uuid4().hex
            ext_note = (
                f" Warning: external tool(s) ({', '.join(w.tool_name for w in plan.external_warnings)}) also ran." if plan.external_warnings else ""
            )
            return CommandResult(
                status="pending_confirmation",
                confirmation=ConfirmationRequest(
                    request_id=request_id,
                    owner=OWNER_ID,
                    command_name=self.definition.name,
                    arguments=dict(invocation.arguments),
                    ui_type="confirmation",
                    ui_data={
                        "request_id": request_id,
                        "message": f"Restore {plan.restorable_count} workspace file(s) back to seq {plan.through_sequence}?{ext_note}",
                    },
                ),
            )
        receipt = apply_restore(
            invocation.context.workspace,
            plan,
            services,
            include_conflicts=args.include_conflicts,
        )
        applied_baselines = _receipt_disk_baselines(plan, receipt)
        if applied_baselines or discovered_link is not None:

            def _record_restore(cur: SnapshotsState) -> SnapshotsState:
                updated = cur.with_fork(current_sid, discovered_link)
                if not applied_baselines:
                    return updated
                return replace(updated, disk_baselines={**cur.disk_baselines, **applied_baselines})

            _mutate_workspace_state(services, max_entries=self._max_entries, transform=_record_restore)
        return CommandResult(
            status="ok",
            output=_format_receipt_summary(receipt),
            data=receipt.as_payload(),
        )


def _receipt_disk_baselines(plan: RestorePlan, receipt: RestoreReceipt) -> dict[str, DiskBaseline]:
    by_path = {item.path: item for item in plan.files}
    updated: dict[str, DiskBaseline] = {}
    for rel_path in (*receipt.restored, *receipt.deleted, *receipt.already_clean):
        item = by_path.get(rel_path)
        if item is None:
            continue
        sha = None if not item.target_existed or item.target_artifact is None else item.target_artifact.sha256
        updated[rel_path] = DiskBaseline(existed=item.target_existed, sha256=sha)
    return updated


def prepare_snapshots_deactivation(
    state: Mapping[str, object],
    scope: str,
    scope_key: str,
    tip_sequence: int | None,
) -> Mapping[str, object]:
    """Validate persisted workspace snapshot state across reload/deactivation."""
    _ = (scope_key, tip_sequence)
    if scope != "workspace" or not state:
        return {}
    return parse_state(state).as_payload()


class SnapshotDiffArgs(Arguments):
    through_sequence: int = Field(default=0, ge=0, description="Event sequence cutoff (0 diffs all changes recorded in this session).")
    path: str | None = Field(default=None, min_length=1, description="Optional workspace-relative path filter.")
    source_session_id: str | None = Field(default=None, min_length=1, description="Optional source session id.")


class _SnapshotsDiffCommand(PydanticCommand[SnapshotDiffArgs]):
    args_model = SnapshotDiffArgs
    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="snapshots.diff",
        description="Show unified diffs for tracked workspace file changes against pre-change snapshots.",
        entry=SlashEntry(path=("diff",), argument="path"),
        effects=frozenset({ToolEffect.READ}),
        busy_gate=False,
    )

    def _build(
        self,
        args: SnapshotDiffArgs,
        context: ToolContext,
        services: PluginServices,
    ) -> tuple[str, dict[str, object], UiViewData]:
        target_sid = args.source_session_id or context.session_id
        state, _ = _load_with_fork_backfill(services, target_sid)
        plan = plan_restore(
            context.workspace,
            state,
            session_id=target_sid,
            through_sequence=args.through_sequence,
        )
        normalized_filter: str | None = None
        if args.path is not None:
            checked = normalize_workspace_relative(args.path, context.workspace)
            normalized_filter = checked[1] if checked is not None else args.path
        diff_plan = build_diff_plan(context.workspace, plan, services, path_filter=normalized_filter)
        view = build_diff_ui(diff_plan)
        changed = [item for item in diff_plan.files if item.status != "unchanged"]
        if not changed:
            summary = "No tracked workspace differences against snapshots."
        else:
            summary_lines = [f"Tracked differences ({len(changed)} file(s)):"]
            for item in changed:
                if item.status == "omitted":
                    summary_lines.append(f"- {item.path}: omitted ({item.reason or 'unavailable'})")
                else:
                    summary_lines.append(f"- {item.path} ({item.status}, +{item.additions} -{item.deletions})")
            summary = "\n".join(summary_lines)
        return summary, diff_plan.as_payload(), view

    def prepare_input(self, invocation: CommandInvocation, services: PluginServices) -> CommandPresentation:
        _summary, _data, view = self._build(SnapshotDiffArgs(), invocation.context, services)
        return ui.ui_presentation(
            title=f"Workspace Diff ({invocation.context.session_id[:8]})",
            root=view.root,
            actions=view.actions,
        )

    def invoke_args(
        self,
        args: SnapshotDiffArgs,
        invocation: CommandInvocation,
        services: PluginServices,
    ) -> CommandResult:
        summary, data, view = self._build(args, invocation.context, services)
        return CommandResult(
            status="ok",
            output=summary,
            data=data,
            presentation=ui.ui_presentation(
                title=f"Workspace Diff ({(args.source_session_id or invocation.context.session_id)[:8]})",
                root=view.root,
                actions=view.actions,
            ),
        )


def create_snapshots_plugin(config: Mapping[str, object] | None = None) -> tuple[SnapshotsCoordinator, object]:
    from voidcode.sdk.plugin import Plugin, StateSchema

    parsed = parse_config(config)
    coord = SnapshotsCoordinator(parsed)
    plugin = Plugin(
        commands=(
            _SnapshotsOverviewCommand(),
            _SnapshotsDiffCommand(),
            _SnapshotsPreviewCommand(),
            _SnapshotsRestoreCommand(parsed.max_entries),
        ),
        pre_tool=coord.pre_tool,
        pre_tool_match=("*",),
        pre_tool_effects=(ToolEffect.WRITE,),
        pre_tool_mutating=False,
        observer=coord.observe,
        observed_facts=("run_requested", "invocation_finished", "run_finished"),
        state=StateSchema(version=SCHEMA_VERSION, schema=STATE_SCHEMA),
        prepare_deactivate=prepare_snapshots_deactivation,
        close=coord.close,
    )
    return coord, plugin
