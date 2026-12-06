"""The workspace-only, single-file ast_grep replace tool."""

from __future__ import annotations

import difflib
from pathlib import Path
from typing import Any, ClassVar

from voidcode.capabilities.files._common import MAX_MUTATION_CONTENT_BYTES
from voidcode.capabilities.files.syntax_check import tree_sitter_warnings
from voidcode.capabilities.tool_errors import expected_failures, raise_tool_diagnostic
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import PluginServices, ProcessResult
from voidcode.sdk.tools import (
    Change,
    ConfirmedStop,
    OpaqueToolBody,
    OutputBounds,
    PydanticTool,
    TextOutput,
    ToolDefinition,
    ToolDiagnostics,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
)

from .args import AstGrepReplaceArgs, AstGrepReplaceTarget
from .language import _ignore_flags, _resolved_language
from .process import (
    _APPLY_CAPTURE_BYTES,
    _extract_matches,
    _parse_applied_count,
    _run_ast_grep,
    _short,
    _spill_output,
    _truncated_or_failed,
    _warning_lines,
)
from .rendering import _match_result_output, _select_matches_for_budget, _warnings_block, _with_match_counts
from .targets import _file_digest, _load_replace_target, _raise_stale_edit, _ReplaceTarget, _resolve_replace_candidate


class AstGrepReplaceTool(PydanticTool[AstGrepReplaceArgs]):
    args_model = AstGrepReplaceArgs

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="ast_grep_replace",
        icon=Icon(glyph="⌕"),
        description=(
            "Structural rewrite with ast-grep. Mutates regular file(s) inside the workspace with expectedHash preflight "
            "(either a single path+expectedHash or multi-file targets with staged preflight); "
            "directories, symlinks, and external targets are refused."
        ),
        input_schema=AstGrepReplaceArgs.model_json_schema(),
        effects=frozenset({ToolEffect.WRITE}),
        replay_policy="never",
        path_argument_keys=("path", "targets[].path"),
    )

    @expected_failures
    def invoke_args(self, args: AstGrepReplaceArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        workspace = context.require_workspace()
        if args.targets is not None:
            return self._invoke_multi(args, args.targets, workspace=workspace, timeout_seconds=30, services=services)
        return self._invoke(args, workspace=workspace, timeout_seconds=30, services=services)

    def _invoke(self, args: AstGrepReplaceArgs, *, workspace: Path, timeout_seconds: int, services: PluginServices) -> ToolResult:
        if args.path is None or args.expectedHash is None:
            raise ValueError("single-file ast_grep_replace requires path and expectedHash")
        candidate, display_path = _resolve_replace_candidate(workspace=workspace, path_text=args.path)
        target = _load_replace_target(candidate, display_path)
        if args.expectedHash != target.source_hash:
            _raise_stale_edit(display_path, expected_hash=args.expectedHash, actual_hash=target.source_hash, after_preview=False)
        lang = _resolved_language(
            args.lang,
            candidate=candidate,
            display_path=display_path,
            workspace=workspace,
            services=services,
            timeout_seconds=timeout_seconds,
            stage="replace",
        )
        cmd = ["ast-grep", "run", "--json=stream", "-p", args.pattern, "-r", args.rewrite, "--lang", lang]
        cmd.extend(_ignore_flags(include_hidden=args.include_hidden, respect_gitignore=args.respect_gitignore))
        cmd.extend(["--", display_path])
        completed = _run_ast_grep(
            cmd=cmd,
            workspace=workspace,
            services=services,
            timeout_seconds=timeout_seconds,
            query=False,
        )
        failure = _truncated_or_failed(
            completed,
            tool_name=self.definition.name,
            services=services,
            timeout_seconds=timeout_seconds,
            stage="replace preview",
            timeout_reason="edit_failed",
        )
        if failure is not None:
            return failure
        matches = _extract_matches(completed, stage="replace preview")
        warnings = _warning_lines(completed.stderr)
        for match in matches:
            raw_path = match.get("file")
            if not isinstance(raw_path, str) or not raw_path:
                raise_tool_diagnostic(
                    message="ast-grep native match is missing its target file path.",
                    error_kind="tool_execution_error",
                    reason="edit_failed",
                    retry_guidance="Retry the replacement; if it persists, check the installed ast-grep version.",
                    details={"stage": "replace preview"},
                )
            raw = Path(raw_path)
            matched = (raw if raw.is_absolute() else workspace.resolve() / raw).resolve()
            if matched != candidate:
                raise_tool_diagnostic(
                    message=f"ast-grep native match escaped the single-file target: {raw_path}",
                    error_kind="tool_execution_error",
                    reason="edit_failed",
                    retry_guidance="Retry with a single workspace file whose path is the only match target.",
                    details={"path": display_path, "matched_path": raw_path},
                )
        current = _load_replace_target(candidate, display_path)
        if current.source_hash != target.source_hash:
            _raise_stale_edit(display_path, expected_hash=target.source_hash, actual_hash=current.source_hash, after_preview=True)
        if not matches:
            output_text = f"No AST replacements in {display_path}."
            output_text += _warnings_block(warnings)
            body: dict[str, Any] = {
                "path": display_path,
                "pattern": args.pattern,
                "rewrite": args.rewrite,
                "lang": lang,
                "replacement_count": 0,
                "applied": False,
                "mode": "replace",
                "timeout_seconds": timeout_seconds,
                "source_hash": target.source_hash,
                "final_hash": target.source_hash,
                "byte_count": target.byte_count,
                "warnings": list(warnings),
                "matches": [],
                "match_count": 0,
                "matches_truncated": False,
                "truncated": False,
            }
            return ToolSuccess(tool_name=self.definition.name, output=TextOutput(output_text), body=OpaqueToolBody(body))

        apply_cmd = ["ast-grep", "run", "-p", args.pattern, "-r", args.rewrite, "--lang", lang]
        apply_cmd.extend(_ignore_flags(include_hidden=args.include_hidden, respect_gitignore=args.respect_gitignore))
        apply_cmd.extend(["-U", "--", display_path])
        applied = _run_ast_grep(
            cmd=apply_cmd,
            workspace=workspace,
            services=services,
            timeout_seconds=timeout_seconds,
            query=False,
            max_output_bytes=_APPLY_CAPTURE_BYTES,
        )
        apply_warnings = _warning_lines(applied.stderr)
        if applied.cancelled or applied.timed_out or applied.truncated or applied.exit_code != 0:
            return self._apply_failure(
                applied,
                target=target,
                display_path=display_path,
                services=services,
                timeout_seconds=timeout_seconds,
            )
        final = _load_replace_target(candidate, display_path)
        if final.source_hash == target.source_hash:
            message = f"ast-grep reported success but {display_path} is unchanged."
            message += _warnings_block(apply_warnings)
            return ToolFailure(
                tool_name=self.definition.name,
                error=message,
                output=TextOutput(message),
                diagnostics=ToolDiagnostics(
                    kind="no_op",
                    summary=message,
                    details={"path": display_path, "source_hash": target.source_hash, "warnings": list(apply_warnings)},
                    guidance="Check that the pattern actually matches and the rewrite can change the target, then retry.",
                ),
            )
        diff: str | None = None
        if target.original_text is not None and final.original_text is not None:
            diff = "".join(
                difflib.unified_diff(
                    target.original_text.splitlines(keepends=True),
                    final.original_text.splitlines(keepends=True),
                    fromfile=f"a/{display_path}",
                    tofile=f"b/{display_path}",
                )
            )
        reported = _parse_applied_count(applied.stdout)
        if reported is not None and reported != len(matches):
            apply_warnings += (f"ast-grep reported {reported} applied change(s) but preview found {len(matches)} match(es).",)
        syntax_warnings = tree_sitter_warnings(display_path, final.original_text, language=lang) if final.original_text is not None else ()
        all_warnings = warnings + apply_warnings + syntax_warnings
        header = f"Applied {len(matches)} AST replacement(s) in {display_path}"
        preview, rendered_matches, budget_truncated = _select_matches_for_budget(matches, header_text=header, rewrite=args.rewrite)
        if budget_truncated:
            header += f"\nShowing the first {len(preview)} matches."
        if rendered_matches:
            header += "\n" + rendered_matches
        header += _warnings_block(all_warnings)
        output, _ = _match_result_output(header, completed.stdout, services=services, truncated=budget_truncated)
        body = {
            "path": display_path,
            "pattern": args.pattern,
            "rewrite": args.rewrite,
            "lang": lang,
            "replacement_count": len(matches),
            "applied": True,
            "mode": "replace",
            "timeout_seconds": timeout_seconds,
            "source_hash": target.source_hash,
            "final_hash": final.source_hash,
            "byte_count": final.byte_count,
            "apply_reported_count": reported,
            "warnings": list(all_warnings),
            **_with_match_counts(preview, total_count=len(matches), truncated=budget_truncated),
        }
        if diff is not None:
            body["diff"] = diff
        else:
            body["diff_omitted"] = f"target exceeds the {MAX_MUTATION_CONTENT_BYTES // 1024} KiB diff budget"
        return ToolSuccess(
            tool_name=self.definition.name,
            output=output,
            body=OpaqueToolBody(body),
            changes=(Change(display_path, content_hash=final.source_hash),),
        )

    def _invoke_multi(
        self,
        args: AstGrepReplaceArgs,
        raw_targets: list[AstGrepReplaceTarget],
        *,
        workspace: Path,
        timeout_seconds: int,
        services: PluginServices,
    ) -> ToolResult:
        """Staged preflight across multiple regular workspace files before applying rewrites."""
        targets: list[_ReplaceTarget] = []
        target_by_path: dict[Path, _ReplaceTarget] = {}
        expected_by_path: dict[Path, str] = {}
        for item in raw_targets:
            candidate, display_path = _resolve_replace_candidate(workspace=workspace, path_text=item.path)
            if candidate in target_by_path:
                raise_tool_diagnostic(
                    message=f"ast_grep_replace targets contains duplicate path: {display_path}",
                    error_kind="tool_input_mismatch",
                    reason="invalid_path",
                    retry_guidance="Pass each target file path at most once in targets.",
                    details={"path": display_path},
                )
            loaded = _load_replace_target(candidate, display_path)
            targets.append(loaded)
            target_by_path[candidate] = loaded
            expected_by_path[candidate] = item.expectedHash

        for target in targets:
            expected_hash = expected_by_path[target.path]
            if expected_hash != target.source_hash:
                _raise_stale_edit(
                    target.display_path,
                    expected_hash=expected_hash,
                    actual_hash=target.source_hash,
                    after_preview=False,
                )

        if args.lang is not None:
            lang = _resolved_language(
                args.lang,
                candidate=targets[0].path,
                display_path=targets[0].display_path,
                workspace=workspace,
                services=services,
                timeout_seconds=timeout_seconds,
                stage="replace",
            )
        else:
            inferred: list[str] = []
            seen_suffixes: set[str] = set()
            for target in targets:
                suffix = target.path.suffix.lower()
                if suffix in seen_suffixes and inferred:
                    continue
                seen_suffixes.add(suffix)
                inferred.append(
                    _resolved_language(
                        None,
                        candidate=target.path,
                        display_path=target.display_path,
                        workspace=workspace,
                        services=services,
                        timeout_seconds=timeout_seconds,
                        stage="replace",
                    )
                )
            unique_langs = tuple(dict.fromkeys(inferred))
            if len(unique_langs) != 1:
                raise_tool_diagnostic(
                    message=f"ast_grep_replace multi-file targets span multiple languages without explicit lang: {', '.join(unique_langs)}",
                    error_kind="tool_input_mismatch",
                    reason="invalid_arguments",
                    retry_guidance="Pass explicit lang or split multi-file targets by language.",
                    details={"languages": list(unique_langs)},
                )
            lang = unique_langs[0]

        preview_cmd = ["ast-grep", "run", "--json=stream", "-p", args.pattern, "-r", args.rewrite, "--lang", lang]
        preview_cmd.extend(_ignore_flags(include_hidden=args.include_hidden, respect_gitignore=args.respect_gitignore))
        preview_cmd.extend(["--", *[target.display_path for target in targets]])
        completed = _run_ast_grep(
            cmd=preview_cmd,
            workspace=workspace,
            services=services,
            timeout_seconds=timeout_seconds,
            query=False,
        )
        failure = _truncated_or_failed(
            completed,
            tool_name=self.definition.name,
            services=services,
            timeout_seconds=timeout_seconds,
            stage="replace preview",
            timeout_reason="edit_failed",
        )
        if failure is not None:
            return failure
        matches = _extract_matches(completed, stage="replace preview")
        warnings = _warning_lines(completed.stderr)

        matched_paths: list[Path] = []
        matched_seen: set[Path] = set()
        resolved_workspace = workspace.resolve()
        for match in matches:
            raw_path = match.get("file")
            if not isinstance(raw_path, str) or not raw_path:
                raise_tool_diagnostic(
                    message="ast-grep native match is missing its target file path.",
                    error_kind="tool_execution_error",
                    reason="edit_failed",
                    retry_guidance="Retry the replacement; if it persists, check the installed ast-grep version.",
                    details={"stage": "replace preview"},
                )
            raw = Path(raw_path)
            matched = (raw if raw.is_absolute() else resolved_workspace / raw).resolve()
            if matched not in target_by_path:
                raise_tool_diagnostic(
                    message=f"ast-grep native match escaped the declared replace targets: {raw_path}",
                    error_kind="tool_execution_error",
                    reason="edit_failed",
                    retry_guidance="Retry with regular workspace file paths only inside targets.",
                    details={"matched_path": raw_path},
                )
            if matched not in matched_seen:
                matched_seen.add(matched)
                matched_paths.append(matched)

        for target in targets:
            current = _load_replace_target(target.path, target.display_path)
            if current.source_hash != target.source_hash:
                _raise_stale_edit(
                    target.display_path,
                    expected_hash=target.source_hash,
                    actual_hash=current.source_hash,
                    after_preview=True,
                )

        if not matches:
            output_text = f"No AST replacements across {len(targets)} target file(s)."
            output_text += _warnings_block(warnings)
            body: dict[str, Any] = {
                "paths": [target.display_path for target in targets],
                "pattern": args.pattern,
                "rewrite": args.rewrite,
                "lang": lang,
                "replacement_count": 0,
                "applied": False,
                "mode": "replace_multi",
                "timeout_seconds": timeout_seconds,
                "files": [
                    {
                        "path": target.display_path,
                        "source_hash": target.source_hash,
                        "final_hash": target.source_hash,
                        "byte_count": target.byte_count,
                    }
                    for target in targets
                ],
                "warnings": list(warnings),
                "matches": [],
                "match_count": 0,
                "matches_truncated": False,
                "truncated": False,
            }
            return ToolSuccess(tool_name=self.definition.name, output=TextOutput(output_text), body=OpaqueToolBody(body))

        matched_targets = [target_by_path[path] for path in matched_paths]
        apply_cmd = ["ast-grep", "run", "-p", args.pattern, "-r", args.rewrite, "--lang", lang]
        apply_cmd.extend(_ignore_flags(include_hidden=args.include_hidden, respect_gitignore=args.respect_gitignore))
        apply_cmd.extend(["-U", "--", *[target.display_path for target in matched_targets]])
        applied = _run_ast_grep(
            cmd=apply_cmd,
            workspace=workspace,
            services=services,
            timeout_seconds=timeout_seconds,
            query=False,
            max_output_bytes=_APPLY_CAPTURE_BYTES,
        )
        apply_warnings = _warning_lines(applied.stderr)
        if applied.cancelled or applied.timed_out or applied.truncated or applied.exit_code != 0:
            return self._apply_failure_multi(
                applied,
                targets=matched_targets,
                services=services,
                timeout_seconds=timeout_seconds,
            )

        file_entries: list[dict[str, Any]] = []
        changes: list[Change] = []
        syntax_warnings: list[str] = []
        for target in matched_targets:
            final = _load_replace_target(target.path, target.display_path)
            if final.source_hash != target.source_hash:
                changes.append(Change(target.display_path, content_hash=final.source_hash))
                if final.original_text is not None:
                    syntax_warnings.extend(tree_sitter_warnings(target.display_path, final.original_text, language=lang))
            entry: dict[str, Any] = {
                "path": target.display_path,
                "source_hash": target.source_hash,
                "final_hash": final.source_hash,
                "byte_count": final.byte_count,
            }
            if target.original_text is not None and final.original_text is not None and final.source_hash != target.source_hash:
                entry["diff"] = "".join(
                    difflib.unified_diff(
                        target.original_text.splitlines(keepends=True),
                        final.original_text.splitlines(keepends=True),
                        fromfile=f"a/{target.display_path}",
                        tofile=f"b/{target.display_path}",
                    )
                )
            elif final.source_hash != target.source_hash:
                entry["diff_omitted"] = f"target exceeds the {MAX_MUTATION_CONTENT_BYTES // 1024} KiB diff budget"
            file_entries.append(entry)

        if not changes:
            message = f"ast-grep reported success across {len(matched_targets)} file(s), but no target bytes changed."
            message += _warnings_block(apply_warnings)
            return ToolFailure(
                tool_name=self.definition.name,
                error=message,
                output=TextOutput(message),
                diagnostics=ToolDiagnostics(
                    kind="no_op",
                    summary=message,
                    details={"paths": [t.display_path for t in matched_targets], "warnings": list(apply_warnings)},
                    guidance="Check that the pattern actually matches and the rewrite changes target files, then retry.",
                ),
            )

        reported = _parse_applied_count(applied.stdout)
        if reported is not None and reported != len(matches):
            apply_warnings += (f"ast-grep reported {reported} applied change(s) but preview found {len(matches)} match(es).",)
        all_warnings = warnings + apply_warnings + tuple(dict.fromkeys(syntax_warnings))
        header = f"Applied {len(matches)} AST replacement(s) across {len(changes)} file(s)"
        preview, rendered_matches, budget_truncated = _select_matches_for_budget(matches, header_text=header, rewrite=args.rewrite)
        if budget_truncated:
            header += f"\nShowing the first {len(preview)} matches."
        if rendered_matches:
            header += "\n" + rendered_matches
        header += _warnings_block(all_warnings)
        output, _ = _match_result_output(header, completed.stdout, services=services, truncated=budget_truncated)
        body = {
            "paths": [change.path for change in changes],
            "pattern": args.pattern,
            "rewrite": args.rewrite,
            "lang": lang,
            "replacement_count": len(matches),
            "applied": True,
            "mode": "replace_multi",
            "timeout_seconds": timeout_seconds,
            "apply_reported_count": reported,
            "files": file_entries,
            "warnings": list(all_warnings),
            **_with_match_counts(preview, total_count=len(matches), truncated=budget_truncated),
        }
        return ToolSuccess(
            tool_name=self.definition.name,
            output=output,
            body=OpaqueToolBody(body),
            changes=tuple(changes),
        )

    def _apply_failure_multi(
        self,
        applied: ProcessResult,
        *,
        targets: list[_ReplaceTarget],
        services: PluginServices,
        timeout_seconds: int,
    ) -> ToolResult:
        changes: list[Change] = []
        for target in targets:
            state = _file_digest(target.path)
            if state is not None and state[0] != target.source_hash:
                changes.append(Change(target.display_path, content_hash=state[0]))
        artifact = _spill_output(applied, services=services, media_type="text/plain; charset=utf-8")
        artifact_line = f" Captured output: {artifact.uri}." if artifact is not None else ""
        partial_note = f" Modified {len(changes)} file(s) before interruption: {', '.join(c.path for c in changes)}." if changes else ""
        if applied.cancelled:
            message = f"ast-grep replace was cancelled after it may have started.{partial_note}{artifact_line}"
            return ToolFailure(
                tool_name=self.definition.name,
                error=message,
                output=TextOutput(message, bounds=OutputBounds(partial=True, reference=artifact, source="ast-grep:replace")),
                diagnostics=ToolDiagnostics(
                    kind="tool_cancelled",
                    summary=message,
                    details={"stage": "replace apply", "changed": bool(changes)},
                    guidance="Verify current file contents with read before retrying.",
                ),
                execution=ConfirmedStop(cancellation_signalled=True),
                changes=tuple(changes),
            )
        if applied.timed_out:
            message = f"ast-grep replace timed out after {timeout_seconds}s.{partial_note}{artifact_line}"
            return ToolFailure(
                tool_name=self.definition.name,
                error=message,
                output=TextOutput(message, bounds=OutputBounds(partial=True, reference=artifact, source="ast-grep:replace")),
                diagnostics=ToolDiagnostics(
                    kind="tool_execution_error",
                    summary=message,
                    details={"stage": "replace apply", "timeout_seconds": timeout_seconds, "changed": bool(changes)},
                    guidance="Read affected files to verify partial changes, then retry with current hashes.",
                ),
                timeout_seconds=timeout_seconds,
                changes=tuple(changes),
            )
        reason = "process_capture_failed" if applied.truncated else "edit_failed"
        detail = "output exceeded the capture limit" if applied.truncated else _short(applied.stderr.strip()) or "ast-grep replace failed"
        message = f"ast-grep replace failed: {detail}.{partial_note}{artifact_line}"
        return ToolFailure(
            tool_name=self.definition.name,
            error=message,
            output=TextOutput(message, bounds=OutputBounds(partial=True, reference=artifact, source="ast-grep:replace")),
            diagnostics=ToolDiagnostics(
                kind="tool_execution_error",
                summary=message,
                details={"reason": reason, "stage": "replace apply", "changed": bool(changes), "stderr": _short(applied.stderr)},
                guidance="Read affected files to verify any partial rewrite, then retry with current hashes.",
            ),
            changes=tuple(changes),
        )

    def _apply_failure(
        self,
        applied: ProcessResult,
        *,
        target: _ReplaceTarget,
        display_path: str,
        services: PluginServices,
        timeout_seconds: int,
    ) -> ToolResult:
        state = _file_digest(target.path)
        changes: tuple[Change, ...] = ()
        partial_note = ""
        if state is not None and state[0] != target.source_hash:
            changes = (Change(display_path, content_hash=state[0]),)
            partial_note = f" The target may have been partially rewritten; current SHA-256 is {state[0]}."
        artifact = _spill_output(applied, services=services, media_type="text/plain; charset=utf-8")
        artifact_line = f" Captured output: {artifact.uri}." if artifact is not None else ""
        if applied.cancelled:
            message = f"ast-grep replace was cancelled after it may have started.{partial_note}{artifact_line}"
            return ToolFailure(
                tool_name=self.definition.name,
                error=message,
                output=TextOutput(message, bounds=OutputBounds(partial=True, reference=artifact, source="ast-grep:replace")),
                diagnostics=ToolDiagnostics(
                    kind="tool_cancelled",
                    summary=message,
                    details={"stage": "replace apply", "changed": bool(changes)},
                    guidance="Verify the file's current contents with read before retrying.",
                ),
                execution=ConfirmedStop(cancellation_signalled=True),
                changes=changes,
            )
        if applied.timed_out:
            message = f"ast-grep replace timed out after {timeout_seconds}s.{partial_note}{artifact_line}"
            return ToolFailure(
                tool_name=self.definition.name,
                error=message,
                output=TextOutput(message, bounds=OutputBounds(partial=True, reference=artifact, source="ast-grep:replace")),
                diagnostics=ToolDiagnostics(
                    kind="tool_execution_error",
                    summary=message,
                    details={"reason": "edit_failed", "stage": "replace apply", "timeout_seconds": timeout_seconds, "changed": bool(changes)},
                    guidance="Read the file to verify any partial rewrite, then retry with its current hash.",
                ),
                timeout_seconds=timeout_seconds,
                changes=changes,
            )
        reason = "process_capture_failed" if applied.truncated else "edit_failed"
        detail = "output exceeded the capture limit" if applied.truncated else _short(applied.stderr.strip()) or "ast-grep replace failed"
        message = f"ast-grep replace failed: {detail}.{partial_note}{artifact_line}"
        return ToolFailure(
            tool_name=self.definition.name,
            error=message,
            output=TextOutput(message, bounds=OutputBounds(partial=True, reference=artifact, source="ast-grep:replace")),
            diagnostics=ToolDiagnostics(
                kind="tool_execution_error",
                summary=message,
                details={"reason": reason, "stage": "replace apply", "changed": bool(changes), "stderr": _short(applied.stderr)},
                guidance="Read the file to verify any partial rewrite, then retry with its current hash.",
            ),
            changes=changes,
        )


__all__ = ["AstGrepReplaceTool"]
