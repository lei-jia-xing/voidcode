"""Workspace-local Markdown prompts, submitted through the durable user queue."""

from __future__ import annotations

import heapq
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from pydantic import Field

from voidcode.capabilities.frontmatter import load_frontmatter_mapping, split_frontmatter
from voidcode.sdk.arguments import Arguments
from voidcode.sdk.commands import Command, CommandInvocation, CommandPresentation, CommandResult, SlashEntry, command, present
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import ToolEffect
from voidcode.sdk.views import MAX_VIEW_DATA_BYTES, ChoiceOption, FormField, FormViewData, NoticeViewData, view_data_bytes

from .config import SkillsConfig
from .limits import MAX_SKILL_BODY_BYTES, MAX_SKILL_FILE_BYTES, MAX_SKILLS, bounded_message

_PROMPT_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_COMMAND = "skills.prompt"
_PLACEHOLDER = "$ARGUMENTS"


@dataclass(frozen=True, slots=True)
class PromptTemplate:
    name: str
    description: str
    body: str

    def render(self, arguments: str) -> str:
        body_size = len(self.body.encode("utf-8"))
        args_size = len(arguments.encode("utf-8"))
        count = self.body.count(_PLACEHOLDER)
        if count:
            if body_size + count * (args_size - len(_PLACEHOLDER)) > MAX_SKILL_BODY_BYTES:
                raise ValueError(f"expanded prompt exceeds {MAX_SKILL_BODY_BYTES} UTF-8 bytes")
            rendered = self.body.replace(_PLACEHOLDER, arguments)
        elif arguments:
            rendered = self.body + "\n\nArguments:\n" + arguments
        else:
            rendered = self.body
        if not rendered.strip():
            raise ValueError("expanded prompt must not be empty")
        if len(rendered.encode("utf-8")) > MAX_SKILL_BODY_BYTES:
            raise ValueError(f"expanded prompt exceeds {MAX_SKILL_BODY_BYTES} UTF-8 bytes")
        return rendered


def _read_template(path: Path, *, root: Path) -> PromptTemplate:
    if not _PROMPT_NAME.fullmatch(path.stem):
        raise ValueError("template name must be a lowercase identifier (letters, digits, '_' or '-')")
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(root):
        raise ValueError("template resolves outside .voidcode/commands")
    if not stat.S_ISREG(resolved.stat().st_mode):
        raise ValueError("template must be a regular file")
    with resolved.open("rb") as stream:
        raw = stream.read(MAX_SKILL_FILE_BYTES + 1)
    if len(raw) > MAX_SKILL_FILE_BYTES:
        raise ValueError(f"template exceeds {MAX_SKILL_FILE_BYTES} bytes")
    text = raw.decode("utf-8")
    description = ""
    body = text.strip()
    if text.splitlines() and text.splitlines()[0].strip() == "---":
        metadata, body = split_frontmatter(text, require_body=True)
        fields = load_frontmatter_mapping(metadata)
        if set(fields) - {"name", "description"}:
            raise ValueError("template frontmatter accepts only name and description")
        if "name" in fields and fields["name"] != path.stem:
            raise ValueError("template name must match its filename")
        value = fields.get("description", "")
        if not isinstance(value, str):
            raise ValueError("template description must be text")
        description = bounded_message(value, limit=200)
    if not body:
        raise ValueError("template must have a non-empty Markdown body")
    if len(body.encode("utf-8")) > MAX_SKILL_BODY_BYTES:
        raise ValueError(f"template body exceeds {MAX_SKILL_BODY_BYTES} UTF-8 bytes")
    return PromptTemplate(path.stem, description, body)


def discover_templates(workspace: Path) -> tuple[tuple[PromptTemplate, ...], tuple[str, ...]]:
    workspace = workspace.resolve()
    root = (workspace / ".voidcode" / "commands").resolve()
    if not root.is_relative_to(workspace):
        raise ValueError(".voidcode/commands resolves outside the workspace")
    if not root.exists():
        return (), ()
    if not root.is_dir():
        raise ValueError(".voidcode/commands must be a directory")
    # Bounded, deterministic top-level enumeration; no recursive discovery.
    paths = heapq.nsmallest(MAX_SKILLS + 1, root.glob("*.md"), key=lambda item: item.name)
    templates: list[PromptTemplate] = []
    diagnostics: list[str] = []
    for path in paths[:MAX_SKILLS]:
        try:
            templates.append(_read_template(path, root=root))
        except (OSError, ValueError) as exc:
            label = path.name.encode("utf-8", errors="backslashreplace").decode("utf-8")
            diagnostics.append(bounded_message(f"{label}: {exc}"))
    if len(paths) > MAX_SKILLS:
        diagnostics.append(f"Only the first {MAX_SKILLS} templates are available")
    return tuple(templates), tuple(diagnostics)


class _PromptArgs(Arguments):
    selection: str = Field(min_length=1, max_length=MAX_SKILL_BODY_BYTES, description="Template name, optionally followed by literal arguments.")
    arguments: str | None = Field(default=None, max_length=MAX_SKILL_BODY_BYTES, description="Optional literal arguments for the selected template.")


def _diagnostic_notice(diagnostics: tuple[str, ...]) -> NoticeViewData:
    if not diagnostics:
        return NoticeViewData("No templates. Add .voidcode/commands/<name>.md.")
    retained = len(diagnostics)
    while retained:
        message = "\n".join(diagnostics[:retained])
        if retained < len(diagnostics):
            message += f"\n[{len(diagnostics) - retained} additional diagnostics omitted; invoke /prompt <name> for a specific entry.]"
        notice = NoticeViewData(message)
        if view_data_bytes(notice) <= MAX_VIEW_DATA_BYTES:
            return notice
        retained -= 1
    return NoticeViewData(f"{len(diagnostics)} diagnostics omitted; invoke /prompt <name> for a specific entry.")


def _template_form(templates: tuple[PromptTemplate, ...]) -> tuple[FormViewData, bool]:
    # Keep every stable identifier. Reduce only descriptions if the aggregate
    # JSON view limit is reached (UTF-8 length alone would undercount escaping).
    limit = 200
    while True:
        options = tuple(
            ChoiceOption(item.name, item.name, detail=bounded_message(item.description, limit=limit) if limit and item.description else None)
            for item in templates
        )
        data = FormViewData(
            fields=(FormField("selection", "Template", options=options), FormField("arguments", "Arguments", "multiline", required=False)),
            action=_COMMAND,
        )
        if view_data_bytes(data) <= MAX_VIEW_DATA_BYTES:
            return data, limit < 200
        # Names are ASCII and individually/count bounded, so zero detail fits.
        if not limit:
            raise ValueError("Prompt template identifiers exceed the view capacity")
        limit //= 2


def create_prompt_command(config: SkillsConfig) -> Command:
    def prepare_input(invocation: CommandInvocation, services: PluginServices) -> CommandPresentation:
        _ = services
        if not config.enabled:
            return present("Prompt templates", NoticeViewData("Skills are disabled. Enable skills and run /reload."))
        try:
            templates, diagnostics = discover_templates(invocation.context.require_workspace())
        except (OSError, ValueError) as exc:
            return present("Prompt templates", NoticeViewData(bounded_message(exc)))
        if not templates:
            return present("Prompt templates", _diagnostic_notice(diagnostics))
        data, shortened = _template_form(templates)
        # Invalid siblings are visible, but never selectable for submission.
        title = "Choose a prompt template"
        if shortened:
            title += " (descriptions shortened)"
        if diagnostics:
            title += " — " + bounded_message("; ".join(diagnostics))
        return present(title, data)

    @command(
        name=_COMMAND,
        description="Run a project Markdown prompt template with optional literal arguments.",
        args=_PromptArgs,
        entry=SlashEntry(path=("prompt",), argument="selection", hint="<name> [arguments]"),
        effects=frozenset({ToolEffect.READ, ToolEffect.SESSION}),
        prepare_input=prepare_input,
    )
    def run(args: _PromptArgs, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        if not config.enabled:
            return CommandResult(status="error", error="Skills are disabled. Enable skills and run /reload.")
        parts = args.selection.split(maxsplit=1)
        if not parts:
            return CommandResult(status="error", error="A prompt template name is required.")
        name, *rest = parts
        if args.arguments is not None and rest:
            return CommandResult(status="error", error="Supply arguments either after the template name or in the arguments field, not both.")
        arguments = args.arguments if args.arguments is not None else (rest[0] if rest else "")
        try:
            templates, diagnostics = discover_templates(invocation.context.require_workspace())
            selected = next((item for item in templates if item.name == name), None)
            if selected is None:
                detail = next((item for item in diagnostics if item.startswith(name + ".md:")), None)
                raise ValueError(detail or f"Unknown prompt template '{bounded_message(name)}'. Use /prompt to browse templates.")
            rendered = selected.render(arguments)
        except (OSError, ValueError) as exc:
            return CommandResult(status="error", error=bounded_message(exc))
        services.enqueue_continuation({"text": rendered}, role="user")
        return CommandResult(status="ok", output=f"Queued prompt template {name}.")

    return run
