"""Session plan state, ``local://plans/`` file storage, selector resolution, and Markdown rendering."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from voidcode.sdk.commands import CommandPresentation
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import LOCAL_URI_PREFIX
from voidcode.sdk.views import ViewAction

PLANS_SUBDIR: Final[str] = "plans"
PLANS_URI_PREFIX: Final[str] = f"{LOCAL_URI_PREFIX}{PLANS_SUBDIR}/"
PLAN_FILE_URI: Final[str] = f"{PLANS_URI_PREFIX}01-plan.md"
_MAX_PLAN_CHARS: Final[int] = 32_768
_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"[^\w]+|_+")
_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^(\d+)-")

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


def optional_text(raw: object, *, field_name: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"plan state field {field_name!r} must be a string or null")
    stripped = raw.strip()
    return stripped or None


def validate_plan_uri(raw: object) -> str:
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
    """Persistent session-scoped planning metadata and active plan URI."""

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
            focus=optional_text(raw.get("focus"), field_name="focus"),
            plan_uri=validate_plan_uri(raw.get("plan_uri", PLAN_FILE_URI)),
            approval_note=optional_text(raw.get("approval_note"), field_name="approval_note"),
        )

    def as_payload(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "phase": self.phase,
            "focus": self.focus,
            "plan_uri": self.plan_uri,
            "approval_note": self.approval_note,
        }


def load_plan_state(services: PluginServices) -> tuple[PlanState, int]:
    raw, version = services.get_state("session")
    return PlanState.from_payload(raw), version


def plans_dir(services: PluginServices) -> Path:
    return (services.session_local_dir(create=False) / PLANS_SUBDIR).resolve()


def list_plan_entries(services: PluginServices) -> tuple[tuple[str, Path], ...]:
    directory = plans_dir(services)
    if directory.is_symlink() or not directory.is_dir():
        return ()
    entries: list[tuple[str, Path]] = []
    for child in sorted(directory.iterdir(), key=lambda p: p.name):
        if child.is_symlink() or not child.is_file() or child.suffix != ".md":
            continue
        entries.append((f"{PLANS_URI_PREFIX}{child.name}", child))
    return tuple(entries)


def allocate_plan_uri(services: PluginServices, focus: str | None) -> str:
    directory = plans_dir(services)
    entries = list_plan_entries(services)
    highest = len(entries)
    for _, path in entries:
        matched = _PREFIX_RE.match(path.stem)
        if matched is not None:
            highest = max(highest, int(matched.group(1)))
    next_num = highest + 1
    slug = _SLUG_RE.sub("-", focus or "").strip("-").lower()[:40].strip("-") or "plan"
    while (directory / f"{next_num:02d}-{slug}.md").exists():
        next_num += 1
    return f"{PLANS_URI_PREFIX}{next_num:02d}-{slug}.md"


def resolve_plan_selector(services: PluginServices, target: str) -> str:
    cleaned = target.strip()
    if not cleaned or "\0" in cleaned or ".." in cleaned.split("/"):
        raise ValueError(f"invalid plan selector: {target!r}")
    entries = list_plan_entries(services)
    if not entries:
        raise ValueError(f"No plans found under {PLANS_URI_PREFIX}.")

    candidates = {cleaned}
    if not cleaned.startswith(LOCAL_URI_PREFIX):
        bare = cleaned.lstrip("/")
        candidates.add(f"{PLANS_URI_PREFIX}{bare}")
        if not bare.endswith(".md"):
            candidates.add(f"{PLANS_URI_PREFIX}{bare}.md")
    for uri, _ in entries:
        if uri in candidates:
            return uri

    if cleaned.isdigit():
        num = int(cleaned)
        matched = [uri for uri, path in entries if (m := _PREFIX_RE.match(path.stem)) is not None and int(m.group(1)) == num]
        if len(matched) == 1:
            return matched[0]
        if len(matched) > 1:
            raise ValueError(f"Ambiguous plan index {cleaned}: {', '.join(matched)}")

    available = ", ".join(uri for uri, _ in entries)
    raise ValueError(f"Plan not found: {cleaned}. Available: {available}")


def read_plan_path(target: Path, *, root: Path, plan_uri: str) -> str | None:
    resolved = target.resolve()
    if not resolved.is_relative_to(root) or target.is_symlink() or not resolved.is_file():
        return None
    text = resolved.read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        return None
    if len(text) > _MAX_PLAN_CHARS:
        return f"{text[:_MAX_PLAN_CHARS]}\n\n... (truncated; read {plan_uri} for full plan)"
    return text


def read_plan_file(services: PluginServices, plan_uri: str) -> str | None:
    rel = plan_uri[len(LOCAL_URI_PREFIX) :].lstrip("/")
    if not rel:
        return None
    root = services.session_local_dir(create=False).resolve()
    return read_plan_path(root / rel, root=root, plan_uri=plan_uri)


def summary_line(draft_text: str | None) -> str | None:
    if not draft_text:
        return None
    for raw_line in draft_text.splitlines():
        cleaned = raw_line.strip().lstrip("#").strip()
        if cleaned:
            return cleaned[:120]
    return None


def summarize_entries(services: PluginServices) -> tuple[tuple[str, str | None], ...]:
    root = services.session_local_dir(create=False).resolve()
    summaries: list[tuple[str, str | None]] = []
    for uri, path in list_plan_entries(services):
        summaries.append((uri, summary_line(read_plan_path(path, root=root, plan_uri=uri))))
    return tuple(summaries)


def actions_payload(actions: tuple[ViewAction, ...]) -> list[dict[str, object]]:
    return [
        {
            "label": action.label,
            "action": action.action,
            "arguments": dict(action.arguments),
            "prepare_input": action.prepare_input,
        }
        for action in actions
    ]


def draft_required_message(plan_uri: str) -> str:
    return f"No non-empty plan to approve at `{plan_uri}`. Ask the assistant to write the draft, or use /plan off to leave without approving."


def render_plan_markdown(
    state: PlanState,
    *,
    model: str | None,
    draft_text: str | None,
    other_plans: tuple[tuple[str, str | None], ...] = (),
) -> str:
    lines: list[str] = ["## Implementation Plan"]
    if model:
        lines.append(f"- **Planning Model**: `{model}`")
    lines.append(f"- **Plan File**: `{state.plan_uri}`")
    if state.focus:
        lines.append(f"- **Focus**: {state.focus}")
    if draft_text:
        lines.append(f"\n{draft_text}")
    else:
        lines.append(f"\n{draft_required_message(state.plan_uri)}")
    if state.approval_note:
        lines.append(f"\n### Approval Note\n{state.approval_note}")
    if other_plans:
        lines.append(f"\n### Session Plans (`{PLANS_URI_PREFIX}`)")
        for uri, summary in other_plans:
            marker = " *(active)*" if uri == state.plan_uri else ""
            suffix = f" — {summary}" if summary else ""
            lines.append(f"- `{uri}`{marker}{suffix}")
    return "\n".join(lines)


def review_presentation(
    state: PlanState,
    *,
    model: str | None,
    active: bool,
    draft_text: str | None,
    other_plans: tuple[tuple[str, str | None], ...] = (),
) -> CommandPresentation:
    actions: tuple[ViewAction, ...]
    if active:
        actions = (
            (ViewAction(label="Approve & Execute", action="plan.approve"), ViewAction(label="Exit Plan Mode", action="plan.off"))
            if draft_text is not None
            else ()
        )
        title = f"Plan Review · {model or 'read-only'}"
    else:
        actions = (ViewAction(label="Enter Plan Mode", action="plan"),)
        title = "Plan Mode Inactive"
    return CommandPresentation(
        title=title,
        view_type="markdown",
        data={
            "content": render_plan_markdown(state, model=model, draft_text=draft_text, other_plans=other_plans),
            "actions": actions_payload(actions),
        },
    )
