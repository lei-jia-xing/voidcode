"""Tests for multi-arm edit benchmark harness (`range_edit_numbered`, `snapshot_tag`, `apply_patch`)."""

from __future__ import annotations

import hashlib
from pathlib import Path

from evals import EvalLedger, run_edit_oracle_bench
from evals.__main__ import main as evals_main
from evals._edit_arms import apply_patch_tool, tag_edit_tool, tagged_read_tool
from evals.edit_bench import ALL_EDIT_ARMS
from tests.fixtures.fake_services import FakeServices
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.tools import TextOutput, ToolCall, ToolFailure, ToolSuccess


def _context(workspace: Path) -> ToolContext:
    return ToolContext(
        workspace=workspace,
        session_id="s-eval-arms",
        run_id="r-eval-arms",
        invocation_id="i-eval-arms",
        revision_id="rev-eval-arms",
        actor="model",
    )


def _tag(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:4].upper()


def test_new_oracle_arms_pass_all_six_categories(tmp_path: Path) -> None:
    with EvalLedger(tmp_path / "arms.db") as ledger:
        for arm in ("range_edit_numbered", "snapshot_tag", "apply_patch"):
            summary = run_edit_oracle_bench(ledger, arm=arm, seed=42, count_per_category=1)
            assert summary.arm == f"oracle-{arm}"
            assert summary.total_runs == 6
            assert summary.passed_runs == 6
            assert summary.avg_score == 1.0


def test_cli_arm_all_runs_all_five_arms_offline(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "cli-all.db"
    code = evals_main(["edit", "--offline", "--arm", "all", "--db", str(db_path)])
    assert code == 0
    out = capsys.readouterr().out
    for arm in ALL_EDIT_ARMS:
        assert f"oracle-{arm}" in out
    with EvalLedger(db_path) as ledger:
        summaries = ledger.list_summaries()
        assert len(summaries) == 5
        assert all(s.total_runs == 6 and s.passed_runs == 6 for s in summaries)


def test_snapshot_tag_rejects_stale_tag_and_leaves_file_untouched(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    original = b"a = 1\nb = 2\n"
    target.write_bytes(original)
    wrong_tag = "0000" if _tag(original) != "0000" else "FFFF"

    result = tag_edit_tool.invoke(
        ToolCall(tool_name="tag_edit", arguments={"input": f"[app.py#{wrong_tag}]\nPUT 1.=1:\n+a = 99\n"}),
        context=_context(tmp_path),
        services=FakeServices(),
    )

    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None
    assert result.diagnostics.kind == "stale_edit"
    assert result.diagnostics.details is not None
    assert result.diagnostics.details["reason"] == "snapshot_tag_mismatch"
    assert _tag(original) in result.error
    assert wrong_tag in result.error
    assert target.read_bytes() == original


def test_snapshot_tag_trailing_whitespace_tolerance_and_preservation(tmp_path: Path) -> None:
    target = tmp_path / "ws.ts"
    original = b"export const A = 'old';   \nexport const B = 1;\n"
    target.write_bytes(original)
    tag = _tag(original)

    read_res = tagged_read_tool.invoke(
        ToolCall(tool_name="tagged_read", arguments={"path": "ws.ts"}),
        context=_context(tmp_path),
        services=FakeServices(),
    )
    assert isinstance(read_res, ToolSuccess)
    assert isinstance(read_res.output, TextOutput)
    assert read_res.output.text.startswith(f"[ws.ts#{tag}]\n1: export const A = 'old';   \n2: export const B = 1;")

    # Trailing spaces/tabs on header and directive lines are tolerated; `+...   ` preserves trailing spaces on content.
    edit_input = f"[ws.ts#{tag.lower()}]   \t\nPUT 1.=1:  \n+export const A = 'new';  \nPUT 2.=2:\t\n+export const B = 2;\n"
    edit_res = tag_edit_tool.invoke(
        ToolCall(tool_name="tag_edit", arguments={"input": edit_input}),
        context=_context(tmp_path),
        services=FakeServices(),
    )
    assert isinstance(edit_res, ToolSuccess)
    assert isinstance(edit_res.output, TextOutput)
    assert "--- ws.ts" in edit_res.output.text
    assert target.read_bytes() == b"export const A = 'new';  \nexport const B = 2;\n"


def test_snapshot_tag_preserves_crlf_and_bom_and_supports_insert_cut(tmp_path: Path) -> None:
    target = tmp_path / "bom.py"
    original = "\ufeffline1\r\nline2\r\nline3\r\n".encode("utf-8")
    target.write_bytes(original)
    tag = _tag(original)

    read_res = tagged_read_tool.invoke(
        ToolCall(tool_name="tagged_read", arguments={"path": "bom.py"}),
        context=_context(tmp_path),
        services=FakeServices(),
    )
    assert isinstance(read_res, ToolSuccess)
    assert isinstance(read_res.output, TextOutput)
    assert read_res.output.text == f"[bom.py#{tag}]\n1: line1\n2: line2\n3: line3"

    edit_input = f"[bom.py#{tag}]\nPUT <1:\n+header\nCUT 2.=2\nPUT >3:\n+footer\n"
    edit_res = tag_edit_tool.invoke(
        ToolCall(tool_name="tag_edit", arguments={"input": edit_input}),
        context=_context(tmp_path),
        services=FakeServices(),
    )
    assert isinstance(edit_res, ToolSuccess)
    assert target.read_bytes() == "\ufeffheader\r\nline1\r\nline3\r\nfooter\r\n".encode("utf-8")


def test_snapshot_tag_atomic_preflight_across_multiple_files(tmp_path: Path) -> None:
    f1 = tmp_path / "one.py"
    f2 = tmp_path / "two.py"
    b1 = b"x = 1\n"
    b2 = b"y = 2\n"
    f1.write_bytes(b1)
    f2.write_bytes(b2)
    bad_tag = "DEAD" if _tag(b2) != "DEAD" else "BEEF"

    res = tag_edit_tool.invoke(
        ToolCall(
            tool_name="tag_edit",
            arguments={"input": f"[one.py#{_tag(b1)}]\nPUT 1.=1:\n+x = 10\n[two.py#{bad_tag}]\nPUT 1.=1:\n+y = 20\n"},
        ),
        context=_context(tmp_path),
        services=FakeServices(),
    )
    assert isinstance(res, ToolFailure)
    assert f1.read_bytes() == b1
    assert f2.read_bytes() == b2


def test_apply_patch_schema_uses_single_string_param() -> None:
    schema = json_wire_object(apply_patch_tool.definition.input_schema)
    assert schema["required"] == ["patch"]
    assert schema["properties"]["patch"]["type"] == "string"


def test_apply_patch_multi_hunk_preflight_failure_leaves_file_untouched_and_shows_context_hint(tmp_path: Path) -> None:
    target = tmp_path / "cfg.py"
    original = b"LINE_1 = 1\nLINE_2 = 2\nLINE_3 = 3\nLINE_4 = 4\nLINE_5 = 5\nLINE_6 = 6\nLINE_7 = 7\nLINE_8 = 8\n"
    target.write_bytes(original)

    patch = (
        "*** Begin Patch\n"
        "*** Update File: cfg.py\n"
        "@@\n"
        "-LINE_1 = 1\n"
        "+LINE_1 = 10\n"
        "@@\n"
        " LINE_4 = 4\n"
        "-LINE_5 = 999\n"
        "+LINE_5 = 50\n"
        " LINE_6 = 6\n"
        "*** End Patch\n"
    )
    res = apply_patch_tool.invoke(
        ToolCall(tool_name="apply_patch", arguments={"patch": patch}),
        context=_context(tmp_path),
        services=FakeServices(),
    )

    assert isinstance(res, ToolFailure)
    assert res.diagnostics is not None
    assert res.diagnostics.details is not None
    assert res.diagnostics.details["reason"] == "context_mismatch"
    assert "hunk #2" in res.error
    # Shows ±2 lines around the nearest window (lines 2..8).
    assert "2: LINE_2 = 2" in res.error
    assert "5: LINE_5 = 5" in res.error
    assert "8: LINE_8 = 8" in res.error
    assert target.read_bytes() == original


def test_apply_patch_multi_file_atomic_failure_and_ambiguous_rejection(tmp_path: Path) -> None:
    f1 = tmp_path / "a.py"
    f2 = tmp_path / "b.py"
    b1 = b"A = 1\n"
    b2 = b"def f():\n    return 1\n\ndef g():\n    return 1\n"
    f1.write_bytes(b1)
    f2.write_bytes(b2)

    patch = "*** Begin Patch\n*** Update File: a.py\n@@\n-A = 1\n+A = 2\n*** Update File: b.py\n@@\n-    return 1\n+    return 2\n*** End Patch\n"
    res = apply_patch_tool.invoke(
        ToolCall(tool_name="apply_patch", arguments={"patch": patch}),
        context=_context(tmp_path),
        services=FakeServices(),
    )
    assert isinstance(res, ToolFailure)
    assert res.diagnostics is not None
    assert res.diagnostics.details is not None
    assert res.diagnostics.details["reason"] == "ambiguous_hunk_context"
    assert f1.read_bytes() == b1
    assert f2.read_bytes() == b2


def test_apply_patch_preserves_crlf_and_bom_and_returns_diff(tmp_path: Path) -> None:
    target = tmp_path / "win.ts"
    original = "\ufeffconst A = 1;\r\nconst B = 2;\r\n".encode("utf-8")
    target.write_bytes(original)

    patch = "*** Begin Patch\n*** Update File: win.ts\n@@\n const A = 1;\n-const B = 2;\n+const B = 42;\n*** End Patch\n"
    res = apply_patch_tool.invoke(
        ToolCall(tool_name="apply_patch", arguments={"patch": patch}),
        context=_context(tmp_path),
        services=FakeServices(),
    )
    assert isinstance(res, ToolSuccess)
    assert isinstance(res.output, TextOutput)
    assert "--- win.ts" in res.output.text
    assert target.read_bytes() == "\ufeffconst A = 1;\r\nconst B = 42;\r\n".encode("utf-8")
