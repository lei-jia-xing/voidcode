"""Plan plugin: role-routed planning overlay, multi-plan ``local://plans/`` workspace, live views, and handoff."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import ClassVar

from pydantic import Field, field_validator

from voidcode.capabilities.model_roles import resolve_role_model
from voidcode.capabilities.plan_queries import ACTIVE_PLAN, ActivePlanAnswer, ActivePlanRequest
from voidcode.capabilities.prompts import load_prompt
from voidcode.sdk.arguments import Arguments, NoArguments
from voidcode.sdk.commands import (
    CommandDefinition,
    CommandInvocation,
    CommandPresentation,
    CommandResult,
    PydanticCommand,
    SlashEntry,
)
from voidcode.sdk.hooks import ContextContribution, PluginFact, RunFinishedFact
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.plugin import PluginQuery, PluginQueryCaller, SessionForkContext
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import ToolEffect
from voidcode.sdk.views import PluginViewDescriptor, ViewAction

from ._storage import (
    PLAN_FILE_URI as PLAN_FILE_URI,
)
from ._storage import (
    PLAN_STATE_SCHEMA as PLAN_STATE_SCHEMA,
)
from ._storage import (
    PLANS_SUBDIR as PLANS_SUBDIR,
)
from ._storage import (
    PLANS_URI_PREFIX as PLANS_URI_PREFIX,
)
from ._storage import (
    SCHEMA_VERSION as SCHEMA_VERSION,
)
from ._storage import (
    PlanPhase as PlanPhase,
)
from ._storage import (
    PlanState as PlanState,
)
from ._storage import (
    allocate_plan_uri as _allocate_plan_uri,
)
from ._storage import draft_required_message
from ._storage import (
    list_plan_entries as _list_plan_entries,
)
from ._storage import (
    load_plan_state as _load_plan_state,
)
from ._storage import (
    read_plan_file as _read_plan_file,
)
from ._storage import (
    read_plan_path as _read_plan_path,
)
from ._storage import (
    render_plan_markdown as _render_plan_markdown,
)
from ._storage import (
    resolve_plan_selector as _resolve_plan_selector,
)
from ._storage import (
    review_presentation as _review_presentation,
)
from ._storage import (
    summarize_entries as _summarize_entries,
)
from ._storage import (
    summary_line as _summary_line,
)

PLAN_MODE_INSTRUCTION = load_prompt(__package__, "prompts/plan_mode.md")

ENABLED_OUTPUT = (
    "Plan mode enabled. Workspace mutations (WRITE/EXECUTE) are denied, while reads, web access, "
    "and edits to local:// plans and scratch files run without prompts. "
    "Use /plan list or /plan use to manage multiple plans, /plan approve to execute, or /plan off to exit."
)
DISABLED_OUTPUT = "Plan mode disabled."
APPROVED_OUTPUT = "Plan approved. Switched back to the default implementation model and queued plan handoff for execution."
READ_ONLY_AFTER_PLAN = "The session is still read-only for another reason (frozen policy or another owner's overlay)."


class _PlanArgs(Arguments):
    focus: str | None = Field(
        default=None,
        max_length=500,
        description="Optional planning goal or focus to establish or update.",
    )

    @field_validator("focus", mode="before")
    @classmethod
    def _clean_focus(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("plan focus must be a string")
        stripped = value.strip()
        return stripped or None


class _PlanApproveArgs(Arguments):
    note: str | None = Field(
        default=None,
        max_length=500,
        description="Optional note or execution constraint appended at plan approval.",
    )

    @field_validator("note", mode="before")
    @classmethod
    def _clean_note(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("approval note must be a string")
        stripped = value.strip()
        return stripped or None


class _PlanUseArgs(Arguments):
    target: str = Field(
        min_length=1,
        max_length=200,
        description="Plan URI, filename, or numeric prefix under local://plans/ (e.g. 01 or 01-auth.md).",
    )

    @field_validator("target", mode="before")
    @classmethod
    def _clean_target(cls, value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("plan target must be a string")
        stripped = value.strip()
        if not stripped:
            raise ValueError("plan target must not be empty")
        return stripped


class PlanCommand(PydanticCommand[_PlanArgs]):
    """Enter plan mode or inspect the active ``local://plans/`` draft."""

    args_model = _PlanArgs

    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="plan",
        description="Enter planning mode or inspect the active plan under local://plans/.",
        entry=SlashEntry(path=("plan",), argument="focus"),
        effects=frozenset({ToolEffect.SESSION}),
        busy_gate=False,
    )

    def invoke_args(self, args: _PlanArgs, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        plan_model = resolve_role_model(services, "plan", "slow")
        already_active = services.overlay_active()
        state, version = _load_plan_state(services)
        focus = args.focus if args.focus is not None else (state.focus if already_active or state.phase == "drafting" else None)
        try:
            services.set_overlay(tier="read-only", model=plan_model)
        except ValueError as exc:
            return CommandResult(status="error", error=str(exc))
        overlay = services.overlay_state()
        effective_model = overlay.model if overlay is not None else plan_model

        if not already_active:
            next_uri = state.plan_uri if state.phase == "drafting" else _allocate_plan_uri(services, focus)
            next_state = PlanState(phase="drafting", focus=focus, plan_uri=next_uri, approval_note=None)
            services.replace_state(next_state.as_payload(), expected_version=version, scope="session")
            _record_active_plan(invocation.context.workspace, invocation.context.session_id, next_state, active=True)
            event_payload: dict[str, object] = {"plan_uri": next_state.plan_uri}
            if effective_model is not None:
                event_payload["model"] = effective_model
            if focus is not None:
                event_payload["focus"] = focus
            services.stage_event("plan_mode_enabled", event_payload)
            lines = [ENABLED_OUTPUT, f"Plan file: {next_state.plan_uri}"]
            if effective_model is not None:
                lines.append(f"Planning model: {effective_model}")
            if focus is not None:
                lines.append(f"Focus: {focus}")
            return CommandResult(
                status="ok",
                output="\n".join(lines),
                data={"active": True, "changed": True, "model": effective_model, "focus": focus, "plan_uri": next_state.plan_uri},
            )

        changed_focus = args.focus is not None and args.focus != state.focus
        next_state = replace(state, phase="drafting", focus=focus)
        if changed_focus or state.phase != "drafting":
            services.replace_state(next_state.as_payload(), expected_version=version, scope="session")
        _record_active_plan(invocation.context.workspace, invocation.context.session_id, next_state, active=True)
        draft_text = _read_plan_file(services, next_state.plan_uri)
        all_plans = _summarize_entries(services)
        other_plans = all_plans if len(all_plans) > 1 else ()
        output = _render_plan_markdown(next_state, model=effective_model, draft_text=draft_text, other_plans=other_plans)
        return CommandResult(
            status="ok",
            output=output,
            data={"active": True, "changed": changed_focus, "model": effective_model, "focus": focus, "plan_uri": next_state.plan_uri},
            presentation=_review_presentation(
                next_state,
                model=effective_model,
                active=True,
                draft_text=draft_text,
                other_plans=other_plans,
            ),
        )


class PlanListCommand(PydanticCommand[NoArguments]):
    """List all saved plans in ``local://plans/`` for the active session."""

    args_model = NoArguments

    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="plan.list",
        description="List all plans saved under local://plans/ in this session.",
        entry=SlashEntry(path=("plan", "list")),
        effects=frozenset({ToolEffect.SESSION}),
        busy_gate=False,
    )

    def invoke_args(self, args: NoArguments, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        _ = (args, invocation)
        state, _ = _load_plan_state(services)
        raw_entries = _list_plan_entries(services)
        if not raw_entries:
            return CommandResult(
                status="ok",
                output=f"No plan files saved under {PLANS_URI_PREFIX} yet.",
                data={"active_uri": state.plan_uri, "plans": []},
            )
        root = services.session_local_dir(create=False).resolve()
        lines = [f"## Session Plans ({len(raw_entries)})"]
        payload_plans: list[dict[str, object]] = []
        choice_options: list[dict[str, object]] = []
        for uri, path in raw_entries:
            text = _read_plan_path(path, root=root, plan_uri=uri)
            summary = _summary_line(text)
            is_active = uri == state.plan_uri
            marker = " *(active)*" if is_active else ""
            suffix = f" — {summary}" if summary else ""
            lines.append(f"- `{uri}`{marker}{suffix}")
            payload_plans.append({"uri": uri, "active": is_active, "summary": summary})
            short_name = uri.removeprefix(PLANS_URI_PREFIX)
            label = f"{short_name} — {summary}" if summary else short_name
            line_count = len(text.splitlines()) if text else 0
            detail = "active" if is_active else f"{line_count} lines"
            preview = "\n".join(text.splitlines()[:16])[:1200] if text else "(empty plan file)"
            choice_options.append(
                {
                    "id": uri,
                    "label": label,
                    "recommended": is_active,
                    "detail": detail,
                    "preview": preview,
                }
            )
        content = "\n".join(lines)
        return CommandResult(
            status="ok",
            output=content,
            data={"active_uri": state.plan_uri, "plans": payload_plans},
            presentation=CommandPresentation(
                title="Session Plans",
                view_type="choices",
                data={
                    "options": choice_options,
                    "action": "plan.use",
                    "argument_name": "target",
                },
            ),
        )


class PlanUseCommand(PydanticCommand[_PlanUseArgs]):
    """Switch the active plan URI to an existing file in ``local://plans/``."""

    args_model = _PlanUseArgs

    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="plan.use",
        description="Select which plan file under local://plans/ is active.",
        entry=SlashEntry(path=("plan", "use"), argument="target"),
        effects=frozenset({ToolEffect.SESSION}),
        busy_gate=False,
    )

    def invoke_args(self, args: _PlanUseArgs, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        try:
            selected_uri = _resolve_plan_selector(services, args.target)
        except ValueError as exc:
            return CommandResult(status="error", error=str(exc))
        state, version = _load_plan_state(services)
        overlay_active = services.overlay_active()
        next_phase: PlanPhase = "drafting" if overlay_active or state.phase in ("idle", "completed") else state.phase
        changed = selected_uri != state.plan_uri or next_phase != state.phase
        next_state = replace(state, phase=next_phase, plan_uri=selected_uri, approval_note=None if next_phase == "drafting" else state.approval_note)
        if changed:
            services.replace_state(next_state.as_payload(), expected_version=version, scope="session")
            services.stage_event("plan_selected", {"plan_uri": selected_uri})
        _record_active_plan(invocation.context.workspace, invocation.context.session_id, next_state, active=overlay_active)
        draft_text = _read_plan_file(services, selected_uri)
        summary = _summary_line(draft_text)
        output = f"Active plan set to {selected_uri}." + (f"\nSummary: {summary}" if summary else "")
        return CommandResult(
            status="ok",
            output=output,
            data={"plan_uri": selected_uri, "phase": next_phase, "changed": changed, "summary": summary},
        )


class PlanApproveCommand(PydanticCommand[_PlanApproveArgs]):
    """Approve the active plan file, restore the default model, and hand off for execution."""

    args_model = _PlanApproveArgs

    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="plan.approve",
        description="Approve plan, restore default implementation model, and hand off for execution.",
        entry=SlashEntry(path=("plan", "approve"), argument="note"),
        effects=frozenset({ToolEffect.SESSION}),
        busy_gate=False,
    )

    def invoke_args(self, args: _PlanApproveArgs, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        active = services.overlay_active()
        state, version = _load_plan_state(services)
        if not active and state.phase != "drafting":
            return CommandResult(status="error", error="Plan mode is not active and no pending plan draft exists to approve.")
        draft_text = _read_plan_file(services, state.plan_uri)
        if draft_text is None:
            return CommandResult(status="error", error=draft_required_message(state.plan_uri))
        approved_state = replace(
            state,
            phase="approved",
            approval_note=args.note if args.note is not None else state.approval_note,
        )
        services.replace_state(approved_state.as_payload(), expected_version=version, scope="session")
        cleared = services.clear_overlay()
        _record_active_plan(invocation.context.workspace, invocation.context.session_id, approved_state, active=False)
        still_ro = services.session_read_only()
        services.stage_event(
            "plan_approved",
            {
                "plan_uri": approved_state.plan_uri,
                "has_plan_file": True,
                "cleared_overlay": cleared,
            },
        )
        lines = [APPROVED_OUTPUT, f"Plan file: {approved_state.plan_uri}"]
        summary = _summary_line(draft_text) or approved_state.focus
        if summary:
            lines.append(f"Summary: {summary}")
        if still_ro:
            lines.append(READ_ONLY_AFTER_PLAN)
        return CommandResult(
            status="ok",
            output="\n".join(lines),
            data={
                "active": False,
                "approved": True,
                "changed": cleared,
                "read_only": still_ro,
                "plan_uri": approved_state.plan_uri,
                "has_plan_file": True,
            },
        )


class PlanOffCommand(PydanticCommand[NoArguments]):
    """Leave plan mode: revoke this owner's overlay and clear pending plan handoff."""

    args_model = NoArguments

    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="plan.off",
        description="Leave plan mode without approving execution.",
        entry=SlashEntry(path=("plan", "off")),
        effects=frozenset({ToolEffect.SESSION}),
        busy_gate=False,
    )

    def invoke_args(self, args: NoArguments, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        _ = args
        cleared = services.clear_overlay()
        state, version = _load_plan_state(services)
        state_changed = state.phase in ("drafting", "approved")
        if state_changed:
            services.replace_state(replace(state, phase="idle", approval_note=None).as_payload(), expected_version=version, scope="session")
        _record_active_plan(invocation.context.workspace, invocation.context.session_id, state, active=False)
        changed = cleared or state_changed
        if changed:
            services.stage_event("plan_mode_disabled", {})
        still_ro = services.session_read_only()
        output = DISABLED_OUTPUT if not still_ro else f"{DISABLED_OUTPUT}\n{READ_ONLY_AFTER_PLAN}"
        return CommandResult(status="ok", output=output, data={"active": False, "changed": changed, "read_only": still_ro})


def plan_context(context: ToolContext, services: PluginServices) -> ContextContribution | None:
    """Contribute plan-mode rules or approved handoff at the cache-safe dynamic tail."""
    _ = context
    overlay = services.overlay_state()
    state, _ = _load_plan_state(services)
    draft_text = _read_plan_file(services, state.plan_uri)
    if overlay is not None:
        _record_active_plan(context.workspace, context.session_id, state, active=True)
        all_plans = _list_plan_entries(services)
        parts = [PLAN_MODE_INSTRUCTION, f"Plan file URI: `{state.plan_uri}`"]
        if len(all_plans) > 1 or (len(all_plans) == 1 and all_plans[0][0] != state.plan_uri):
            listed = ", ".join(f"`{uri}`" for uri, _ in all_plans)
            parts.append(f"Existing plans in `{PLANS_URI_PREFIX}`: {listed}")
        if state.focus:
            parts.append(f"Current planning focus: {state.focus}")
        if draft_text is not None:
            parts.append(_render_plan_markdown(state, model=overlay.model, draft_text=draft_text))
        else:
            parts.append(f"No plan file exists at `{state.plan_uri}` yet; explore read-only and write `{state.plan_uri}` when ready.")
        return ContextContribution(content="\n\n".join(parts), cache_scope="dynamic")
    if state.phase == "approved":
        lines = [f"[Approved Implementation Plan ({state.plan_uri}) — execute using the repository tools below]"]
        if state.focus:
            lines.append(f"Focus: {state.focus}")
        if draft_text is not None:
            lines.append(draft_text)
        else:
            lines.append("Follow the agreed plan from the preceding discussion.")
        if state.approval_note:
            lines.append(f"User approval note: {state.approval_note}")
        return ContextContribution(content="\n".join(lines), cache_scope="dynamic")
    return None


def plan_fact_observer(fact: PluginFact, context: ToolContext, services: PluginServices) -> None:
    """Consume an approved handoff once a full execution run completes outside plan mode."""
    _ = context
    if not isinstance(fact, RunFinishedFact) or fact.status != "completed":
        return
    if services.overlay_active():
        return
    state, version = _load_plan_state(services)
    if state.phase == "approved":
        services.replace_state(replace(state, phase="completed").as_payload(), expected_version=version, scope="session")
        services.emit_notice(f"Approved plan handoff completed ({state.plan_uri}).", level="success", ephemeral=True)


class PlanStatusView:
    """Declarative statusline badge displaying ``PLAN`` and active planning model."""

    name: str = "status"

    def render(self, session_id: str, services: PluginServices) -> PluginViewDescriptor:
        _ = session_id
        overlay = services.overlay_state()
        if overlay is None:
            return PluginViewDescriptor(
                owner="plan",
                name=self.name,
                title="Plan Mode",
                view_type="status",
                data={"label": "PLAN", "value": "inactive"},
                live=False,
                placement="overlay",
            )
        model_label = overlay.model or "read-only"
        return PluginViewDescriptor(
            owner="plan",
            name=self.name,
            title="Plan Mode",
            view_type="status",
            data={"label": "PLAN", "value": model_label},
            live=True,
            placement="statusline",
        )


class PlanDraftView:
    """Declarative live/overlay summary of the active ``local://plans/`` draft or handoff."""

    name: str = "draft"

    def render(self, session_id: str, services: PluginServices) -> PluginViewDescriptor:
        _ = session_id
        overlay = services.overlay_state()
        state, _ = _load_plan_state(services)
        draft_text = _read_plan_file(services, state.plan_uri)
        summary = _summary_line(draft_text)
        if overlay is not None and (draft_text is not None or state.focus):
            rows: list[dict[str, str]] = [{"label": "Plan File", "value": state.plan_uri}]
            if state.focus:
                rows.append({"label": "Focus", "value": state.focus[:120]})
            if summary:
                rows.append({"label": "Summary", "value": summary})
            return PluginViewDescriptor(
                owner="plan",
                name=self.name,
                title=f"Plan Draft · {overlay.model or 'read-only'}",
                view_type="fields",
                data={"rows": rows},
                live=True,
                live_action=ViewAction(label="/plan to review", action="plan"),
                placement="live",
            )
        if overlay is None and state.phase == "approved":
            return PluginViewDescriptor(
                owner="plan",
                name=self.name,
                title="Approved Plan",
                view_type="status",
                data={"label": "Plan Handoff", "value": summary or state.focus or state.plan_uri},
                live=True,
                placement="live",
            )
        return PluginViewDescriptor(
            owner="plan",
            name=self.name,
            title="Plan Draft",
            view_type="markdown",
            data={"content": _render_plan_markdown(state, model=overlay.model if overlay else None, draft_text=draft_text)},
            live=False,
            placement="overlay",
        )


_ACTIVE_PLANS_LOCK = threading.Lock()
_ACTIVE_PLANS: dict[tuple[Path, str], ActivePlanAnswer] = {}


def _record_active_plan(workspace: Path, session_id: str, state: PlanState, *, active: bool) -> None:
    key = (workspace.resolve(), session_id)
    with _ACTIVE_PLANS_LOCK:
        if active:
            _ACTIVE_PLANS[key] = ActivePlanAnswer(plan_uri=state.plan_uri, focus=state.focus)
        else:
            _ACTIVE_PLANS.pop(key, None)


def active_plan_query() -> PluginQuery:
    """Bind the optional ``plan.active`` query for consumers such as ``handoff``."""

    def _handle(_request: ActivePlanRequest, caller: PluginQueryCaller) -> ActivePlanAnswer | None:
        key = (caller.workspace.resolve(), caller.session_id)
        with _ACTIVE_PLANS_LOCK:
            return _ACTIVE_PLANS.get(key)

    return ACTIVE_PLAN.bind(_handle)


def prepare_plan_deactivation(
    state: Mapping[str, object],
    scope: str,
    scope_key: str,
    tip_sequence: int | None,
) -> Mapping[str, object]:
    """Validate and clear transient plan state when disabling the ``plan`` plugin."""
    _ = (scope, tip_sequence)
    if state:
        PlanState.from_payload(state)
    with _ACTIVE_PLANS_LOCK:
        for key in [entry for entry in _ACTIVE_PLANS if entry[1] == scope_key]:
            _ACTIVE_PLANS.pop(key, None)
    return {}


def prepare_plan_fork(
    state: Mapping[str, object],
    fork_context: SessionForkContext,
) -> Mapping[str, object]:
    """Preserve validated plan metadata and phase at the causal fork sequence."""
    _ = fork_context
    if not state:
        return state
    return PlanState.from_payload(state).as_payload()
