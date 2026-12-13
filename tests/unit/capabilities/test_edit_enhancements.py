"""Unit tests for whole-line range edits and optional tree-sitter warnings."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.fixtures.fake_services import FakeServices
from voidcode.capabilities.files import syntax_check
from voidcode.capabilities.files.edit_tool import EditTool
from voidcode.capabilities.files.range_edit import RangeEditTool
from voidcode.capabilities.files.syntax_check import tree_sitter_warnings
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


def test_tree_sitter_parse_warning_warns_without_blocking_or_rewriting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @dataclass(frozen=True)
    class _Point:
        row: int
        column: int

    @dataclass(frozen=True)
    class _Node:
        type: str
        has_error: bool
        is_error: bool
        is_missing: bool
        start_point: _Point
        children: tuple[_Node, ...] = ()

    class _Tree:
        def __init__(self, root: _Node) -> None:
            self.root_node = root

    class _Parser:
        def parse(self, source: bytes) -> _Tree:
            _ = source
            bad_leaf = _Node("ERROR", True, True, False, _Point(0, 8), ())
            root = _Node("module", True, False, False, _Point(0, 0), (bad_leaf,))
            return _Tree(root)

    monkeypatch.setattr(syntax_check, "_load_parser", lambda lang: _Parser() if lang == "python" else None)

    warnings = tree_sitter_warnings("broken.py", "def bad(:\n    pass\n")
    assert len(warnings) == 1
    assert "broken.py:1:9" in warnings[0]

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
                "expectedHash": _sha256(target),
            },
        ),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(res, ToolSuccess)
    # Warn-only, NEVER auto-rewrites broken syntax:
    assert target.read_text(encoding="utf-8") == broken_source
    output = res.output
    assert isinstance(output, TextOutput)
    assert "Warning: syntax warning (python)" in output.text
    assert res.body is not None
    assert "warnings" in res.body.as_payload()
