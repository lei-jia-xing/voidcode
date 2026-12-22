"""Unit tests for whole-line range edits and exact replacements."""

from __future__ import annotations

import hashlib
from pathlib import Path

from tests.fixtures.fake_services import FakeServices
from voidcode.capabilities.files.edit_tool import EditTool
from voidcode.capabilities.files.range_edit import RangeEditTool
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.tools import TextOutput, ToolCall, ToolFailure, ToolSuccess


class _NoopServices(FakeServices):
    pass


def _context(workspace: Path) -> ToolContext:
    return ToolContext(
        workspace=workspace,
        session_id="s-edit",
        run_id="r-edit",
        invocation_id="i-edit",
        revision_id="rev-edit",
        actor="model",
    )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_range_edit_whole_line_interval_replaces_lines_and_preserves_crlf(tmp_path: Path) -> None:
    target = tmp_path / "sample.py"
    target.write_bytes(b"first = 1\r\nsecond = 2\r\nthird = 3\r\n")
    tool = RangeEditTool()

    result = tool.invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "sample.py",
                        "startLine": 2,
                        "endLine": 2,
                        "newText": "second = 200",
                        "expectedHash": _sha256(target),
                    }
                ],
            },
        ),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(result, ToolSuccess)
    assert isinstance(result.output, TextOutput)
    assert "-second = 2" in result.output.text
    assert "+second = 200" in result.output.text
    assert "exclusive" in str(RangeEditTool.definition.input_schema)
    assert "42: " not in (EditTool.definition.manual or "")
    assert "line-number prefix" not in str(EditTool.definition.input_schema)
    assert target.read_bytes() == b"first = 1\r\nsecond = 200\r\nthird = 3\r\n"

    bad = tool.invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "sample.py",
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "newText": "x",
                        "expectedHash": _sha256(target),
                    }
                ],
            },
        ),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(bad, ToolFailure)


def test_edit_preserves_an_in_progress_change_and_reports_its_actual_hash(tmp_path: Path) -> None:
    target = tmp_path / "broken.py"
    target.write_text("def ok():\n    pass\n", encoding="utf-8")
    broken_source = "def ok(:\n    pass\n"
    res = EditTool().invoke(
        ToolCall(
            tool_name="edit",
            arguments={
                "path": "broken.py",
                "oldString": "def ok():",
                "newString": "def ok(:",
            },
        ),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(res, ToolSuccess)
    assert target.read_text(encoding="utf-8") == broken_source
    output = res.output
    assert isinstance(output, TextOutput)
    assert _sha256(target) in output.text
    assert res.body is not None
    assert res.body.as_payload()["content_hash"] == _sha256(target)
    assert "warnings" not in res.body.as_payload()


def test_edit_reports_match_lines_and_near_match_guidance(tmp_path: Path) -> None:
    target = tmp_path / "sample.py"
    target.write_text("alpha = 1\nbeta = 2\nalpha = 1\n    indented = True\n", encoding="utf-8")

    ambiguous = EditTool().invoke(
        ToolCall(tool_name="edit", arguments={"path": "sample.py", "oldString": "alpha = 1", "newString": "alpha = 9"}),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(ambiguous, ToolFailure)
    assert ambiguous.diagnostics is not None
    assert ambiguous.diagnostics.details is not None
    assert ambiguous.diagnostics.details["match_lines"] == (1, 3)
    assert "1, 3" in ambiguous.error

    near = EditTool().invoke(
        ToolCall(tool_name="edit", arguments={"path": "sample.py", "oldString": "\tindented = True", "newString": "\tindented = False"}),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(near, ToolFailure)
    assert near.diagnostics is not None
    assert near.diagnostics.details is not None
    assert near.diagnostics.details["near_match_lines"] == (4,)
    assert "line(s) 4" in (near.diagnostics.guidance or "")


def test_grep_invalid_regex_returns_diagnostic_error(tmp_path: Path) -> None:
    from voidcode.capabilities.files.grep_tool import GrepTool

    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    res = GrepTool().invoke(
        ToolCall(tool_name="grep", arguments={"pattern": "[unclosed", "regex": True}),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(res, ToolFailure)
    assert res.diagnostics is not None
    assert res.diagnostics.details is not None
    assert res.diagnostics.details["reason"] == "invalid_regex"
