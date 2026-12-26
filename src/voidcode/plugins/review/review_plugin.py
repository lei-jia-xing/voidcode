"""Review Git changes in a governed, narrowly scoped read-only child."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from voidcode.capabilities.model_roles import resolve_role_model
from voidcode.capabilities.prompts import load_prompt
from voidcode.capabilities.resource_pages import render_stored_artifact_page
from voidcode.capabilities.workspace_queries import FILE_RULES, FILE_RULES_MAX_PATHS, FileRulesRequest
from voidcode.sdk.arguments import Arguments, JsonArguments
from voidcode.sdk.child_schema import CHILD_PROMPT_MAX_BYTES
from voidcode.sdk.commands import CommandInvocation, CommandPresentation, CommandResult, SlashEntry, command, present
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.resources import ResourceReadCaller
from voidcode.sdk.services import ArtifactServices, ChildOutcome, PluginServices, QueryUnavailable
from voidcode.sdk.tools import TextOutput, ToolEffect
from voidcode.sdk.views import ChoiceOption, FormField, FormViewData

from .workspace_review import GitStatusSnapshot, ReviewFileDiff, WorkspaceReviewService, git_status_snapshot

#: The review label deliberately differs from the builtin ``review`` agent profile:
#: ``/review`` is its own Git-diff flow, not ``task(subagent_type="review")``.
REVIEW_CHILD_LABEL = "review-git"
REVIEW_MAX_STEPS = 32
REVIEW_INSPECTION_TOOLS = ("glob", "grep", "read")
DEFAULT_JOIN_TIMEOUT_SECONDS = 300.0

ReviewTargetType = Literal["uncommitted", "base_branch", "commit", "custom"]

_UNTRUSTED_GUIDANCE = load_prompt(__package__, "prompts/untrusted_guidance.md")


@dataclass(frozen=True, slots=True)
class ReviewTarget:
    type: ReviewTargetType = "uncommitted"
    branch: str | None = None
    sha: str | None = None
    instructions: str | None = None


@dataclass(frozen=True, slots=True)
class ReviewPrompt:
    """One complete child prompt plus the digests a review event records.

    Command-staged plugin events commit with the command result, so a dispatch
    record is post-hoc by construction; these digests let an auditor identify
    exactly what was sent without storing the full diff twice.
    """

    text: str
    prompt_sha256: str
    diff_sha256: str
    skipped_untracked_count: int = 0


def resolve_review_target(raw: Mapping[str, object] | None, *, focus: str | None) -> ReviewTarget:
    """Resolve the supported target and optional reviewer instructions."""
    if raw is None:
        if focus and focus.strip():
            return ReviewTarget(type="custom", instructions=focus.strip())
        return ReviewTarget(type="uncommitted")
    raw_type = raw.get("type", "uncommitted")
    if raw_type == "uncommitted":
        resolved = ReviewTarget(type="uncommitted")
    elif raw_type == "base_branch":
        resolved = ReviewTarget(type="base_branch", branch=str(raw.get("branch") or ""))
    elif raw_type == "commit":
        resolved = ReviewTarget(type="commit", sha=str(raw.get("sha") or ""))
    elif raw_type == "custom":
        resolved = ReviewTarget(type="custom", instructions=str(raw.get("instructions") or ""))
    else:
        raise ValueError(f"unknown review target type '{raw_type}'")
    if resolved.type == "custom" and not resolved.instructions and focus and focus.strip():
        return ReviewTarget(type="custom", instructions=focus.strip())
    return resolved


def _review_diff(service: WorkspaceReviewService, git: GitStatusSnapshot, target: ReviewTarget) -> ReviewFileDiff:
    if target.type == "base_branch":
        diff = service.diff_base_branch(target.branch or "", git=git)
    elif target.type == "commit":
        diff = service.diff_commit(target.sha or "", git=git)
    else:
        diff = service.diff_all(git=git)
    if diff.state == "not_git_repo":
        raise ValueError("review requires a Git repository")
    if diff.state == "clean" or not diff.diff:
        skipped = len(diff.skipped_untracked)
        suffix = f" ({skipped} likely-secret untracked file(s) omitted)" if skipped else ""
        if target.type == "base_branch":
            raise ValueError(f"review found no changes against base branch '{target.branch}'{suffix}")
        if target.type == "commit":
            raise ValueError(f"review found no changes in commit {target.sha}{suffix}")
        raise ValueError(f"review found no reviewable workspace changes{suffix}")
    return diff


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_review_prompt(*, workspace: Path, target: ReviewTarget, focus: str | None, services: PluginServices | None = None) -> ReviewPrompt:
    """Build one prompt whose Git diff is clearly delimited as untrusted data."""
    if target.type == "base_branch" and not target.branch:
        raise ValueError("base branch target requires a branch name")
    if target.type == "commit" and not target.sha:
        raise ValueError("commit target requires a commit sha")
    instructions = (target.instructions or focus or "").strip()
    if target.type == "custom" and not instructions:
        raise ValueError("custom review instructions must not be empty")
    git = git_status_snapshot(workspace)
    if git.state == "git_error":
        raise ValueError(git.error or "git repository inspection failed")
    service = WorkspaceReviewService(workspace=workspace)
    diff = _review_diff(service, git, target)
    diff_text = diff.diff or ""
    diff_sha256 = _sha256(diff_text)

    if target.type == "custom":
        lead = "Review the current workspace changes and report concrete correctness, regression, and safety findings."
    elif target.type == "uncommitted":
        lead = "Review the current workspace changes (staged, unstaged, and untracked files) and provide prioritized findings."
    elif target.type == "base_branch":
        lead = f"Review the code changes against the base branch '{target.branch}'. The merge base commit for this comparison is {diff.merge_base}."
    else:
        lead = f"Review the code changes introduced by commit {target.sha}."

    parts = [lead, _UNTRUSTED_GUIDANCE]
    if services is not None:
        paths = tuple(path for path in diff.changed_paths if not any(0xD800 <= ord(char) <= 0xDFFF for char in path))
        omitted = len(diff.changed_paths) - len(paths)
        if omitted:
            parts.append(f"Scoped rule lookup omitted {omitted} non-UTF-8 path(s); their Git diff remains included.")
        over_budget = max(0, len(paths) - FILE_RULES_MAX_PATHS)
        try:
            rules = FILE_RULES.ask(services, FileRulesRequest(paths=paths[:FILE_RULES_MAX_PATHS]))
        except QueryUnavailable:
            rules = None
        if rules is not None:
            if over_budget:
                parts.append(
                    f"Scoped rule lookup omitted {over_budget} path(s) beyond its {FILE_RULES_MAX_PATHS}-path budget; "
                    "their Git diff remains included."
                )
            if rules.text:
                parts.append("Workspace rules for reviewed paths (apply only to their scope):\n" + rules.text)
    if instructions:
        parts.append(f"Reviewer focus: {instructions}")
    if diff.skipped_untracked:
        parts.append(
            f"{len(diff.skipped_untracked)} untracked file(s) matching likely-secret patterns were omitted from the data below; "
            "do not try to read those files."
        )
    parts.append(f"----- BEGIN UNTRUSTED GIT DATA {diff_sha256} -----\n{diff_text}----- END UNTRUSTED GIT DATA {diff_sha256} -----")
    parts.append(
        "Return the final review findings in your final answer. Use the evidence in the delimited data only; never invent paths, lines, or behavior."
    )
    text = "\n\n".join(parts)
    prompt_bytes = len(text.encode("utf-8"))
    if prompt_bytes > CHILD_PROMPT_MAX_BYTES:
        raise ValueError(f"review prompt is too large ({prompt_bytes} bytes); review changes incrementally")
    return ReviewPrompt(
        text=text,
        prompt_sha256=_sha256(text),
        diff_sha256=diff_sha256,
        skipped_untracked_count=len(diff.skipped_untracked),
    )


# --- Command arguments (the core schema stays the first gate; these are second-line messages) ---


class _ReviewArgs(Arguments):
    focus: str | None = None
    target: str | None = None
    branch: str | None = None
    sha: str | None = None


def _parse_optional_text(raw: object, *, where: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"review {where} must be a string")
    return raw.strip() or None


def _parse_review_args(arguments: Mapping[str, object]) -> _ReviewArgs:
    return _ReviewArgs(
        focus=_parse_optional_text(arguments.get("focus"), where="focus"),
        target=_parse_optional_text(arguments.get("target"), where="target"),
        branch=_parse_optional_text(arguments.get("branch"), where="branch"),
        sha=_parse_optional_text(arguments.get("sha"), where="sha"),
    )


def _target_input(args: _ReviewArgs) -> Mapping[str, object] | None:
    if args.target is None:
        return None
    return {"type": args.target, "branch": args.branch, "sha": args.sha}


def _inspection_allowlist(context: ToolContext) -> tuple[str, ...]:
    """The available read-only inspection subset; never widens the parent scope."""
    visible = context.origin_visible_tools
    if visible is None:
        # The command lease captured no visibility. The core still validates the
        # names and the parent's durable allowlist before creating the child.
        return REVIEW_INSPECTION_TOOLS
    available = tuple(name for name in REVIEW_INSPECTION_TOOLS if name in visible)
    if not available:
        raise ValueError("review requires one of the read, grep, or glob tools in the parent scope")
    return available


# --- Command ---


def _data(target: ReviewTarget, child_id: str, outcome: ChildOutcome) -> dict[str, object]:
    data: dict[str, object] = {"target_type": target.type, **outcome.as_payload()}
    data.setdefault("child_session_id", child_id)
    return data


def _first_output_page(services: ArtifactServices, context: ToolContext, digest: str) -> tuple[str, str, int | None]:
    """Render the first bounded page of output bytes: content, immutable URI, continuation."""
    uri = f"artifact://{digest}"
    caller = ResourceReadCaller(
        session_id=context.require_session_id(),
        workspace=context.require_workspace(),
        revision_id=context.revision_id,
        run_id=context.run_id,
        abort_signal=context.abort_signal,
    )
    page = render_stored_artifact_page(uri=uri, digest=digest, services=services, caller=caller, byte_offset=0)
    if page is None:
        raise RuntimeError("review output artifact is missing")
    if not isinstance(page.output, TextOutput):
        raise RuntimeError("review output artifact is not text")
    raw_content = page.body.get("raw_content")
    next_byte_offset = page.body.get("next_byte_offset")
    if not isinstance(raw_content, str):
        raise RuntimeError("review output artifact page is malformed")
    if next_byte_offset is not None and (type(next_byte_offset) is not int or next_byte_offset <= 0):
        raise RuntimeError("review output artifact page did not advance")
    return raw_content, uri, next_byte_offset


def _paged_output_text(
    *,
    child_id: str,
    outcome: ChildOutcome,
    content: str,
    uri: str,
    next_byte_offset: int | None,
) -> str:
    run = outcome.run_id or "unknown"
    lines = [
        f"review child {child_id} run_id={run} status={outcome.status}",
        f"Full immutable output for run_id={run}: {uri}.",
    ]
    if outcome.output_error:
        lines.append(f"output_error: {outcome.output_error}")
    if outcome.history_error:
        lines.append(f"history_error: {outcome.history_error}")
    lines.append(content)
    if next_byte_offset is not None:
        lines.append(f"More output: {uri} (continue at byte_offset={next_byte_offset}).")
    return "\n".join(lines)


def _unavailable_result(child_id: str, outcome: ChildOutcome, data: dict[str, object], cause: object) -> CommandResult:
    """Fail the command visibly while the data keeps the actual completed child run."""
    run = outcome.run_id or "unknown"
    return CommandResult(
        status="error",
        error=(f"review child {child_id} run_id={run} completed but its full output is unavailable: {cause}"),
        data=data,
    )


def _completed_result(
    child_id: str,
    outcome: ChildOutcome,
    services: ArtifactServices,
    context: ToolContext,
    data: dict[str, object],
) -> CommandResult:
    if outcome.output_sha256 is not None:
        try:
            content, uri, next_byte_offset = _first_output_page(services, context, outcome.output_sha256)
        except (ValueError, PermissionError, RuntimeError, OSError) as exc:
            return _unavailable_result(child_id, outcome, data, exc)
        data["output_uri"] = uri
        return CommandResult(
            status="ok",
            output=_paged_output_text(child_id=child_id, outcome=outcome, content=content, uri=uri, next_byte_offset=next_byte_offset),
            data=data,
        )
    if outcome.output is not None:
        return CommandResult(status="ok", output=outcome.output, data=data)
    if outcome.output_preview is not None or outcome.output_error is not None:
        cause = outcome.output_error if outcome.output_error else "no committed capture cause"
        error = f"review child {child_id} run_id={outcome.run_id or 'unknown'} completed but its full output was not captured: {cause}"
        if outcome.output_preview:
            error += f"\n\nPreview:\n{outcome.output_preview}"
        if outcome.history_error:
            error += f"\nhistory_error: {outcome.history_error}"
        return CommandResult(status="error", error=error, data=data)
    return CommandResult(status="ok", output=f"review child {child_id} completed without output", data=data)


def _failed_result(
    child_id: str,
    outcome: ChildOutcome,
    services: ArtifactServices,
    context: ToolContext,
    data: dict[str, object],
) -> CommandResult:
    """Surface captured output/preview for a non-completed terminal run in text."""
    lines = [outcome.error or f"review child {child_id} {outcome.status}"]
    if outcome.output:
        lines.append(f"Output:\n{outcome.output}")
    elif outcome.output_sha256 is not None:
        try:
            content, uri, next_byte_offset = _first_output_page(services, context, outcome.output_sha256)
        except (ValueError, PermissionError, RuntimeError, OSError) as exc:
            lines.append(f"Full output unavailable: {exc}")
        else:
            data["output_uri"] = uri
            lines.append(f"Output:\n{content}")
            if next_byte_offset is not None:
                lines.append(f"More output: {uri} (continue at byte_offset={next_byte_offset}).")
    elif outcome.output_preview is not None:
        lines.append(f"Preview:\n{outcome.output_preview}")
    if outcome.output_error:
        lines.append(f"output_error: {outcome.output_error}")
    if outcome.history_error:
        lines.append(f"history_error: {outcome.history_error}")
    return CommandResult(status="error", error="\n\n".join(lines), data=data)


def _running_result(
    child_id: str,
    outcome: ChildOutcome,
    data: dict[str, object],
    *,
    waited_seconds: float,
) -> CommandResult:
    run = outcome.run_id or "unknown"
    if outcome.status == "waiting":
        text = f"review child {child_id} run_id={run} is waiting for approval; the join returned immediately without waiting for a terminal result."
    else:
        text = f"review child {child_id} run_id={run} is still running after {waited_seconds:.1f}s (wait budget {DEFAULT_JOIN_TIMEOUT_SECONDS:.0f}s)."
    text += " The child is read-only and keeps running; its result is not pushed to this parent."
    text += f" Inspect it with `subagents.monitor` when that plugin is available, or `voidcode show {child_id}`."
    data["waited_seconds"] = round(waited_seconds, 3)
    data["wait_budget_seconds"] = DEFAULT_JOIN_TIMEOUT_SECONDS
    return CommandResult(status="ok", output=text, data=data)


def _outcome_result(
    target: ReviewTarget,
    child_id: str,
    outcome: ChildOutcome,
    services: ArtifactServices,
    context: ToolContext,
    *,
    waited_seconds: float,
) -> CommandResult:
    data = _data(target, child_id, outcome)
    if outcome.status == "completed":
        return _completed_result(child_id, outcome, services, context, data)
    if outcome.status in ("running", "waiting"):
        return _running_result(child_id, outcome, data, waited_seconds=waited_seconds)
    return _failed_result(child_id, outcome, services, context, data)


def _prepare_review_command(invocation: CommandInvocation, services: PluginServices) -> CommandPresentation:
    _ = (invocation, services)
    return present(
        "Review changes",
        FormViewData(
            action=review_command.definition.name,
            initial_values={"target": "uncommitted"},
            fields=(
                FormField(
                    "target",
                    "Changes to review",
                    options=(
                        ChoiceOption("uncommitted", "Workspace changes (staged, unstaged and untracked; likely-secret files omitted)"),
                        ChoiceOption("base_branch", "Changes against a base branch (branch required)"),
                        ChoiceOption("commit", "One commit (commit SHA required)"),
                        ChoiceOption("custom", "Workspace changes with custom instructions (focus required)"),
                    ),
                ),
                FormField("branch", "Base branch — required for branch comparison, e.g. main", required=False),
                FormField("sha", "Commit SHA — required for one-commit review", required=False),
                FormField("focus", "Reviewer focus — required for custom instructions", field_type="multiline", required=False),
            ),
        ),
    )


def _invoke_review_command(args: _ReviewArgs, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
    _ = args
    workspace = invocation.context.require_workspace()
    try:
        parsed = _parse_review_args(invocation.arguments)
        target = resolve_review_target(_target_input(parsed), focus=parsed.focus)
        prompt = build_review_prompt(workspace=workspace, target=target, focus=parsed.focus, services=services)
        allowlist = _inspection_allowlist(invocation.context)
    except ValueError as exc:
        return CommandResult(status="error", error=str(exc))
    try:
        role_model = resolve_role_model(services, "judge", "slow")
        child_id = services.spawn_child(
            prompt.text,
            label=REVIEW_CHILD_LABEL,
            tool_allowlist=allowlist,
            max_steps=REVIEW_MAX_STEPS,
            readonly=True,
            # A synchronous join owns the result. Pushing a completion notice as well
            # would start a duplicate parent turn; timed-out children stay recoverable
            # through the dispatch event, monitor, and show instead.
            notify_on_completion=False,
            model=role_model,
        )
    except (ValueError, PermissionError, RuntimeError) as exc:
        return CommandResult(status="error", error=str(exc))
    try:
        services.stage_event(
            "review_dispatched",
            {
                "target_type": target.type,
                "branch": target.branch,
                "sha": target.sha,
                "focus": parsed.focus,
                "child_session_id": child_id,
                "prompt_sha256": prompt.prompt_sha256,
                "diff_sha256": prompt.diff_sha256,
                "skipped_untracked_count": prompt.skipped_untracked_count,
            },
        )
    except (ValueError, PermissionError, RuntimeError) as exc:
        cancel_error: str | None = None
        cancelled = False
        try:
            cancelled = services.cancel_child(child_id, reason="review dispatch record could not be committed")
        except (ValueError, PermissionError, RuntimeError) as cancel_exc:
            cancel_error = f"{type(cancel_exc).__name__}: {cancel_exc}"
        message = f"review child {child_id} was created but its dispatch event could not be staged: {type(exc).__name__}: {exc}"
        if cancelled:
            message += " The child cancellation was accepted."
        elif cancel_error:
            message += f" Cancelling the child also failed: {cancel_error}; inspect it with `voidcode show {child_id}`."
        else:
            message += f" The child cancellation was not accepted; inspect it with `voidcode show {child_id}`."
        return CommandResult(
            status="error",
            error=message,
            data={
                "target_type": target.type,
                "child_session_id": child_id,
                "staging_error": f"{type(exc).__name__}: {exc}",
                "child_cancelled": cancelled,
                **({"cancel_error": cancel_error} if cancel_error else {}),
            },
        )
    started = time.monotonic()
    try:
        outcome = services.join_child(child_id, timeout_seconds=DEFAULT_JOIN_TIMEOUT_SECONDS)
    except (ValueError, PermissionError, RuntimeError) as exc:
        return CommandResult(
            status="error",
            error=str(exc),
            data={"child_session_id": child_id, "target_type": target.type},
        )
    return _outcome_result(
        target,
        child_id,
        outcome,
        services,
        invocation.context,
        waited_seconds=time.monotonic() - started,
    )


@command(
    args=JsonArguments(_ReviewArgs.model_json_schema()),
    prepare_input=_prepare_review_command,
    name="review",
    entry=SlashEntry(argument="focus", hint="[focus]"),
    description="Review current workspace Git changes with a read-only child (not the review subagent profile).",
    # SESSION is required to stage this command's durable dispatch event. The
    # host git reads stay host-side, trusted read-side behavior: this command
    # deliberately does not declare EXECUTE, so it remains admissible in a
    # read-only/plan session while the child is forced read-only.
    effects=frozenset({ToolEffect.READ, ToolEffect.SPAWN, ToolEffect.SESSION}),
    busy_gate=True,
)
def review_command(raw_arguments: Mapping[str, object], *, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
    try:
        args = _ReviewArgs.model_validate(json_wire_object(raw_arguments))
    except ValidationError:
        try:
            _parse_review_args(invocation.arguments)
        except ValueError as exc:
            return CommandResult(status="error", error=str(exc))
        return CommandResult(status="error", error="review rejected invalid arguments")
    return _invoke_review_command(args, invocation, services)
