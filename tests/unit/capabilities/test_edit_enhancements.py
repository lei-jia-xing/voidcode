"""Unit tests for whole-line range edits and exact replacements."""

from __future__ import annotations

import hashlib
from pathlib import Path

from tests.fixtures.fake_services import FakeServices
from voidcode.capabilities.files.edit_tool import edit as EDIT_TOOL
from voidcode.capabilities.files.range_edit import range_edit as RANGE_EDIT_TOOL
from voidcode.sdk.hooks import InvocationFinishedFact
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.tools import Change, ReadObservation, TextOutput, ToolCall, ToolFailure, ToolSuccess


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
    tool = RANGE_EDIT_TOOL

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
    assert "exclusive" in str(RANGE_EDIT_TOOL.definition.input_schema)
    assert "42: " not in (EDIT_TOOL.definition.manual or "")
    assert "line-number prefix" not in str(EDIT_TOOL.definition.input_schema)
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
    res = EDIT_TOOL.invoke(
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

    ambiguous = EDIT_TOOL.invoke(
        ToolCall(tool_name="edit", arguments={"path": "sample.py", "oldString": "alpha = 1", "newString": "alpha = 9"}),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(ambiguous, ToolFailure)
    assert ambiguous.diagnostics is not None
    assert ambiguous.diagnostics.details is not None
    assert ambiguous.diagnostics.details["match_lines"] == (1, 3)
    assert "1, 3" in ambiguous.error

    near = EDIT_TOOL.invoke(
        ToolCall(tool_name="edit", arguments={"path": "sample.py", "oldString": "\tindented = True", "newString": "\tindented = False"}),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(near, ToolFailure)
    assert near.diagnostics is not None
    assert near.diagnostics.details is not None
    assert near.diagnostics.details["near_match_lines"] == (4,)
    guidance = near.diagnostics.guidance or ""
    assert "line(s) 4" in guidance
    assert "2: beta = 2" in guidance
    assert "4:     indented = True" in guidance


def test_edit_and_write_inline_bounded_diffs_and_keep_creates_concise(tmp_path: Path) -> None:
    from voidcode.capabilities.files.mutation import MAX_OUTPUT_DIFF_BYTES, clip_diff_text
    from voidcode.capabilities.files.write_tool import write as WRITE_TOOL

    created = WRITE_TOOL.invoke(
        ToolCall(tool_name="write", arguments={"path": "note.py", "content": "a = 1\nb = 2\n"}),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(created, ToolSuccess) and isinstance(created.output, TextOutput)
    assert created.output.text.startswith("Wrote ") and "---" not in created.output.text

    overwritten = WRITE_TOOL.invoke(
        ToolCall(tool_name="write", arguments={"path": "note.py", "content": "a = 1\nb = 20\n"}),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(overwritten, ToolSuccess) and isinstance(overwritten.output, TextOutput)
    assert "-b = 2" in overwritten.output.text
    assert "+b = 20" in overwritten.output.text

    edited = EDIT_TOOL.invoke(
        ToolCall(tool_name="edit", arguments={"path": "note.py", "oldString": "b = 20", "newString": "b = 30"}),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(edited, ToolSuccess) and isinstance(edited.output, TextOutput)
    assert "-b = 20" in edited.output.text
    assert "+b = 30" in edited.output.text

    large_diff = "@@ -1 +1 @@\n+" + ("界" * 4000) + "\n"
    clipped = clip_diff_text(large_diff)
    assert clipped.endswith("\n... (diff truncated)")
    prefix = clipped.removesuffix("\n... (diff truncated)")
    assert len(prefix.encode("utf-8")) <= MAX_OUTPUT_DIFF_BYTES
    prefix.encode("utf-8").decode("utf-8")


def test_edit_and_range_edit_preserve_utf8_bom_and_eof_newline(tmp_path: Path) -> None:
    bom = b"\xef\xbb\xbf"
    no_eof = tmp_path / "bom_no_eof.txt"
    no_eof.write_bytes(bom + b"first = 1\nsecond = 2")

    res_edit = EDIT_TOOL.invoke(
        ToolCall(tool_name="edit", arguments={"path": "bom_no_eof.txt", "oldString": "first = 1", "newString": "first = 10"}),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(res_edit, ToolSuccess)
    assert no_eof.read_bytes() == bom + b"first = 10\nsecond = 2"

    res_range_line1 = RANGE_EDIT_TOOL.invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={"edits": [{"path": "bom_no_eof.txt", "startLine": 1, "endLine": 1, "newText": "first = 100"}]},
        ),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(res_range_line1, ToolSuccess)
    assert no_eof.read_bytes() == bom + b"first = 100\nsecond = 2"

    with_eof = tmp_path / "bom_with_eof.txt"
    with_eof.write_bytes(bom + b"first = 1\nsecond = 2\n")
    res_range_line2 = RANGE_EDIT_TOOL.invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={"edits": [{"path": "bom_with_eof.txt", "startLine": 2, "endLine": 2, "newText": "second = 20"}]},
        ),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(res_range_line2, ToolSuccess)
    assert with_eof.read_bytes() == bom + b"first = 1\nsecond = 20\n"


def test_grep_invalid_regex_returns_diagnostic_error(tmp_path: Path) -> None:
    from voidcode.capabilities.files.grep_tool import grep as GREP_TOOL

    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    res = GREP_TOOL.invoke(
        ToolCall(tool_name="grep", arguments={"pattern": "[unclosed", "regex": True}),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(res, ToolFailure)
    assert res.diagnostics is not None
    assert res.diagnostics.details is not None
    assert res.diagnostics.details["reason"] == "invalid_regex"


def _invocation_fact(
    seq: int,
    tool_name: str,
    *,
    status: str = "ok",
    reads: tuple[ReadObservation, ...] = (),
    changes: tuple[Change, ...] | None = (),
) -> InvocationFinishedFact:
    return InvocationFinishedFact(
        session_id="s-edit",
        run_id="r-edit",
        revision_id="rev-edit",
        logical_turn="1",
        event_sequence=seq,
        tool_name=tool_name,
        tool_call_id=f"c-{seq}",
        status="ok" if status == "ok" else "error",
        reads=reads,
        changes=changes,
    )


def test_write_stale_read_guard_blocks_external_drift_and_avoids_false_positives(tmp_path: Path) -> None:
    from voidcode.capabilities.files.write_tool import write as WRITE_TOOL

    tool = WRITE_TOOL
    target = tmp_path / "app.py"
    target.write_text("line1 = 1\nline2 = 2\n", encoding="utf-8")
    h1 = _sha256(target)

    # 1. Unread existing file overwrite is allowed.
    unread_services = _NoopServices()
    unread_res = tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "app.py", "content": "line1 = 1\nline2 = 2\n"}),
        context=_context(tmp_path),
        services=unread_services,
    )
    assert isinstance(unread_res, ToolSuccess)

    # 2. Brand-new file creation is allowed even with unrelated facts.
    new_res = tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "new.py", "content": "x = 1\n"}),
        context=_context(tmp_path),
        services=unread_services,
    )
    assert isinstance(new_res, ToolSuccess)

    # 3. External drift after read blocks overwrite visibly and preserves disk contents.
    target.write_text("line1 = 1\nline2 = 999\n", encoding="utf-8")
    h2 = _sha256(target)
    drift_services = _NoopServices()
    drift_services.facts = [
        _invocation_fact(1, "read", reads=(ReadObservation(path="app.py", content_hash=h1, lines=(1, 2), line_count=2, whole_file=True),)),
        _invocation_fact(2, "shell_exec", changes=None),
    ]
    blocked = tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "app.py", "content": "line1 = 1\nline2 = 3\n"}),
        context=_context(tmp_path),
        services=drift_services,
    )
    assert isinstance(blocked, ToolFailure)
    assert blocked.diagnostics is not None
    assert blocked.diagnostics.kind == "stale_read"
    assert blocked.diagnostics.details is not None
    assert blocked.diagnostics.details["reason"] == "stale_read"
    assert blocked.diagnostics.details["expected_hash"] == h1
    assert blocked.diagnostics.details["actual_hash"] == h2
    assert "-line2 = 999" in blocked.error
    assert "+line2 = 3" in blocked.error
    assert "Read app.py before overwriting" in (blocked.diagnostics.guidance or "")
    assert target.read_text(encoding="utf-8") == "line1 = 1\nline2 = 999\n"

    # 4. read -> edit (recording post-hash H2) -> write succeeds when disk still matches H2.
    edit_services = _NoopServices()
    edit_services.facts = [
        _invocation_fact(1, "read", reads=(ReadObservation(path="app.py", content_hash=h1, lines=(1, 2), line_count=2, whole_file=True),)),
        _invocation_fact(2, "edit", changes=(Change(path="app.py", operation="update", content_hash=h2),)),
    ]
    allowed_after_edit = tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "app.py", "content": "line1 = 1\nline2 = 1000\n"}),
        context=_context(tmp_path),
        services=edit_services,
    )
    assert isinstance(allowed_after_edit, ToolSuccess)

    # 4b. read -> edit (post-hash H2) -> external change -> write is blocked as stale_read.
    target.write_text("line1 = 1\nline2 = 2000\n", encoding="utf-8")
    blocked_after_edit = tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "app.py", "content": "line1 = 1\nline2 = 3000\n"}),
        context=_context(tmp_path),
        services=edit_services,
    )
    assert isinstance(blocked_after_edit, ToolFailure)
    assert blocked_after_edit.diagnostics is not None
    assert blocked_after_edit.diagnostics.kind == "stale_read"
    assert blocked_after_edit.diagnostics.details["expected_hash"] == h2

    # 5. read -> edit (no post-hash) -> write is NOT falsely blocked.
    target.write_text("line1 = 1\nline2 = 42\n", encoding="utf-8")
    no_hash_services = _NoopServices()
    no_hash_services.facts = [
        _invocation_fact(1, "read", reads=(ReadObservation(path="app.py", content_hash=h1, lines=(1, 2), line_count=2, whole_file=True),)),
        _invocation_fact(2, "edit", changes=(Change(path="app.py", operation="update", content_hash=None),)),
    ]
    assert isinstance(
        tool.invoke(
            ToolCall(tool_name="write", arguments={"path": "app.py", "content": "line1 = 1\nline2 = 43\n"}),
            context=_context(tmp_path),
            services=no_hash_services,
        ),
        ToolSuccess,
    )

    # 6. read -> delete -> external recreate -> write is allowed.
    delete_services = _NoopServices()
    delete_services.facts = [
        _invocation_fact(1, "read", reads=(ReadObservation(path="app.py", content_hash=h1, lines=(1, 2), line_count=2, whole_file=True),)),
        _invocation_fact(2, "lsp_apply", changes=(Change(path="app.py", operation="delete"),)),
    ]
    assert isinstance(
        tool.invoke(
            ToolCall(tool_name="write", arguments={"path": "app.py", "content": "line1 = 1\nline2 = 44\n"}),
            context=_context(tmp_path),
            services=delete_services,
        ),
        ToolSuccess,
    )

    # 7. read -> move away -> external recreate -> write is allowed.
    move_services = _NoopServices()
    move_services.facts = [
        _invocation_fact(1, "read", reads=(ReadObservation(path="app.py", content_hash=h1, lines=(1, 2), line_count=2, whole_file=True),)),
        _invocation_fact(2, "lsp_apply", changes=(Change(path="moved.py", operation="move", old_path="app.py", content_hash=h2),)),
    ]
    assert isinstance(
        tool.invoke(
            ToolCall(tool_name="write", arguments={"path": "app.py", "content": "line1 = 1\nline2 = 45\n"}),
            context=_context(tmp_path),
            services=move_services,
        ),
        ToolSuccess,
    )

    # 8. Large file (>64 KiB) drift preview uses bounded byte preview instead of full diff.
    big = tmp_path / "big.txt"
    big.write_text("header\n" + ("a" * 70_000) + "\n", encoding="utf-8")
    big_old_hash = _sha256(big)
    big.write_text("changed-header\n" + ("b" * 70_000) + "\n", encoding="utf-8")
    big_services = _NoopServices()
    big_services.facts = [
        _invocation_fact(1, "read", reads=(ReadObservation(path="big.txt", content_hash=big_old_hash, lines=(1,), line_count=2, whole_file=True),)),
    ]
    big_blocked = tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "big.txt", "content": "replacement\n"}),
        context=_context(tmp_path),
        services=big_services,
    )
    assert isinstance(big_blocked, ToolFailure)
    assert "Current on-disk content preview" in big_blocked.error
    assert "changed-header" in big_blocked.error


def test_glob_and_grep_honest_truncation_notices_at_max_limit(tmp_path: Path) -> None:
    from voidcode.capabilities.files.glob_tool import _finish_filesystem_glob
    from voidcode.capabilities.files.glob_tool import glob as GLOB_TOOL
    from voidcode.capabilities.files.paths import MAX_RESULT_LIMIT

    (tmp_path / "a.txt").write_text("1\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("2\n", encoding="utf-8")

    # Glob offset error suppresses "increase limit" when already at MAX_RESULT_LIMIT.
    at_max = GLOB_TOOL.invoke(
        ToolCall(tool_name="glob", arguments={"pattern": "*.txt", "offset": 2, "limit": MAX_RESULT_LIMIT}),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(at_max, ToolFailure)
    assert at_max.diagnostics is not None
    assert "increase limit" not in (at_max.diagnostics.guidance or "")
    assert "already at maximum limit" in (at_max.diagnostics.guidance or "")

    below_max = GLOB_TOOL.invoke(
        ToolCall(tool_name="glob", arguments={"pattern": "*.txt", "offset": 2, "limit": 1}),
        context=_context(tmp_path),
        services=_NoopServices(),
    )
    assert isinstance(below_max, ToolFailure)
    assert below_max.diagnostics is not None
    assert "increase limit" in (below_max.diagnostics.guidance or "")

    # Glob truncation message reflects cap honesty at MAX_RESULT_LIMIT.
    max_glob = _finish_filesystem_glob(
        pattern_value="*.txt",
        path_display=".",
        relative_matches=["a.txt"],
        truncated=True,
        search_error=None,
        limit=MAX_RESULT_LIMIT,
    )
    assert isinstance(max_glob, ToolSuccess) and isinstance(max_glob.output, TextOutput)
    assert "increase limit" not in max_glob.output.text
    assert f"maximum limit={MAX_RESULT_LIMIT}" in max_glob.output.text

    # Grep truncation message notes MAX_RESULT_LIMIT when capped.
    from voidcode.capabilities.files.grep_tool import GrepArgs, GrepResultMatch, _success

    max_grep = _success(
        GrepArgs(pattern="x", limit=MAX_RESULT_LIMIT),
        path_display=".",
        matches=[GrepResultMatch("a.txt", 1, "x", (1,), (), ())],
        truncated=True,
        next_offset=MAX_RESULT_LIMIT + 1,
    )
    assert isinstance(max_grep.output, TextOutput)
    assert f"maximum limit={MAX_RESULT_LIMIT}" in max_grep.output.text
    assert "increase limit" not in max_grep.output.text
    assert "raise limit" not in max_grep.output.text
