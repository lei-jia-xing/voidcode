"""Unit tests for multi-file staged preflight in ast_grep_replace."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path

from tests.fixtures.fake_services import FakeServices
from voidcode.plugins.ast_grep.replace_tool import ast_grep_replace as AST_GREP_REPLACE_TOOL
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import ArtifactReference, ProcessResult
from voidcode.sdk.tools import TextOutput, ToolCall, ToolFailure, ToolSuccess


class _MultiAstServices(FakeServices):
    def __init__(self, target_updates: dict[Path, str], preview_matches: Sequence[Mapping[str, object]]) -> None:
        self.target_updates = target_updates
        self.preview_matches = preview_matches
        self.commands: list[Sequence[str]] = []
        self.mutate_on_preview: tuple[Path, str] | None = None
        self.reported_count: int | None = None
        self.apply_warning = ""

    def run_process(self, argv: Sequence[str], **kwargs: object) -> ProcessResult:
        _ = kwargs
        self.commands.append(argv)
        if "-U" in argv:
            sep = argv.index("--")
            for rel in argv[sep + 1 :]:
                for path, updated in self.target_updates.items():
                    if path.name == rel or str(path).endswith(rel):
                        path.write_text(updated, encoding="utf-8")
            reported = len(self.preview_matches) if self.reported_count is None else self.reported_count
            return ProcessResult(0, f"Applied {reported} changes\n", self.apply_warning, 1)
        if self.mutate_on_preview is not None:
            path, text = self.mutate_on_preview
            path.write_text(text, encoding="utf-8")
        ndjson = "\n".join(json.dumps(item) for item in self.preview_matches)
        if ndjson:
            ndjson += "\n"
        return ProcessResult(0 if self.preview_matches else 1, ndjson, "", 1)

    def spill_artifact(self, data: bytes | str, *, media_type: str = "text/plain; charset=utf-8") -> ArtifactReference:
        raw = data.encode() if isinstance(data, str) else data
        return ArtifactReference(hashlib.sha256(raw).hexdigest(), len(raw), media_type)


def _ctx(workspace: Path) -> ToolContext:
    return ToolContext(
        workspace=workspace,
        session_id="s-ast",
        run_id="r-ast",
        invocation_id="i-ast",
        revision_id="rev-ast",
        actor="model",
    )


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_multi_file_ast_replace_applies_and_reports_all_changes(tmp_path: Path) -> None:
    a = tmp_path / "a.py"
    b = tmp_path / "b.py"
    a.write_text("foo(1)\n", encoding="utf-8")
    b.write_text("foo(2)\n", encoding="utf-8")

    matches = [
        {"file": "a.py", "text": "foo(1)", "replacement": "bar(1)", "range": {"start": {"line": 0, "column": 0}, "end": {"line": 0, "column": 6}}},
        {"file": "b.py", "text": "foo(2)", "replacement": "bar(2)", "range": {"start": {"line": 0, "column": 0}, "end": {"line": 0, "column": 6}}},
    ]
    services = _MultiAstServices({a: "bar(1)\n", b: "bar(2)\n"}, matches)
    res = AST_GREP_REPLACE_TOOL.invoke(
        ToolCall(
            tool_name="ast_grep_replace",
            arguments={
                "pattern": "foo($X)",
                "rewrite": "bar($X)",
                "lang": "python",
                "apply": True,
                "targets": [
                    {"path": "a.py"},
                    {"path": "b.py"},
                ],
            },
        ),
        context=_ctx(tmp_path),
        services=services,
    )
    assert isinstance(res, ToolSuccess)
    assert len(res.changes) == 2
    assert isinstance(res.output, TextOutput)
    assert "-foo(1)" in res.output.text
    assert "+bar(2)" in res.output.text
    assert a.read_text(encoding="utf-8") == "bar(1)\n"
    assert b.read_text(encoding="utf-8") == "bar(2)\n"
    preview, apply_cmd = services.commands
    assert "--json=stream" in preview and "-U" in apply_cmd


def test_multi_file_staged_preflight_refuses_concurrent_edit_after_preview(tmp_path: Path) -> None:
    a = tmp_path / "a.py"
    b = tmp_path / "b.py"
    a.write_text("foo(1)\n", encoding="utf-8")
    b.write_text("foo(2)\n", encoding="utf-8")

    # Concurrent edit during preview stops before -U touches either file.
    matches = [
        {"file": "a.py", "text": "foo(1)", "replacement": "bar(1)", "range": {"start": {"line": 0, "column": 0}, "end": {"line": 0, "column": 6}}},
    ]
    race_services = _MultiAstServices({a: "bar(1)\n"}, matches)
    race_services.mutate_on_preview = (b, "foo(999)\n")
    raced = AST_GREP_REPLACE_TOOL.invoke(
        ToolCall(
            tool_name="ast_grep_replace",
            arguments={
                "pattern": "foo($X)",
                "rewrite": "bar($X)",
                "lang": "python",
                "apply": True,
                "targets": [
                    {"path": "a.py"},
                    {"path": "b.py"},
                ],
            },
        ),
        context=_ctx(tmp_path),
        services=race_services,
    )
    assert isinstance(raced, ToolFailure)
    assert raced.diagnostics is not None and raced.diagnostics.kind == "stale_edit"
    assert len(race_services.commands) == 1
    assert a.read_text(encoding="utf-8") == "foo(1)\n"


def test_multi_file_ast_replace_copy_export_preserve_warning_and_artifact(tmp_path: Path) -> None:
    from voidcode.sdk.transcript import TranscriptEntry, TranscriptTool, decode_transcript_entry, encode_transcript_entry
    from voidcode.tui.output_reuse import export_transcript_markdown, extract_copy_snippets

    a, b = tmp_path / "a.py", tmp_path / "b.py"
    a.write_text("foo(1)\n")
    b.write_text("foo(2)\n")
    services = _MultiAstServices(
        {a: "bar(1)\n", b: "bar(2)\n"},
        [
            {
                "file": "a.py",
                "text": "foo(1)",
                "replacement": "bar(1)",
                "range": {"start": {"line": 0, "column": 0}, "end": {"line": 0, "column": 6}},
            },
            {
                "file": "b.py",
                "text": "foo(2)",
                "replacement": "bar(2)",
                "range": {"start": {"line": 0, "column": 0}, "end": {"line": 0, "column": 6}},
            },
        ],
    )
    services.reported_count = 1
    services.apply_warning = "native apply warning"
    call = ToolCall(
        "ast_grep_replace",
        {"pattern": "foo($X)", "rewrite": "bar($X)", "lang": "python", "apply": True, "targets": [{"path": "a.py"}, {"path": "b.py"}]},
    )
    result = AST_GREP_REPLACE_TOOL.invoke(call, context=_ctx(tmp_path), services=services)
    assert isinstance(result, ToolSuccess) and isinstance(result.output, TextOutput)
    assert a.read_text() == "bar(1)\n" and b.read_text() == "bar(2)\n"
    reference = result.output.bounds.reference
    assert isinstance(reference, ArtifactReference)
    warning = "ast-grep reported 1 applied change(s) but preview found 2 match(es)."
    assert warning in result.output.text and reference.uri in result.output.text
    entry = TranscriptEntry(1, "r", "rev", "core", TranscriptTool(call, result, False, 1, False))
    entries = (decode_transcript_entry(encode_transcript_entry(entry)),)
    snippets = extract_copy_snippets(entries)
    markdown = export_transcript_markdown("s", entries)
    assert [s.label.split(" (")[0] for s in snippets if s.kind == "diff"] == ["a.py", "b.py"]
    (summary,) = (s.text for s in snippets if s.kind == "tool")
    for rendered in (summary, markdown):
        assert warning in rendered and "native apply warning" in rendered and reference.uri in rendered
        assert "Applied 2 AST replacement(s)" in rendered
    assert "-foo(1)" not in summary and "+bar(2)" not in summary
    assert markdown.count("-foo(1)") == 1 and markdown.count("+bar(2)") == 1
