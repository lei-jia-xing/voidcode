"""Workspace file write tool: atomic create or overwrite with commit-race protection."""

from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import ClassVar

from pydantic import Field

from voidcode.capabilities.atomic_file import replace_file
from voidcode.sdk.arguments import Arguments
from voidcode.sdk.hooks import InvocationFinishedFact
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import (
    CONFIRMED_CANCELLED_STOP,
    ApprovalPreviewSpec,
    Change,
    PydanticTool,
    TextOutput,
    ToolDefinition,
    ToolDiagnostics,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
    clip_utf8_bytes,
)

from ..tool_errors import expected_failures, raise_tool_diagnostic
from .mutation import clip_diff_text, enforce_content_bound, invalid_path_failure, outside_workspace_failure, raise_symlink_target
from .paths import (
    MAX_MUTATION_CONTENT_BYTES,
    PathEscapesWorkspaceError,
    literal_target_path,
    parse_local_relative,
    resolve_target_path,
    summarize_diff,
)


@dataclass(frozen=True, slots=True)
class WriteResultBody:
    path: str
    sha256: str
    bytes: int
    diff: str | None = None
    additions: int | None = None
    deletions: int | None = None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "path": self.path,
            "sha256": self.sha256,
            "bytes": self.bytes,
        }
        if self.diff is not None:
            payload["diff"] = self.diff
            payload["additions"] = self.additions
            payload["deletions"] = self.deletions
        return payload


class _WriteArgs(Arguments):
    path: str = Field(min_length=1, description="Workspace-relative path or local://<path> session URI.")
    content: str = Field(description="Complete UTF-8 file contents (at most 64 KiB of UTF-8 bytes).")


class _WriteCancelled(Exception):
    """Cancellation observed between preparing and committing a sibling file."""


def _hash_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


_STALE_PREVIEW_MAX_LINES = 12
_STALE_PREVIEW_MAX_BYTES = 1024


def _raise_if_cancelled(context: ToolContext) -> None:
    if context.abort_signal is not None and context.abort_signal.cancelled:
        raise _WriteCancelled


def _last_known_path_hash(
    services: PluginServices,
    display_path: str,
    target_path: Path,
    *,
    context: ToolContext,
) -> str | None:
    """Return the latest recorded SHA-256 hash for ``display_path`` from committed facts.

    Returns ``None`` if the path was never observed, was deleted/moved away, or had a
    tracked mutation without a post-change hash so valid writes are never blocked falsely.
    """
    target_keys = {display_path, str(target_path)}
    last_hash: str | None = None
    after_sequence = 0
    while True:
        _raise_if_cancelled(context)
        page = services.read_facts(after_sequence=after_sequence, limit=200)
        for fact in page.facts:
            if not isinstance(fact, InvocationFinishedFact) or fact.status != "ok":
                continue
            for observation in fact.reads:
                if observation.path in target_keys and not observation.clipped:
                    last_hash = observation.content_hash
            if fact.changes is not None:
                for change in fact.changes:
                    if change.operation == "delete" and change.path in target_keys:
                        last_hash = None
                    elif change.operation == "move":
                        if change.old_path in target_keys:
                            last_hash = None
                        if change.path in target_keys:
                            last_hash = change.content_hash
                    elif change.path in target_keys:
                        last_hash = change.content_hash
        if not page.has_more or page.next_sequence <= after_sequence:
            break
        after_sequence = page.next_sequence
    return last_hash


def _clip_preview_lines(text: str) -> str:
    lines = text.splitlines()
    truncated_lines = len(lines) > _STALE_PREVIEW_MAX_LINES
    if truncated_lines:
        lines = lines[:_STALE_PREVIEW_MAX_LINES]
    body = "\n".join(lines)
    if truncated_lines:
        body += "\n..."
    clipped, was_clipped = clip_utf8_bytes(body, _STALE_PREVIEW_MAX_BYTES)
    return clipped + "\n..." if was_clipped else clipped


def _stale_read_preview(
    candidate: Path,
    *,
    initial_stat: os.stat_result,
    display_path: str,
    proposed_content: str,
) -> str:
    try:
        if initial_stat.st_size <= MAX_MUTATION_CONTENT_BYTES:
            current_text = candidate.read_bytes().decode("utf-8", errors="replace")
            diff_text, _, _ = summarize_diff(path=display_path, before=current_text, after=proposed_content)
            if diff_text:
                return f"Current diff against proposed content:\n{_clip_preview_lines(diff_text)}"
            return f"Current on-disk content ({initial_stat.st_size} bytes, SHA-256 differs from proposed content)."
        with candidate.open("rb") as stream:
            sample = stream.read(_STALE_PREVIEW_MAX_BYTES * 2).decode("utf-8", errors="replace")
        return f"Current on-disk content preview ({initial_stat.st_size} bytes):\n{_clip_preview_lines(sample)}"
    except OSError as exc:
        return f"(unable to preview current content: {exc})"


def _commit_overwrite(
    candidate: Path,
    content_bytes: bytes,
    *,
    initial_stat: os.stat_result,
    initial_hash: str,
    context: ToolContext,
    display_path: str,
) -> str | None:
    """Replace an existing file atomically; return its previous text when small enough for a diff."""
    temp_fd, temp_path_str = tempfile.mkstemp(prefix=".voidcode_write_", dir=candidate.parent)
    temp_path = Path(temp_path_str)
    try:
        with os.fdopen(temp_fd, "wb") as stream:
            stream.write(content_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_path, initial_stat.st_mode)

        _raise_if_cancelled(context)

        if not candidate.exists():
            raise_tool_diagnostic(
                message=f"write rejected because the target was deleted concurrently: {display_path}",
                error_kind="stale_edit",
                reason="commit_race",
                retry_guidance="Read the target path again, then retry the write against the current state.",
                details={"path": display_path},
            )
        current = candidate.stat()
        if current.st_ino != initial_stat.st_ino:
            raise_tool_diagnostic(
                message=f"write rejected because the target was replaced concurrently: {display_path}",
                error_kind="stale_edit",
                reason="commit_race",
                retry_guidance="Read the target path again, then retry the write against the current file.",
                details={"path": display_path},
            )
        # Stream the recheck so a large existing file never has to fit in memory.
        if _hash_file(candidate) != initial_hash:
            raise_tool_diagnostic(
                message=f"write rejected because the target changed concurrently: {display_path}",
                error_kind="stale_edit",
                reason="commit_race",
                retry_guidance="Read the target path again, then retry the write against the current state.",
                details={"path": display_path},
            )
        before_text: str | None = None
        if current.st_size <= MAX_MUTATION_CONTENT_BYTES:
            before_text = candidate.read_bytes().decode("utf-8", errors="replace")
        os.replace(temp_path, candidate)
        return before_text
    finally:
        temp_path.unlink(missing_ok=True)


class WriteTool(PydanticTool[_WriteArgs]):
    args_model = _WriteArgs

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="write",
        icon=Icon(glyph="✚"),
        description="Write a UTF-8 file in the workspace or local:// (max 64 KiB).",
        manual=(
            "- Targets a workspace-relative path or a session-local scratch URI (local://<path>).\n"
            "- Creates a new file or atomically overwrites an existing file.\n"
            "- Prefer edit when modifying a bounded region of an existing file."
        ),
        effects=frozenset({ToolEffect.WRITE}),
        path_argument_keys=("path",),
        supports_local_uris=True,
        replay_policy="never",
        approval_preview=ApprovalPreviewSpec(
            path_key="path",
            before_key=None,
            after_key="content",
        ),
    )

    @expected_failures
    def invoke_args(
        self,
        args: _WriteArgs,
        *,
        context: ToolContext,
        services: PluginServices,
    ) -> ToolResult:
        if context.abort_signal is not None and context.abort_signal.cancelled:
            return ToolFailure(
                self.definition.name,
                error="write cancelled before committing the file",
                execution=CONFIRMED_CANCELLED_STOP,
            )

        workspace = context.require_workspace().resolve()
        content_bytes = args.content.encode("utf-8")
        enforce_content_bound(len(content_bytes), tool_name=self.definition.name)

        try:
            is_local = parse_local_relative(args.path) is not None
            local_root = services.session_local_dir(create=True) if is_local else None
            candidate, display_path, is_local = resolve_target_path(
                workspace,
                args.path,
                local_root=local_root,
                allow_outside_workspace=False,
            )
        except PathEscapesWorkspaceError:
            return outside_workspace_failure(self.definition.name, args.path)
        except (OSError, ValueError) as exc:
            return invalid_path_failure(self.definition.name, args.path, detail=str(exc))

        if candidate.is_dir():
            raise_tool_diagnostic(
                message=f"write refuses to overwrite a directory: {args.path}",
                error_kind="tool_input_mismatch",
                reason="not_a_regular_file",
                retry_guidance="Retry with a file path; writing a file inside a directory creates that file.",
                details={"path": display_path},
            )
        if literal_target_path(workspace, args.path, local_root=local_root).is_symlink():
            raise_symlink_target(self.definition.name, args.path)

        initial_stat: os.stat_result | None = None
        initial_hash = ""
        try:
            if candidate.exists():
                initial_stat = candidate.stat()
                initial_hash = _hash_file(candidate)
        except OSError as exc:
            raise_tool_diagnostic(
                message=f"write failed while inspecting {display_path}: {exc}",
                error_kind="tool_execution_error",
                reason="write_failed",
                retry_guidance="Retry the write; if the failure persists, check the target's permissions.",
                details={"path": display_path},
            )

        if context.abort_signal is not None and context.abort_signal.cancelled:
            return ToolFailure(
                self.definition.name,
                error="write cancelled before committing the file",
                execution=CONFIRMED_CANCELLED_STOP,
            )

        if initial_stat is not None and not is_local:
            try:
                expected_hash = _last_known_path_hash(services, display_path, candidate, context=context)
            except _WriteCancelled:
                return ToolFailure(
                    self.definition.name,
                    error="write cancelled before committing the file",
                    execution=CONFIRMED_CANCELLED_STOP,
                )
            if expected_hash is not None and expected_hash != initial_hash:
                preview = _stale_read_preview(
                    candidate,
                    initial_stat=initial_stat,
                    display_path=display_path,
                    proposed_content=args.content,
                )
                message = (
                    f"write rejected because {display_path} changed on disk since it was last read "
                    f"(expected SHA-256 {expected_hash}, found {initial_hash}).\n"
                    f"{preview}"
                )
                return ToolFailure(
                    self.definition.name,
                    error=message,
                    output=TextOutput(message),
                    diagnostics=ToolDiagnostics(
                        kind="stale_read",
                        summary=message,
                        details={
                            "reason": "stale_read",
                            "path": display_path,
                            "expected_hash": expected_hash,
                            "actual_hash": initial_hash,
                        },
                        guidance=f"Read {display_path} before overwriting, then retry write (or use edit) after reviewing the changes.",
                    ),
                )

        try:
            containment_root = local_root.resolve() if local_root is not None else workspace
            candidate.parent.mkdir(parents=True, exist_ok=True)
            parent_inside_workspace = candidate.parent.resolve().is_relative_to(containment_root)
        except OSError as exc:
            raise_tool_diagnostic(
                message=f"write failed while preparing {display_path}: {exc}",
                error_kind="tool_execution_error",
                reason="write_failed",
                retry_guidance="Retry the write; if the failure persists, check the target's parent directory permissions.",
                details={"path": display_path},
            )
        if not parent_inside_workspace:
            raise_tool_diagnostic(
                message=f"write refuses a parent directory outside the workspace: {args.path}",
                error_kind="tool_input_mismatch",
                reason="outside_workspace",
                retry_guidance="Retry with a workspace-relative path; read, glob, and grep may still access external files.",
                details={"path": args.path},
            )

        before_text: str | None = None
        try:
            if initial_stat is None:
                # ``os.link`` inside replace_file makes creation exclusive: a concurrently
                # created target fails instead of being clobbered by a check-then-replace.
                replace_file(candidate, content_bytes, expected_content=None)
            else:
                before_text = _commit_overwrite(
                    candidate,
                    content_bytes,
                    initial_stat=initial_stat,
                    initial_hash=initial_hash,
                    context=context,
                    display_path=display_path,
                )
        except _WriteCancelled:
            return ToolFailure(
                self.definition.name,
                error="write cancelled before committing the file",
                execution=CONFIRMED_CANCELLED_STOP,
            )
        except FileExistsError:
            raise_tool_diagnostic(
                message=f"write rejected because the target was created concurrently: {display_path}",
                error_kind="stale_edit",
                reason="commit_race",
                retry_guidance="Inspect the target path and retry the write against the current state.",
                details={"path": display_path},
            )
        except OSError as exc:
            raise_tool_diagnostic(
                message=f"write failed while committing {display_path}: {exc}",
                error_kind="tool_execution_error",
                reason="write_failed",
                retry_guidance="Retry the write; if the failure persists, check the target's parent directory permissions and free space.",
                details={"path": display_path},
            )

        written_hash = hashlib.sha256(content_bytes).hexdigest()
        output_text = f"Wrote {len(content_bytes)} byte(s) to {display_path} (SHA-256: {written_hash})"
        diff_text: str | None = None
        additions: int | None = None
        deletions: int | None = None
        if before_text is not None and before_text != args.content:
            diff_text, additions, deletions = summarize_diff(path=display_path, before=before_text, after=args.content)
            if diff_text:
                output_text += f"\n{clip_diff_text(diff_text)}"

        body = WriteResultBody(
            path=display_path,
            sha256=written_hash,
            bytes=len(content_bytes),
            diff=diff_text,
            additions=additions,
            deletions=deletions,
        )
        if initial_stat is None:
            added_lines = sum(1 for _ in StringIO(args.content, newline=""))
            presentation = f"Created {display_path} (+{added_lines} -0)"
        else:
            presentation = "" if diff_text is not None else f"Wrote {len(content_bytes)} bytes to {display_path}"
        return ToolSuccess(
            self.definition.name,
            output=TextOutput(output_text, presentation=presentation),
            body=body,
            changes=(Change(display_path, "create" if initial_stat is None else "update", content_hash=written_hash, scratch=is_local),),
        )
