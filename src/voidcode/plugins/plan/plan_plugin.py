"""Plan plugin: role-routed planning overlay, file-backed ``local://plan.md`` draft, live views, and handoff."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, ClassVar, Final, Literal

from pydantic import Field, field_validator

from voidcode.capabilities.model_roles import resolve_role_model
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
from voidcode.sdk.plugin import SessionForkContext
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import LOCAL_URI_PREFIX, ToolEffect
from voidcode.sdk.views import PluginViewDescriptor, ViewAction

PLAN_MODE_INSTRUCTION = load_prompt(__package__, "prompts/plan_mode.md")

PLAN_FILE_URI: Final[str] = f"{LOCAL_URI_PREFIX}plan.md"
_MAX_PLAN_CHARS: Final[int] = 32_768

ENABLED_OUTPUT = (
    f"Plan mode enabled. Workspace mutations (WRITE/EXECUTE) are denied, while reads, web access, "
    f"and edits to {PLAN_FILE_URI} (and other local:// scratch files) run without prompts. "
    "Use /plan approve to execute or /plan off to exit."
)
DISABLED_OUTPUT = "Plan mode disabled."
APPROVED_OUTPUT = "Plan approved. Switched back to the default implementation model and queued plan handoff for execution."
READ_ONLY_AFTER_PLAN = "The session is still read-only for another reason (frozen policy or another owner's overlay)."

SCHEMA_VERSION: Final[int] = 1
type PlanPhase = Literal["idle", "drafting", "approved", "completed"]
_VALID_PHASES: Final[frozenset[str]] = frozenset({"idle", "drafting", "approved", "completed"})

PLAN_STATE_SCHEMA: Final[dict[str, Any]] = {
    "oneOf": [
        {"type": "object", "additionalProperties": False},
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["schema_version", "phase", "plan_uri"],
            "properties": {
                "schema_version": {"const": SCHEMA_VERSION},
                "phase": {"type": "string", "enum": ["idle", "drafting", "approved", "completed"]},
                "focus": {"type": ["string", "null"]},
                "plan_uri": {"type": "string", "pattern": r"^local://\S+"},
                "approval_note": {"type": ["string", "null"]},
            },
        },
    ]
}


def _optional_text(raw: object, *, field_name: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"plan state field {field_name!r} must be a string or null")
    stripped = raw.strip()
    return stripped or None


def _validate_plan_uri(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("plan state field 'plan_uri' must be a string")
    uri = raw.strip()
    if not uri.startswith(LOCAL_URI_PREFIX):
        raise ValueError("plan state field 'plan_uri' must use local://")
    rel = uri[len(LOCAL_URI_PREFIX) :].lstrip("/")
    if not rel or "\0" in rel or ".." in rel.split("/"):
        raise ValueError(f"plan state contains invalid plan_uri {raw!r}")
    return f"{LOCAL_URI_PREFIX}{rel}"


@dataclass(frozen=True, slots=True)
class PlanState:
    """Persistent session-scoped planning metadata and handoff phase."""

    phase: PlanPhase = "idle"
    focus: str | None = None
    plan_uri: str = PLAN_FILE_URI
    approval_note: str | None = None

    @classmethod
    def from_payload(cls, raw: Mapping[str, object] | None) -> PlanState:
        if raw is None or not raw:
            return cls()
        if raw.get("schema_version") != SCHEMA_VERSION:
            raise ValueError(f"plan state schema_version must be {SCHEMA_VERSION}")
        phase_raw = raw.get("phase")
        if not isinstance(phase_raw, str) or phase_raw not in _VALID_PHASES:
            raise ValueError(f"plan state contains invalid phase {phase_raw!r}")
        if phase_raw == "drafting":
            phase: PlanPhase = "drafting"
        elif phase_raw == "approved":
            phase = "approved"
        elif phase_raw == "completed":
            phase = "completed"
        else:
            phase = "idle"
        return cls(
            phase=phase,
            focus=_optional_text(raw.get("focus"), field_name="focus"),
            plan_uri=_validate_plan_uri(raw.get("plan_uri", PLAN_FILE_URI)),
            approval_note=_optional_text(raw.get("approval_note"), field_name="approval_note"),
        )

    def as_payload(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "phase": self.phase,
            "focus": self.focus,
            "plan_uri": self.plan_uri,
            "approval_note": self.approval_note,
        }


def _load_plan_state(services: PluginServices) -> tuple[PlanState, int]:
    raw, version = services.get_state("session")
    return PlanState.from_payload(raw), version


def _read_plan_file(services: PluginServices, plan_uri: str) -> str | None:
    rel = plan_uri[len(LOCAL_URI_PREFIX) :].lstrip("/")
    if not rel:
        return None
    root = services.session_local_dir(create=False).resolve()
    target = (root / rel).resolve()
    if not target.is_relative_to(root) or target.is_symlink() or not target.is_file():
        return None
    text = target.read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        return None
    if len(text) > _MAX_PLAN_CHARS:
        return f"{text[:_MAX_PLAN_CHARS]}\n\n... (truncated; read {plan_uri} for full plan)"
    return text


def _summary_line(draft_text: str | None) -> str | None:
    if not draft_text:
        return None
    for raw_line in draft_text.splitlines():
        cleaned = raw_line.strip().lstrip("#").strip()
        if cleaned:
            return cleaned[:120]
    return None


def _render_plan_markdown(state: PlanState, *, model: str | None, draft_text: str | None) -> str:
    lines: list[str] = ["## Implementation Plan"]
    if model:
        lines.append(f"- **Planning Model**: `{model}`")
    lines.append(f"- **Plan File**: `{state.plan_uri}`")
    if state.focus:
        lines.append(f"- **Focus**: {state.focus}")
    if draft_text:
        lines.append(f"\n{draft_text}")
    elif not state.focus:
        lines.append(f"\nNo plan written to `{state.plan_uri}` yet. Ask the assistant to explore and write `{state.plan_uri}`.")
    if state.approval_note:
        lines.append(f"\n### Approval Note\n{state.approval_note}")
    return "\n".join(lines)


def _review_presentation(
    state: PlanState,
    *,
    model: str | None,
    active: bool,
    draft_text: str | None,
) -> CommandPresentation:
    actions: tuple[ViewAction, ...]
    if active:
        actions = (
            ViewAction(label="Approve & Execute", action="plan.approve"),
            ViewAction(label="Exit Plan Mode", action="plan.off"),
        )
        title = f"Plan Review · {model or 'read-only'}"
    else:
        actions = (ViewAction(label="Enter Plan Mode", action="plan"),)
        title = "Plan Mode Inactive"
    return CommandPresentation(
        title=title,
        view_type="markdown",
        data={
            "content": _render_plan_markdown(state, model=model, draft_text=draft_text),
            "actions": [
                {
                    "label": action.label,
                    "action": action.action,
                    "arguments": dict(action.arguments),
                    "prepare_input": action.prepare_input,
                }
                for action in actions
            ],
        },
    )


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


class PlanCommand(PydanticCommand[_PlanArgs]):
    """Enter plan mode or inspect the active ``local://plan.md`` draft."""

    args_model = _PlanArgs

    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="plan",
        description="Enter planning mode or inspect local://plan.md.",
        entry=SlashEntry(path=("plan",), argument="focus"),
        effects=frozenset({ToolEffect.SESSION}),
        busy_gate=False,
    )

    def invoke_args(self, args: _PlanArgs, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        _ = invocation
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
            base = state if state.phase == "drafting" else PlanState()
            next_state = replace(base, phase="drafting", focus=focus, approval_note=None)
            services.replace_state(next_state.as_payload(), expected_version=version, scope="session")
            event_payload: dict[str, object] = {"plan_uri": next_state.plan_uri}
            if effective_model is not None:
                event_payload["model"] = effective_model
            if focus is not None:
                event_payload["focus"] = focus
            services.stage_event("plan_mode_enabled", event_payload)
            lines = [ENABLED_OUTPUT]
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
        draft_text = _read_plan_file(services, next_state.plan_uri)
        output = _render_plan_markdown(next_state, model=effective_model, draft_text=draft_text)
        return CommandResult(
            status="ok",
            output=output,
            data={"active": True, "changed": changed_focus, "model": effective_model, "focus": focus, "plan_uri": next_state.plan_uri},
            presentation=_review_presentation(next_state, model=effective_model, active=True, draft_text=draft_text),
        )


class PlanApproveCommand(PydanticCommand[_PlanApproveArgs]):
    """Approve ``local://plan.md``, restore the default model, and hand off for execution."""

    args_model = _PlanApproveArgs

    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="plan.approve",
        description="Approve plan, restore default implementation model, and hand off for execution.",
        entry=SlashEntry(path=("plan", "approve"), argument="note"),
        effects=frozenset({ToolEffect.SESSION}),
        busy_gate=False,
    )

    def invoke_args(self, args: _PlanApproveArgs, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        _ = invocation
        active = services.overlay_active()
        state, version = _load_plan_state(services)
        if not active and state.phase != "drafting":
            return CommandResult(status="error", error="Plan mode is not active and no pending plan draft exists to approve.")
        draft_text = _read_plan_file(services, state.plan_uri)
        approved_state = replace(
            state,
            phase="approved",
            approval_note=args.note if args.note is not None else state.approval_note,
        )
        services.replace_state(approved_state.as_payload(), expected_version=version, scope="session")
        cleared = services.clear_overlay()
        still_ro = services.session_read_only()
        services.stage_event(
            "plan_approved",
            {
                "plan_uri": approved_state.plan_uri,
                "has_plan_file": draft_text is not None,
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
                "has_plan_file": draft_text is not None,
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
        _ = (args, invocation)
        cleared = services.clear_overlay()
        state, version = _load_plan_state(services)
        state_changed = state.phase in ("drafting", "approved")
        if state_changed:
            services.replace_state(replace(state, phase="idle", approval_note=None).as_payload(), expected_version=version, scope="session")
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
        parts = [PLAN_MODE_INSTRUCTION, f"Plan file URI: `{state.plan_uri}`"]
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
    """Declarative live/overlay summary of ``local://plan.md`` or pending handoff."""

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
                live_action=ViewAction(label="/plan to review · /plan approve", action="plan"),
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


def prepare_plan_deactivation(
    state: Mapping[str, object],
    scope: str,
    scope_key: str,
    tip_sequence: int | None,
) -> Mapping[str, object]:
    """Validate and clear transient plan state when disabling the ``plan`` plugin."""
    _ = (scope, scope_key, tip_sequence)
    if state:
        PlanState.from_payload(state)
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
