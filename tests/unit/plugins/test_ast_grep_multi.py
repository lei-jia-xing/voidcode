"""Unit tests for multi-file staged preflight in ast_grep_replace."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path

from tests.fixtures.fake_services import FakeServices
from voidcode.plugins.ast_grep.ast_grep_tool import AstGrepReplaceTool
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import ArtifactReference, ProcessResult
from voidcode.sdk.tools import ToolCall, ToolFailure, ToolSuccess


class _MultiAstServices(FakeServices):
    def __init__(self, target_updates: dict[Path, str], preview_matches: Sequence[Mapping[str, object]]) -> None:
        self.target_updates = target_updates
        self.preview_matches = preview_matches
        self.commands: list[Sequence[str]] = []
        self.mutate_on_preview: tuple[Path, str] | None = None

    def run_process(self, argv: Sequence[str], **kwargs: object) -> ProcessResult:
        _ = kwargs
        self.commands.append(argv)
        if "-U" in argv:
            sep = argv.index("--")
            for rel in argv[sep + 1 :]:
                for path, updated in self.target_updates.items():
                    if path.name == rel or str(path).endswith(rel):
                        path.write_text(updated, encoding="utf-8")
            return ProcessResult(0, f"Applied {len(self.preview_matches)} changes\n", "", 1)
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
    res = AstGrepReplaceTool().invoke(
        ToolCall(
            tool_name="ast_grep_replace",
            arguments={
                "pattern": "foo($X)",
                "rewrite": "bar($X)",
                "lang": "python",
                "apply": True,
                "targets": [
                    {"path": "a.py", "expectedHash": _sha(a)},
                    {"path": "b.py", "expectedHash": _sha(b)},
                ],
            },
        ),
        context=_ctx(tmp_path),
        services=services,
    )
    assert isinstance(res, ToolSuccess)
    assert len(res.changes) == 2
    assert a.read_text(encoding="utf-8") == "bar(1)\n"
    assert b.read_text(encoding="utf-8") == "bar(2)\n"
    preview, apply_cmd = services.commands
    assert "--json=stream" in preview and "-U" in apply_cmd


def test_multi_file_staged_preflight_refuses_stale_target_before_any_mutation(tmp_path: Path) -> None:
    a = tmp_path / "a.py"
    b = tmp_path / "b.py"
    a.write_text("foo(1)\n", encoding="utf-8")
    b.write_text("foo(2)\n", encoding="utf-8")

    services = _MultiAstServices({a: "bar(1)\n", b: "bar(2)\n"}, [])
    stale_res = AstGrepReplaceTool().invoke(
        ToolCall(
            tool_name="ast_grep_replace",
            arguments={
                "pattern": "foo($X)",
                "rewrite": "bar($X)",
                "lang": "python",
                "apply": True,
                "targets": [
                    {"path": "a.py", "expectedHash": _sha(a)},
                    {"path": "b.py", "expectedHash": "0" * 64},
                ],
            },
        ),
        context=_ctx(tmp_path),
        services=services,
    )
    assert isinstance(stale_res, ToolFailure)
    assert stale_res.diagnostics is not None
    assert stale_res.diagnostics.kind == "stale_edit"
    assert services.commands == []
    assert a.read_text(encoding="utf-8") == "foo(1)\n"

    # Concurrent edit during preview stops before -U touches either file.
    matches = [
        {"file": "a.py", "text": "foo(1)", "replacement": "bar(1)", "range": {"start": {"line": 0, "column": 0}, "end": {"line": 0, "column": 6}}},
    ]
    race_services = _MultiAstServices({a: "bar(1)\n"}, matches)
    race_services.mutate_on_preview = (b, "foo(999)\n")
    raced = AstGrepReplaceTool().invoke(
        ToolCall(
            tool_name="ast_grep_replace",
            arguments={
                "pattern": "foo($X)",
                "rewrite": "bar($X)",
                "lang": "python",
                "apply": True,
                "targets": [
                    {"path": "a.py", "expectedHash": _sha(a)},
                    {"path": "b.py", "expectedHash": _sha(b)},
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
