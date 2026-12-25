"""Modern borderless classic preset, optional transparent vs tinted surfaces, and minimalist tool rendering."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from rich import box as rich_box
from rich.color import ColorSystem
from rich.text import Text

from tests.fixtures.tui_stubs import StubClient as _BaseStubClient
from voidcode.config import parse_config
from voidcode.plugins.files import create_plugin as create_files_plugin
from voidcode.sdk import ui
from voidcode.sdk._client_common import (
    HealthModel,
    HealthStatus,
)
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import ArtifactReference
from voidcode.sdk.tools import ToolCall, ToolFailure, ToolSuccess
from voidcode.sdk.views import DiffViewData, MarkdownViewData
from voidcode.tui.chrome import resolve_chrome
from voidcode.tui.statusline import StatuslineSnapshot, render_statusline_row
from voidcode.tui.styles import Styles
from voidcode.tui.themes import resolve_theme
from voidcode.tui.ui_layout import render_ui_node
from voidcode.tui.view_overlays import frame_overlay_panel
from voidcode.tui.view_renderers import (
    render_diff,
    render_markdown,
    render_tool_call,
    render_tool_result,
    render_user_message,
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(rows: list[str] | str) -> str:
    joined = rows if isinstance(rows, str) else "\n".join(rows)
    return _ANSI_RE.sub("", joined)


def _has_bg_sgr(rows: list[str] | str) -> bool:
    joined = rows if isinstance(rows, str) else "\n".join(rows)
    text = Text.from_ansi(joined)
    return any(span.style is not None and not isinstance(span.style, str) and span.style.bgcolor is not None for span in text.spans)


class _StubClient(_BaseStubClient):
    def __init__(self) -> None:
        super().__init__()

    def health(self) -> HealthStatus:
        # Undriven: the old stub had no health(), so refresh_health swallowed the
        # resulting failure; fixture health() returning None would crash _handle_health.
        raise NotImplementedError("health refresh is not driven by this stub")


class _StubServices:
    def spill_artifact(self, data: bytes | str, *, media_type: str = "text/plain; charset=utf-8") -> ArtifactReference:
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        return ArtifactReference(sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw), media_type=media_type)

    def spill_artifact_stream(self, chunks: Any, *, media_type: str = "application/octet-stream") -> ArtifactReference:
        return self.spill_artifact(b"".join(chunks), media_type=media_type)


def _services() -> Any:
    return _StubServices()


def _ctx(workspace: Path) -> ToolContext:
    return ToolContext(
        workspace=workspace,
        session_id="s-tui",
        run_id="r-1",
        invocation_id="inv-1",
        revision_id="rev-1",
        actor="model",
    )


def test_classic_preset_is_borderless_rail_by_default() -> None:
    cfg = parse_config({})
    assert cfg.tui.style == "classic"
    assert cfg.tui.border == "rail"
    assert cfg.tui.surfaces == "transparent"

    chrome = resolve_chrome(cfg.tui)
    assert chrome.border == "rail"
    assert chrome.composer_style == "rail"
    assert chrome.gutter == "prompt"
    assert chrome.panel_box == "borderless"
    assert chrome.rich_box is None

    # Explicit boxed preset retains traditional rounded boxes.
    boxed = resolve_chrome(parse_config({"tui": {"style": "boxed"}}).tui)
    assert boxed.panel_box == "rounded"
    assert boxed.rich_box is rich_box.ROUNDED


def test_transparent_surfaces_avoid_bg_blocks_while_tinted_opts_in() -> None:
    transparent_theme = resolve_theme("tokyonight", themes_dir=Path("/nonexistent"), surfaces="transparent")
    tinted_theme = resolve_theme("tokyonight", themes_dir=Path("/nonexistent"), surfaces="tinted")
    transparent = Styles(ColorSystem.TRUECOLOR, theme=transparent_theme, surfaces="transparent")
    tinted = Styles(ColorSystem.TRUECOLOR, theme=tinted_theme, surfaces="tinted")

    snap_cfg = resolve_chrome(parse_config({"tui": {"theme": "tokyonight"}}).tui)
    health = HealthStatus(
        status="ok",
        stage="serving",
        pid=1,
        workspace="/srv/project",
        revision_id="rev-1",
        launch_protocol=1,
        core_version="test",
        generation=1,
        active_upgrade=None,
        model=HealthModel(
            raw="openai/gpt-5",
            provider="openai",
            model="gpt-5",
            reasoning_effort="high",
            reasoning_levels=("low", "high"),
            context_window=200000,
        ),
    )
    status_snap = StatuslineSnapshot(
        chrome=snap_cfg,
        upgrade=health,
        client=_StubClient(),
        session_id="s-1",
        show_session=False,
        catalog_revision="rev-1",
        latest_input_tokens=5000,
        cumulative_input_tokens=5000,
        cumulative_output_tokens=1000,
        run_active=False,
        gate_open=False,
        shell_input=False,
        live_views=(),
        custom_configured=False,
    )

    assert not _has_bg_sgr(render_statusline_row(status_snap, width=100, styles=transparent))
    assert _has_bg_sgr(render_statusline_row(status_snap, width=100, styles=tinted))

    assert not _has_bg_sgr(render_user_message("hello", 60, transparent))
    assert _has_bg_sgr(render_user_message("hello", 60, tinted))

    assert not _has_bg_sgr(frame_overlay_panel(Text("body"), title="Panel", width=40, styles=transparent, panel_box=None))
    assert _has_bg_sgr(frame_overlay_panel(Text("body"), title="Panel", width=40, styles=tinted, panel_box=None))

    diff_data = DiffViewData(before="a = 1\n", after="a = 2\n", path="a.py")
    assert not _has_bg_sgr(render_diff(diff_data, 60, transparent))
    assert _has_bg_sgr(render_diff(diff_data, 60, tinted))

    code_md = MarkdownViewData(content="```python\nx = 1\n```")
    assert not _has_bg_sgr(render_markdown(code_md, 60, transparent))
    assert _has_bg_sgr(render_markdown(code_md, 60, tinted))

    # surfaces = "outputs" keeps statusline/user/overlays transparent while shading diffs and code blocks.
    outputs_theme = resolve_theme("tokyonight", themes_dir=Path("/nonexistent"), surfaces="outputs")
    outputs_only = Styles(ColorSystem.TRUECOLOR, theme=outputs_theme, surfaces="outputs")
    assert not _has_bg_sgr(render_statusline_row(status_snap, width=100, styles=outputs_only))
    assert not _has_bg_sgr(render_user_message("hello", 60, outputs_only))
    assert not _has_bg_sgr(frame_overlay_panel(Text("body"), title="Panel", width=40, styles=outputs_only, panel_box=None))
    assert _has_bg_sgr(render_diff(diff_data, 60, outputs_only))
    assert _has_bg_sgr(render_markdown(code_md, 60, outputs_only))


def test_borderless_overlays_and_panels_have_no_box_borders_and_left_aligned_h1() -> None:
    styles = Styles(ColorSystem.STANDARD)
    overlay_rows = frame_overlay_panel(Text("item 1\nitem 2"), title="Options", width=40, styles=styles, panel_box=None)
    overlay_text = _plain(overlay_rows)
    assert not any(ch in overlay_text for ch in "╭╮╰╯┌┐└┘")
    assert "▎ Options" in _plain(overlay_rows[0])

    panel_node = ui.panel(ui.text("hello"), title="Section", subtitle="meta")
    panel_rows = render_ui_node(panel_node, 40, styles, panel_box=None)
    panel_text = _plain(panel_rows)
    assert not any(ch in panel_text for ch in "╭╮╰╯┌┐└┘")
    assert "Section" in panel_rows[0]

    md_rows = render_markdown(MarkdownViewData(content="# Title\n\nBody"), 50, styles)
    assert _plain(md_rows[0]).startswith("Title")


def test_read_tool_has_zero_tui_result_rows_on_success_and_visible_errors(tmp_path: Path) -> None:
    plugin = create_files_plugin({})
    tools: dict[str, Any] = {tool.definition.name: tool for tool in plugin.tools}
    services = _services()

    sample = tmp_path / "sample.py"
    sample.write_text("alpha = 1\nbeta = 2\n", encoding="utf-8")

    read_res = tools["read"].invoke(ToolCall(tool_name="read", arguments={"path": "sample.py"}), context=_ctx(tmp_path), services=services)
    assert isinstance(read_res, ToolSuccess)
    assert "alpha = 1" in read_res.output.text
    assert render_tool_result(read_res, 80, Styles(None)) == ["2 lines"]

    partial_res = tools["read"].invoke(
        ToolCall(tool_name="read", arguments={"path": "sample.py", "offset": 2, "limit": 1}),
        context=_ctx(tmp_path),
        services=services,
    )
    assert isinstance(partial_res, ToolSuccess)
    assert render_tool_result(partial_res, 80, Styles(None)) == ["line 2 of 2"]

    blob = tmp_path / "data.bin"
    blob.write_bytes(b"\x00\x01\x02\x03")
    bin_res = tools["read"].invoke(ToolCall(tool_name="read", arguments={"path": "data.bin"}), context=_ctx(tmp_path), services=services)
    assert isinstance(bin_res, ToolSuccess)
    assert render_tool_result(bin_res, 80, Styles(None)) == []

    fail_res = tools["read"].invoke(ToolCall(tool_name="read", arguments={"path": "missing.py"}), context=_ctx(tmp_path), services=services)
    assert isinstance(fail_res, ToolFailure)
    assert any("missing.py" in row for row in render_tool_result(fail_res, 80, Styles(None)))


def test_minimalist_tool_call_and_search_edit_presentations(tmp_path: Path) -> None:
    plugin = create_files_plugin({})
    tools: dict[str, Any] = {tool.definition.name: tool for tool in plugin.tools}
    services = _services()

    (tmp_path / "a.py").write_text("hello = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("hello = 2\n", encoding="utf-8")

    call_rows = render_tool_call("read", {"path": "a.py", "offset": 1, "limit": 50}, 80, Styles(None))
    assert len(call_rows) == 1
    assert "path=a.py" in call_rows[0] and "limit=50" in call_rows[0]
    assert "{" not in call_rows[0]

    glob_res = tools["glob"].invoke(ToolCall(tool_name="glob", arguments={"pattern": "*.py"}), context=_ctx(tmp_path), services=services)
    assert isinstance(glob_res, ToolSuccess)
    assert "a.py" in glob_res.output.text and "b.py" in glob_res.output.text
    assert render_tool_result(glob_res, 80, Styles(None)) == ["2 match(es)"]

    grep_res = tools["grep"].invoke(ToolCall(tool_name="grep", arguments={"pattern": "hello"}), context=_ctx(tmp_path), services=services)
    assert isinstance(grep_res, ToolSuccess)
    assert "hello = 1" in grep_res.output.text
    assert render_tool_result(grep_res, 80, Styles(None)) == ["2 match(es) in 2 file(s)"]

    read_res = tools["read"].invoke(ToolCall(tool_name="read", arguments={"path": "a.py"}), context=_ctx(tmp_path), services=services)
    content_hash = read_res.body.content_hash  # type: ignore[union-attr]
    edit_res = tools["edit"].invoke(
        ToolCall(
            tool_name="edit",
            arguments={"path": "a.py", "oldString": "hello = 1", "newString": "hello = 9"},
        ),
        context=_ctx(tmp_path),
        services=services,
    )
    assert isinstance(edit_res, ToolSuccess)
    assert "SHA-256" in edit_res.output.text
    edit_call_rows = render_tool_call(
        "range_edit",
        {"path": "a.py", "expectedHash": content_hash},
        90,
        Styles(ColorSystem.STANDARD),
    )
    assert len(edit_call_rows) == 1
    assert content_hash[:8] + "…" in _plain(edit_call_rows[0])
    assert content_hash not in _plain(edit_call_rows[0])

    edit_tui = _plain(render_tool_result(edit_res, 80, Styles(ColorSystem.STANDARD)))
    assert "▎ Diff: a.py (+1 -1)" in edit_tui
    assert "--- a.py" not in edit_tui and "+++ a.py" not in edit_tui
    assert "SHA-256" not in edit_tui
    assert "Edit applied successfully" not in edit_tui

    edit_header = _plain(
        render_tool_call(
            "edit",
            {"path": "a.py", "oldString": "hello = 1", "newString": "hello = 9", "replaceAll": True},
            90,
            Styles(ColorSystem.STANDARD),
        )
    )
    assert "path=a.py" in edit_header
    assert "replaceAll=true" in edit_header
    assert "oldString" not in edit_header and "newString" not in edit_header

    range_header = _plain(
        render_tool_call(
            "range_edit",
            {"path": "a.py", "expectedHash": content_hash, "edits": [{"startLine": 1, "endLine": 1, "newText": "x"}]},
            90,
            Styles(ColorSystem.STANDARD),
        )
    )
    assert "path=a.py" in range_header and content_hash[:8] + "…" in range_header
    assert "edits=" not in range_header

    from voidcode.sdk.tools import TOOL_OUTPUT_BYTES, OutputBounds, TextOutput

    small_envelope = ArtifactReference("e" * 64, 240, "application/vnd.voidcode.tool-result+json")
    assert render_tool_result(
        ToolSuccess("glob", TextOutput("app.py", presentation="1 match(es)"), result_reference=small_envelope),
        80,
        Styles(None),
    ) == ["1 match(es)"]
    truncated_rows = render_tool_result(
        ToolSuccess(
            "glob",
            TextOutput("app.py", presentation="1 match(es) (truncated)", bounds=OutputBounds(truncated=True)),
            result_reference=small_envelope,
        ),
        80,
        Styles(None),
    )
    assert "Artifacts: Ctrl+O" in truncated_rows
    spilled_envelope = ArtifactReference("f" * 64, TOOL_OUTPUT_BYTES + 1, "application/vnd.voidcode.tool-result+json")
    spilled_rows = render_tool_result(
        ToolSuccess("glob", TextOutput("app.py", presentation="1 match(es)"), result_reference=spilled_envelope),
        80,
        Styles(None),
    )
    assert "Artifacts: Ctrl+O" in spilled_rows


def test_execution_cards_and_consecutive_read_grouping_rhythm() -> None:
    from tests.fixtures.tui_stubs import StubTerminal
    from voidcode.capabilities.exec.shell_exec import ShellExecResultBody, build_shell_exec_display
    from voidcode.core.events import EventType
    from voidcode.plugins.eval import build_eval_display
    from voidcode.sdk._client_common import StreamEvent
    from voidcode.sdk.tools import EmptyOutput, OpaqueToolBody, OutputBounds, TextOutput
    from voidcode.sdk.transcript import TranscriptEntry, TranscriptTool
    from voidcode.tui.stream_handlers import handle_stream_event
    from voidcode.tui.terminal_app import CoreTuiApp

    styles = Styles(ColorSystem.STANDARD)
    stdout_ref = ArtifactReference(hashlib.sha256(b"hello\n").hexdigest(), 6, "text/plain; charset=utf-8")
    empty_ref = ArtifactReference(hashlib.sha256(b"").hexdigest(), 0, "text/plain; charset=utf-8")

    # 1) shell_exec renders crisp declarative exit badge + duration + byte size instead of raw artifact URIs
    shell_ok_body = ShellExecResultBody(
        command="echo hello",
        exit_code=0,
        stdout=stdout_ref,
        stderr=empty_ref,
        timeout=120,
        duration_ms=42,
    )
    shell_ok = ToolSuccess(
        "shell_exec",
        EmptyOutput(
            presentation=f"Captured raw stdout: {stdout_ref.uri}; stderr: {empty_ref.uri}.",
            bounds=OutputBounds(reference=stdout_ref),
        ),
        body=shell_ok_body,
        display=build_shell_exec_display(shell_ok_body),
    )
    ok_rows = _plain(render_tool_result(shell_ok, 90, styles))
    assert "▎ exit 0 · 42ms · stdout 6 B" in ok_rows
    assert "Captured raw stdout" not in ok_rows
    assert "Artifacts: Ctrl+O" in ok_rows

    shell_fail_body = ShellExecResultBody(
        command="exit 7",
        exit_code=7,
        stdout=empty_ref,
        stderr=stdout_ref,
        timeout=120,
        duration_ms=1500,
    )
    shell_fail = ToolFailure(
        "shell_exec",
        error="Command exited with code 7",
        output=EmptyOutput(presentation=f"Captured raw stdout: {empty_ref.uri}; stderr: {stdout_ref.uri}."),
        body=shell_fail_body,
        display=build_shell_exec_display(shell_fail_body),
    )
    fail_rows = _plain(render_tool_result(shell_fail, 90, styles))
    assert "▎ exit 7 · 1.5s · stderr 6 B" in fail_rows
    assert "Error: Command exited with code 7" in fail_rows

    # Backgrounded shell handoff preserves full proc:// instructions.
    shell_bg = ToolSuccess(
        "shell_exec",
        EmptyOutput(presentation="shell_exec moved running command to background proc://proc-1."),
        body=ShellExecResultBody(
            command="sleep 10",
            exit_code=None,
            stdout=empty_ref,
            stderr=empty_ref,
            timeout=1,
            backgrounded=True,
            process_id="proc-1",
            resource_uri="proc://proc-1",
            background_reason="timeout",
            duration_ms=1000,
        ),
    )
    bg_rows = _plain(render_tool_result(shell_bg, 90, styles))
    assert "proc://proc-1" in bg_rows

    # 2) eval renders declarative namespace/tool/duration badge + rail-guided output lines
    eval_res = ToolSuccess(
        "eval",
        TextOutput("42\ndone"),
        body=OpaqueToolBody(
            {
                "namespace_key": "scratch",
                "tool_calls": 2,
                "volatile_names": [],
                "duration_ms": 85,
                "status": "ok",
            }
        ),
        display=build_eval_display(
            namespace_key="scratch",
            tool_calls=2,
            duration_ms=85,
            success=True,
            preview_text="42\ndone",
        ),
    )
    eval_rows = _plain(render_tool_result(eval_res, 90, styles))
    assert "▎ ns=scratch · 2 tools · 85ms · ok" in eval_rows
    assert "│ 42" in eval_rows and "│ done" in eval_rows

    # 3) Consecutive quiet `read` entries stay tightly grouped, separated by 1 blank row from cards.
    app = CoreTuiApp(_StubClient(), session_id="s1", terminal=StubTerminal())
    rows: list[str] = []

    def _emit_tool(seq: int, name: str, args: dict[str, object], result: ToolSuccess[Any]) -> None:
        ev = StreamEvent(
            session_id="s1",
            sequence=seq,
            type=EventType.TOOL_COMPLETED.value,
            run_id="r1",
            revision_id="rev-1",
            source="tool",
            actor="model",
            payload={"invocation_id": f"inv-{seq}", "call": {"tool_name": name, "arguments": args}},
            transcript=TranscriptEntry(
                sequence=seq,
                run_id="r1",
                revision_id="rev-1",
                source="tool",
                content=TranscriptTool(ToolCall(name, args, f"c-{seq}"), result, interrupted=False, batch_sequence=seq, deferred=False),
            ),
        )
        handle_stream_event(app, ev, rows)

    quiet = ToolSuccess("read", TextOutput("alpha", presentation=""))
    _emit_tool(1, "read", {"path": "a.py"}, quiet)
    _emit_tool(2, "read", {"path": "b.py"}, quiet)
    _emit_tool(3, "shell_exec", {"command": "echo hello"}, shell_ok)
    _emit_tool(4, "eval", {"cell_source": "1+1"}, eval_res)

    plain = [Text.from_ansi(row).plain for row in rows]
    # Compact reads stay adjacent (no blank line between a.py and b.py).
    idx_a = next(i for i, row in enumerate(plain) if "path=a.py" in row)
    idx_b = next(i for i, row in enumerate(plain) if "path=b.py" in row)
    assert idx_b == idx_a + 1
    # Transition from read group to shell card inserts 1 quiet spacer row, and likewise before eval card.
    idx_shell = next(i for i, row in enumerate(plain) if "shell_exec" in row)
    assert idx_shell == idx_b + 2 and plain[idx_b + 1] == ""
    idx_eval = next(i for i, row in enumerate(plain) if "eval" in row and "ns=" not in row)
    assert plain[idx_eval - 1] == ""


def test_numbered_tool_result_distinguishes_complete_and_incomplete_capture() -> None:
    from voidcode.sdk.services import ArtifactReference
    from voidcode.sdk.tools import EmptyOutput, OutputBounds, ToolFailure
    from voidcode.tui.rendering import render_tool_result

    reference = ArtifactReference("a" * 64, 25, "text/plain")
    for partial, truncated, label in ((False, False, "Full output"), (True, False, "Captured output"), (False, True, "Captured output")):
        bounds = OutputBounds(partial=partial, truncated=truncated, reference=reference)
        result = ToolFailure("shell_exec", "command failed", output=EmptyOutput(bounds=bounds))
        rows = render_tool_result(result, 90, Styles(None), sequence=42)
        assert f"{label}: /output 42" in rows
        assert ("Full output: /output 42" in rows) == (not partial and not truncated)


def test_shell_preview_does_not_wrap_long_lines_into_a_large_card() -> None:
    from voidcode.capabilities.exec.shell_exec import ShellExecResultBody, build_shell_exec_display
    from voidcode.tui.ui_layout import render_ui_view

    body = ShellExecResultBody(command="long", exit_code=0, stdout=None, stderr=None, timeout=60)
    result = build_shell_exec_display(body, preview="x" * 240 + "\n" + "y" * 240)
    rows = render_ui_view(result, 40, Styles(None))
    assert len(rows) == 3
