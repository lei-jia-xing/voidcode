"""``/handoff`` command: distill current session state, files, and plans for a fresh session."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Literal

from pydantic import Field

from voidcode.capabilities.model_roles import resolve_role_model
from voidcode.capabilities.plan_queries import ACTIVE_PLAN
from voidcode.sdk.arguments import Arguments
from voidcode.sdk.commands import (
    CommandDefinition,
    CommandInvocation,
    CommandPresentation,
    CommandResult,
    PydanticCommand,
    SlashEntry,
)
from voidcode.sdk.hooks import InvocationFinishedFact
from voidcode.sdk.provider import ProviderMessage, ProviderTurnResult
from voidcode.sdk.services import (
    ModelQueryError,
    ModelQueryModelUnavailable,
    ModelQueryUnavailable,
    PluginServices,
    QueryContractError,
    QueryUnavailable,
)
from voidcode.sdk.tools import ToolEffect, clip_utf8_bytes
from voidcode.sdk.transcript import ContextRecord
from voidcode.sdk.views import ViewAction

from .compaction_plugin import _read_window

_MAX_FACT_PAGES = 5
_FACT_PAGE_LIMIT = 200
_MAX_MODIFIED_FILES = 25
_MAX_READ_FILES = 12
_MAX_PLANS = 5
_MAX_PLAN_EXCERPT_BYTES = 1500
_MAX_HISTORY_INPUT_BYTES = 16 * 1024
_MAX_HANDOFF_PROMPT_BYTES = 8 * 1024

_HANDOFF_SYSTEM_INSTRUCTIONS = (
    "You are preparing a concise, self-contained handoff prompt so a fresh coding agent session "
    "can seamlessly continue work without the old chat transcript. "
    "Produce crisp Markdown with these sections:\n"
    "1. **Objective** (incorporating the requested next goal if provided)\n"
    "2. **Completed So Far** (concrete outcomes, decisions, and verified facts only)\n"
    "3. **Relevant Files & URIs** (keep exact file paths and local:// plan references)\n"
    "4. **Remaining Tasks & Next Steps** (actionable checklist)\n"
    "5. **Constraints / Caveats** (only if established in the evidence)\n\n"
    "Rules: stay concise (under 600 words), preserve exact paths/symbols/commands, "
    "and never invent files or completed steps not present in the evidence."
)


class _HandoffArgs(Arguments):
    goal: str = Field(
        default="",
        description="Optional next-step goal or focus to carry into the fresh session.",
    )


@dataclass(frozen=True, slots=True)
class _PlanSnippet:
    uri: str
    title: str
    excerpt: str
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class _HandoffEvidence:
    source_session_id: str
    turn: int
    goal: str
    recent_turns: tuple[str, ...]
    modified_files: tuple[str, ...]
    read_files: tuple[str, ...]
    plans: tuple[_PlanSnippet, ...]

    @property
    def is_empty(self) -> bool:
        return not (self.goal or self.recent_turns or self.modified_files or self.read_files or self.plans)


def _extract_plan_title(path: Path, text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            if heading:
                return heading
    return path.stem


def _collect_active_plan(services: PluginServices, existing_uris: set[str]) -> _PlanSnippet | None:
    """Detect an active /plan session whose local://plans/*.md file has not been written yet."""
    active_uri: str | None = None
    active_focus: str | None = None
    try:
        answer = ACTIVE_PLAN.ask(services)
    except QueryUnavailable:
        answer = None
    except QueryContractError:
        return None
    if answer is not None:
        active_uri = answer.plan_uri
        active_focus = answer.focus.strip() if answer.focus and answer.focus.strip() else None
    elif services.overlay_active():
        active_uri = "local://plans/01-plan.md"
    if active_uri is None or active_uri in existing_uris:
        return None
    excerpt = f"Active planning session targeting `{active_uri}` (plan file not written yet)."
    if active_focus:
        excerpt = f"Focus: {active_focus}\n{excerpt}"
    return _PlanSnippet(
        uri=active_uri,
        title=active_focus or "Active Plan",
        excerpt=excerpt,
        truncated=False,
    )


def _collect_plans(services: PluginServices) -> tuple[_PlanSnippet, ...]:
    snippets: list[_PlanSnippet] = []
    try:
        local_root = services.session_local_dir(create=False)
    except OSError, RuntimeError, ValueError:
        local_root = None
    plans_dir = (local_root / "plans") if local_root is not None else None
    if plans_dir is not None and not plans_dir.is_symlink() and plans_dir.is_dir():
        for child in sorted(plans_dir.iterdir(), key=lambda p: p.name, reverse=True):
            if len(snippets) >= _MAX_PLANS:
                break
            if child.is_symlink() or not child.is_file() or child.suffix != ".md":
                continue
            try:
                raw = child.read_bytes()
            except OSError:
                continue
            text = raw.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            excerpt, was_cut = clip_utf8_bytes(text, _MAX_PLAN_EXCERPT_BYTES)
            snippets.append(
                _PlanSnippet(
                    uri=f"local://plans/{child.name}",
                    title=_extract_plan_title(child, text),
                    excerpt=excerpt.rstrip(),
                    truncated=was_cut,
                )
            )
    if len(snippets) < _MAX_PLANS:
        active_plan = _collect_active_plan(services, {snippet.uri for snippet in snippets})
        if active_plan is not None:
            snippets.insert(0, active_plan)
    return tuple(snippets)


def _collect_touched_files(services: PluginServices) -> tuple[tuple[str, ...], tuple[str, ...]]:
    modified: list[str] = []
    modified_seen: set[str] = set()
    read_paths: list[str] = []
    read_seen: set[str] = set()

    after_sequence = 0
    for _ in range(_MAX_FACT_PAGES):
        page = services.read_facts(after_sequence=after_sequence, limit=_FACT_PAGE_LIMIT)
        for fact in page.facts:
            if not isinstance(fact, InvocationFinishedFact):
                continue
            for change in fact.changes or ():
                if change.path and change.path not in modified_seen:
                    modified_seen.add(change.path)
                    modified.append(change.path)
            for obs in fact.reads:
                if obs.path and obs.path not in read_seen:
                    read_seen.add(obs.path)
                    read_paths.append(obs.path)
        if not page.has_more:
            break
        if page.next_sequence <= after_sequence:
            raise ValueError("handoff fact paging did not advance")
        after_sequence = page.next_sequence

    trimmed_modified = tuple(modified[-_MAX_MODIFIED_FILES:])
    mod_set = set(trimmed_modified)
    trimmed_reads = tuple(path for path in read_paths if path not in mod_set)[-_MAX_READ_FILES:]
    return trimmed_modified, trimmed_reads


def _render_recent_turns(records: Sequence[ContextRecord]) -> tuple[str, ...]:
    items: list[str] = []
    for record in records:
        content = record.content
        if isinstance(content, ProviderMessage):
            text = (content.content or "").strip()
            if not text:
                continue
            role = content.role
            if role == "user":
                clipped, cut = clip_utf8_bytes(text, 1200)
                items.append(f"User: {clipped}{'...' if cut else ''}")
            elif role == "assistant":
                clipped, cut = clip_utf8_bytes(text, 1200)
                items.append(f"Assistant: {clipped}{'...' if cut else ''}")
            elif role == "system" and "compacted" in text.lower():
                clipped, cut = clip_utf8_bytes(text, 2400)
                items.append(f"Prior summary:\n{clipped}{'...' if cut else ''}")
        elif isinstance(content, ProviderTurnResult):
            text = (content.output or "").strip()
            if text:
                clipped, cut = clip_utf8_bytes(text, 1200)
                items.append(f"Assistant: {clipped}{'...' if cut else ''}")

    # Keep the newest turns within the byte budget while preserving chronological order.
    selected: list[str] = []
    used = 0
    for entry in reversed(items):
        entry_bytes = len(entry.encode("utf-8")) + 2
        if selected and used + entry_bytes > _MAX_HISTORY_INPUT_BYTES:
            break
        selected.append(entry)
        used += entry_bytes
    selected.reverse()
    return tuple(selected)


def _format_evidence_block(evidence: _HandoffEvidence) -> str:
    sections: list[str] = [f"Source session: `{evidence.source_session_id}` (turn {evidence.turn})"]
    if evidence.goal:
        sections.append(f"## Requested Next Goal\n{evidence.goal}")
    if evidence.modified_files:
        sections.append("## Modified Files\n" + "\n".join(f"- `{path}`" for path in evidence.modified_files))
    if evidence.read_files:
        sections.append("## Key Read Files\n" + "\n".join(f"- `{path}`" for path in evidence.read_files))
    if evidence.plans:
        plan_blocks: list[str] = []
        for plan in evidence.plans:
            suffix = "\n...(excerpt truncated)" if plan.truncated else ""
            plan_blocks.append(f"### {plan.title} (`{plan.uri}`)\n{plan.excerpt}{suffix}")
        sections.append("## Session Plans (from source session local://)\n" + "\n\n".join(plan_blocks))
    if evidence.recent_turns:
        sections.append("## Recent Conversation\n" + "\n\n".join(evidence.recent_turns))
    return "\n\n".join(sections)


def _render_structured_brief(evidence: _HandoffEvidence) -> str:
    lines: list[str] = [
        f"# Handoff from session `{evidence.source_session_id[:8]}`",
        "",
    ]
    if evidence.goal:
        lines.extend(("## Next Goal", evidence.goal, ""))
    if evidence.modified_files:
        lines.append("## Modified Files")
        lines.extend(f"- `{path}`" for path in evidence.modified_files)
        lines.append("")
    if evidence.read_files:
        lines.append("## Key Read Files")
        lines.extend(f"- `{path}`" for path in evidence.read_files)
        lines.append("")
    if evidence.plans:
        lines.append("## Active Plans (carried over from source session)")
        for plan in evidence.plans:
            lines.append(f"### {plan.title} (`{plan.uri}`)")
            lines.append(plan.excerpt)
            if plan.truncated:
                lines.append("*(excerpt truncated)*")
            lines.append("")
    if evidence.recent_turns:
        lines.append("## Recent Context")
        for turn in evidence.recent_turns[-6:]:
            lines.append(turn)
            lines.append("")
    raw = "\n".join(lines).strip()
    clipped, cut = clip_utf8_bytes(raw, _MAX_HANDOFF_PROMPT_BYTES - 64)
    return f"{clipped}\n\n*(handoff brief truncated)*" if cut else clipped


def _render_model_brief(evidence: _HandoffEvidence, summary: str) -> str:
    parts: list[str] = [
        f"# Handoff from session `{evidence.source_session_id[:8]}`",
        "",
        summary.strip(),
    ]
    missing_plans = [plan for plan in evidence.plans if plan.uri not in summary]
    if missing_plans:
        plan_lines = [f"- `{plan.uri}` — {plan.title}" for plan in missing_plans]
        parts.extend(("", "## Source Session Plans", *plan_lines))
    raw = "\n".join(parts).strip()
    clipped, cut = clip_utf8_bytes(raw, _MAX_HANDOFF_PROMPT_BYTES - 64)
    return f"{clipped}\n\n*(handoff brief truncated)*" if cut else clipped


def _distill_handoff(services: PluginServices, evidence: _HandoffEvidence) -> tuple[str, Literal["model", "structured"]]:
    role_model = resolve_role_model(services, "compaction", "smol")
    prompt = f"{_HANDOFF_SYSTEM_INSTRUCTIONS}\n\n---\n\n{_format_evidence_block(evidence)}"
    try:
        answer = services.model_query(prompt, model=role_model)
    except ModelQueryUnavailable, ModelQueryModelUnavailable:
        return _render_structured_brief(evidence), "structured"
    cleaned = answer.strip()
    if not cleaned:
        raise ValueError("handoff model query returned blank output")
    return _render_model_brief(evidence, cleaned), "model"


class HandoffCommand(PydanticCommand[_HandoffArgs]):
    """``/handoff [goal]``: distill current context, files, and plans into a fresh-session prompt."""

    args_model = _HandoffArgs

    definition: ClassVar[CommandDefinition] = CommandDefinition(
        name="handoff",
        description="Distill current goal, modified files, and local plans into a handoff prompt for a fresh session.",
        effects=frozenset({ToolEffect.READ, ToolEffect.NETWORK}),
        busy_gate=False,
        entry=SlashEntry(argument="goal", hint="[next goal]"),
    )

    def invoke_args(self, args: _HandoffArgs, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        _ = invocation
        info = services.session_info()
        records, _reached_end = _read_window(services)
        modified_files, read_files = _collect_touched_files(services)
        plans = _collect_plans(services)
        recent_turns = _render_recent_turns(records)
        evidence = _HandoffEvidence(
            source_session_id=info.session_id,
            turn=info.turn,
            goal=args.goal.strip(),
            recent_turns=recent_turns,
            modified_files=modified_files,
            read_files=read_files,
            plans=plans,
        )
        if evidence.is_empty:
            return CommandResult(
                status="ok",
                output="Nothing to hand off yet: this session has no conversation history, plans, or goal.",
                data={
                    "empty": True,
                    "source_session_id": info.session_id,
                    "summary_source": "none",
                    "handoff_prompt": "",
                    "modified_files": [],
                    "read_files": [],
                    "plans": [],
                },
            )

        try:
            brief, summary_source = _distill_handoff(services, evidence)
        except (ModelQueryError, ValueError) as exc:
            return CommandResult(status="error", error=f"handoff failed: {exc}")

        actions = (
            ViewAction(label="New session with draft", kind="new_session", arguments={"draft": brief}),
            ViewAction(label="New session & send now", kind="new_session", arguments={"draft": brief, "submit": True}),
            ViewAction(label="Load into current composer", kind="seed_draft", arguments={"draft": brief}),
        )
        preview_note = (
            f"*Source: `{info.session_id[:8]}` · turn {info.turn} · {summary_source} summary"
            f" · {len(modified_files)} modified file(s) · {len(plans)} plan(s)*"
        )
        presentation = CommandPresentation(
            title="Session Handoff",
            view_type="markdown",
            data={
                "content": f"{preview_note}\n\n{brief}",
                "actions": [action.as_payload() for action in actions],
            },
        )
        return CommandResult(
            status="ok",
            output=brief,
            data={
                "empty": False,
                "source_session_id": info.session_id,
                "summary_source": summary_source,
                "handoff_prompt": brief,
                "modified_files": list(modified_files),
                "read_files": list(read_files),
                "plans": [{"uri": p.uri, "title": p.title} for p in plans],
            },
            presentation=presentation,
        )
