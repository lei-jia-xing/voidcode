"""Plan plugin: read-only role-routed overlay, structured draft, live status, and approval handoff."""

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
from voidcode.sdk.tools import (
    OpaqueToolBody,
    PydanticTool,
    TextOutput,
    ToolDefinition,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
)
from voidcode.sdk.views import PluginViewDescriptor, ViewAction

PLAN_MODE_INSTRUCTION = load_prompt(__package__, "prompts/plan_mode.md")

ENABLED_OUTPUT = (
    "Plan mode enabled. External mutation (WRITE/EXECUTE) is forbidden; reads, session bookkeeping, "
    "network access, and read-only delegation remain available. Use /plan approve to execute or /plan off to exit."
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
            "required": ["schema_version", "phase", "goal", "steps", "files", "checks", "open_questions"],
            "properties": {
                "schema_version": {"const": SCHEMA_VERSION},
                "phase": {"type": "string", "enum": ["idle", "drafting", "approved", "completed"]},
                "focus": {"type": ["string", "null"]},
                "goal": {"type": "string"},
                "steps": {"type": "array", "items": {"type": "string"}},
                "files": {"type": "array", "items": {"type": "string"}},
                "checks": {"type": "array", "items": {"type": "string"}},
                "open_questions": {"type": "array", "items": {"type": "string"}},
                "approval_note": {"type": ["string", "null"]},
            },
        },
    ]
}


def _string_tuple(raw: object, *, field_name: str) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"plan state field {field_name!r} must be a list")
    items: list[str] = []
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(f"plan state field {field_name!r} entries must be non-empty strings")
        items.append(entry.strip())
    return tuple(items)


def _optional_text(raw: object, *, field_name: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"plan state field {field_name!r} must be a string or null")
    stripped = raw.strip()
    return stripped or None


@dataclass(frozen=True, slots=True)
class PlanState:
    """Persistent session-scoped structured plan draft and handoff phase."""

    phase: PlanPhase = "idle"
    focus: str | None = None
    goal: str = ""
    steps: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    checks: tuple[str, ...] = ()
    open_questions: tuple[str, ...] = ()
    approval_note: str | None = None

    def has_draft(self) -> bool:
        return bool(self.goal or self.steps or self.files or self.checks or self.open_questions)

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
        goal_raw = raw.get("goal", "")
        if not isinstance(goal_raw, str):
            raise ValueError("plan state field 'goal' must be a string")
        return cls(
            phase=phase,
            focus=_optional_text(raw.get("focus"), field_name="focus"),
            goal=goal_raw.strip(),
            steps=_string_tuple(raw.get("steps", ()), field_name="steps"),
            files=_string_tuple(raw.get("files", ()), field_name="files"),
            checks=_string_tuple(raw.get("checks", ()), field_name="checks"),
            open_questions=_string_tuple(raw.get("open_questions", ()), field_name="open_questions"),
            approval_note=_optional_text(raw.get("approval_note"), field_name="approval_note"),
        )

    def as_payload(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "phase": self.phase,
            "focus": self.focus,
            "goal": self.goal,
            "steps": list(self.steps),
            "files": list(self.files),
            "checks": list(self.checks),
            "open_questions": list(self.open_questions),
            "approval_note": self.approval_note,
        }


def _load_plan_state(services: PluginServices) -> tuple[PlanState, int]:
    raw, version = services.get_state("session")
    return PlanState.from_payload(raw), version


def _render_plan_markdown(state: PlanState, *, model: str | None) -> str:
    lines: list[str] = ["## Implementation Plan"]
    if model:
        lines.append(f"- **Planning Model**: `{model}`")
    if state.focus:
        lines.append(f"- **Focus**: {state.focus}")
    if state.goal:
        lines.append(f"\n### Goal\n{state.goal}")
    if state.steps:
        lines.append("\n### Steps")
        for idx, step in enumerate(state.steps, start=1):
            lines.append(f"{idx}. {step}")
    if state.files:
        lines.append("\n### Target Files")
        lines.extend(f"- `{path}`" for path in state.files)
    if state.checks:
        lines.append("\n### Verification Checks")
        lines.extend(f"- {check}" for check in state.checks)
    if state.open_questions:
        lines.append("\n### Open Questions")
        lines.extend(f"- {question}" for question in state.open_questions)
    if state.approval_note:
        lines.append(f"\n### Approval Note\n{state.approval_note}")
    if not state.has_draft() and not state.focus:
        lines.append("\nNo structured draft recorded yet. Ask the assistant to explore and call `plan_draft`.")
    return "\n".join(lines)


def _review_presentation(state: PlanState, *, model: str | None, active: bool) -> CommandPresentation:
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
            "content": _render_plan_markdown(state, model=model),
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


class _PlanDraftArgs(Arguments):
    goal: str = Field(min_length=1, max_length=1000, description="Concise overall goal of the implementation plan.")
    steps: tuple[str, ...] = Field(min_length=1, max_length=40, description="Ordered concrete implementation steps.")
    files: tuple[str, ...] = Field(default=(), max_length=60, description="Workspace files expected to be read/modified/created.")
    checks: tuple[str, ...] = Field(default=(), max_length=30, description="Verification tests or commands to run after implementing.")
    open_questions: tuple[str, ...] = Field(default=(), max_length=20, description="Unresolved tradeoffs or questions for the user.")

    @field_validator("goal", mode="before")
    @classmethod
    def _clean_goal(cls, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("goal must be a non-empty string")
        return value.strip()

    @field_validator("steps", "files", "checks", "open_questions", mode="before")
    @classmethod
    def _clean_items(cls, value: object) -> tuple[str, ...]:
        if value is None:
            return ()
        if not isinstance(value, (list, tuple)):
            raise ValueError("plan list fields must be string arrays")
        cleaned: list[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("plan list entries must be non-empty strings")
            cleaned.append(item.strip())
        return tuple(cleaned)


class PlanCommand(PydanticCommand[_PlanArgs]):
    """Enter plan mode or inspect/update the active plan draft."""

    args_model = _PlanArgs

    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="plan",
        description="Enter read-only plan mode or inspect the active structured plan.",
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
            event_payload: dict[str, object] = {}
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
                data={"active": True, "changed": True, "model": effective_model, "focus": focus},
            )

        changed_focus = args.focus is not None and args.focus != state.focus
        next_state = replace(state, phase="drafting", focus=focus)
        if changed_focus or state.phase != "drafting":
            services.replace_state(next_state.as_payload(), expected_version=version, scope="session")
        output = _render_plan_markdown(next_state, model=effective_model)
        return CommandResult(
            status="ok",
            output=output,
            data={"active": True, "changed": changed_focus, "model": effective_model, "focus": focus},
            presentation=_review_presentation(next_state, model=effective_model, active=True),
        )


class PlanApproveCommand(PydanticCommand[_PlanApproveArgs]):
    """Approve the drafted plan, restore default implementation model, and hand off steps."""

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
        goal = state.goal
        if not goal:
            goal = state.focus or "Approved conversational plan (follow the agreed plan steps from the preceding discussion)"
        approved_state = replace(
            state,
            phase="approved",
            goal=goal,
            approval_note=args.note if args.note is not None else state.approval_note,
        )
        services.replace_state(approved_state.as_payload(), expected_version=version, scope="session")
        cleared = services.clear_overlay()
        still_ro = services.session_read_only()
        services.stage_event(
            "plan_approved",
            {
                "goal": approved_state.goal,
                "step_count": len(approved_state.steps),
                "cleared_overlay": cleared,
            },
        )
        lines = [APPROVED_OUTPUT, f"Goal: {approved_state.goal}"]
        if approved_state.steps:
            lines.append(f"Steps queued: {len(approved_state.steps)}")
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
                "goal": approved_state.goal,
                "step_count": len(approved_state.steps),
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


class PlanDraftTool(PydanticTool[_PlanDraftArgs]):
    """Model-facing SESSION tool to record or refine the structured plan draft while in plan mode."""

    args_model = _PlanDraftArgs

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="plan_draft",
        description=(
            "Record or update the structured implementation plan draft (goal, ordered steps, files, checks, "
            "open_questions) while plan mode is active."
        ),
        input_schema=_PlanDraftArgs.model_json_schema(),
        effects=frozenset({ToolEffect.SESSION}),
        replay_policy="never",
    )

    def invoke_args(self, args: _PlanDraftArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        _ = context
        if not services.overlay_active():
            return ToolFailure(self.definition.name, "Plan mode is not active; enter /plan before updating the plan draft.")
        state, version = _load_plan_state(services)
        next_state = replace(
            state,
            phase="drafting",
            goal=args.goal,
            steps=args.steps,
            files=args.files,
            checks=args.checks,
            open_questions=args.open_questions,
            approval_note=None,
        )
        services.replace_state(next_state.as_payload(), expected_version=version, scope="session")
        return ToolSuccess(
            tool_name=self.definition.name,
            output=TextOutput(
                f"Plan draft updated: {args.goal} ({len(args.steps)} step(s), "
                f"{len(args.files)} file(s), {len(args.checks)} check(s)). "
                "Await user /plan approve or /plan off."
            ),
            body=OpaqueToolBody(
                {
                    "goal": next_state.goal,
                    "steps": list(next_state.steps),
                    "files": list(next_state.files),
                    "checks": list(next_state.checks),
                    "open_questions": list(next_state.open_questions),
                }
            ),
        )


def plan_context(context: ToolContext, services: PluginServices) -> ContextContribution | None:
    """Contribute plan-mode rules or approved handoff at the cache-safe dynamic tail."""
    _ = context
    overlay = services.overlay_state()
    state, _ = _load_plan_state(services)
    if overlay is not None:
        parts = [PLAN_MODE_INSTRUCTION]
        if state.focus:
            parts.append(f"Current planning focus: {state.focus}")
        if state.has_draft():
            parts.append(_render_plan_markdown(state, model=overlay.model))
        else:
            parts.append("No plan_draft has been saved yet; explore read-only and call `plan_draft` when ready.")
        return ContextContribution(content="\n\n".join(parts), cache_scope="dynamic")
    if state.phase == "approved":
        lines = ["[Approved Implementation Plan — execute using the repository tools below]"]
        if state.focus:
            lines.append(f"Focus: {state.focus}")
        if state.goal:
            lines.append(f"Goal: {state.goal}")
        if state.steps:
            lines.append("Steps:")
            lines.extend(f"{idx}. {step}" for idx, step in enumerate(state.steps, start=1))
        if state.files:
            lines.append("Files: " + ", ".join(state.files))
        if state.checks:
            lines.append("Verification checks: " + "; ".join(state.checks))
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
    """Declarative live/overlay summary of the active plan draft or pending handoff."""

    name: str = "draft"

    def render(self, session_id: str, services: PluginServices) -> PluginViewDescriptor:
        _ = session_id
        overlay = services.overlay_state()
        state, _ = _load_plan_state(services)
        if overlay is not None and (state.has_draft() or state.focus):
            rows: list[dict[str, str]] = []
            if state.focus:
                rows.append({"label": "Focus", "value": state.focus[:120]})
            if state.goal:
                rows.append({"label": "Goal", "value": state.goal[:140]})
            if state.steps:
                rows.append({"label": "Steps", "value": f"{len(state.steps)} step(s): {state.steps[0][:100]}"})
            if state.files:
                rows.append({"label": "Files", "value": ", ".join(state.files[:4])})
            if state.open_questions:
                rows.append({"label": "Open", "value": f"{len(state.open_questions)} question(s)"})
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
                data={"label": "Plan Handoff", "value": state.goal[:120]},
                live=True,
                placement="live",
            )
        return PluginViewDescriptor(
            owner="plan",
            name=self.name,
            title="Plan Draft",
            view_type="markdown",
            data={"content": _render_plan_markdown(state, model=overlay.model if overlay else None)},
            live=False,
            placement="overlay",
        )


def prepare_plan_deactivation(
    state: Mapping[str, object],
    scope: str,
    scope_key: str,
    tip_sequence: int | None,
) -> Mapping[str, object]:
    """Validate and clear transient plan drafts/handoffs when disabling the ``plan`` plugin."""
    _ = (scope, scope_key, tip_sequence)
    if state:
        PlanState.from_payload(state)
    return {}


def prepare_plan_fork(
    state: Mapping[str, object],
    fork_context: SessionForkContext,
) -> Mapping[str, object]:
    """Preserve validated plan draft/phase state at the causal fork sequence."""
    _ = fork_context
    if not state:
        return state
    return PlanState.from_payload(state).as_payload()
