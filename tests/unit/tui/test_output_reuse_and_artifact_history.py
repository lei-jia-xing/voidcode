"""Tests for /copy, /export, Ctrl+O tool artifact history, and concurrent live tool tails."""

from __future__ import annotations

import json
import sys
from io import StringIO
from pathlib import Path

import pytest

from tests.fixtures.tui_stubs import StubClient, StubTerminal, plain_rows, settle_app, strip_ansi
from voidcode.config import parse_config
from voidcode.sdk._client_common import SessionRow
from voidcode.sdk._client_protocol import (
    ClientCapabilities,
    ClientCapability,
)
from voidcode.sdk.provider import ProviderMessage, ProviderTurnResult
from voidcode.sdk.services import ArtifactPage, ArtifactReference
from voidcode.sdk.tools import Change, EmptyOutput, OpaqueToolBody, OutputBounds, TextOutput, ToolCall, ToolFailure, ToolSuccess
from voidcode.sdk.transcript import TranscriptEntry, TranscriptPage, TranscriptRun, TranscriptTool, decode_transcript_entry, encode_transcript_entry
from voidcode.tui.artifact_viewer import InteractiveArtifactViewer
from voidcode.tui.keys import Key
from voidcode.tui.output_reuse import (
    InteractiveCopyPicker,
    export_transcript_jsonl,
    export_transcript_markdown,
    extract_copy_snippets,
    extract_fenced_code_blocks,
    parse_export_args,
)
from voidcode.tui.styles import Styles
from voidcode.tui.terminal_app import CoreTuiApp


class _TranscriptStubClient(StubClient):
    capabilities = ClientCapabilities(frozenset({ClientCapability.EMBEDDED}))

    def __init__(self, pages: list[TranscriptPage], artifacts: dict[str, bytes] | None = None, workspace: str = "/ws") -> None:
        super().__init__(revision_id="rev-1", workspace=workspace)
        self._pages = list(pages)
        self._artifacts = dict(artifacts or {})
        self.transcript_calls: list[int] = []

    def get_session(self, session_id: str) -> SessionRow:
        return SessionRow(
            session_id=session_id,
            workspace=self.workspace,
            status="idle",
            active_revision_id=self.revision_id,
            run_id=None,
            turn=1,
            last_event_sequence=0,
            created_at=1,
            updated_at=2,
        )

    def transcript(self, session_id: str, *, after_sequence: int = 0, limit: int = 100) -> TranscriptPage:
        del session_id, limit
        self.transcript_calls.append(after_sequence)
        for page_index, page in enumerate(self._pages):
            if page_index == 0 and after_sequence == 0:
                return page
            if page_index > 0 and self._pages[page_index - 1].next_sequence == after_sequence:
                return page
        return TranscriptPage(entries=(), next_sequence=after_sequence, has_more=False, source_events=0)

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        raw = self._artifacts[sha256]
        chunk = raw[offset : offset + limit]
        ref = ArtifactReference(sha256=sha256, bytes=len(raw), media_type="text/plain")
        return ArtifactPage(artifact=ref, offset=offset, data=chunk, eof=(offset + len(chunk) >= len(raw)))


def test_fenced_blocks_follow_markdown_container_indentation() -> None:
    reply = (
        "> ```sh\n> echo quoted\n> ```\n\n"
        "- Example:\n\n  ```python\n  if True:\n      print(42)\n  ```\n\n"
        "End of list.\n\n    ```not-a-fence\n    nested plaintext\n    ```\n\n"
        "~~~text\nunfinished"
    )
    assert extract_fenced_code_blocks(reply) == (("sh", "echo quoted"), ("python", "if True:\n    print(42)"), ("text", "unfinished"))


def test_extract_fenced_blocks_diffs_and_newest_first_order() -> None:
    md = (
        "Here is nested python:\n"
        "````python\n"
        "def hi():\n"
        "    return '''```fake```'''\n"
        "````\n\n"
        "And an empty block skipped:\n"
        "```bash\n   \n```\n"
        "~~~sh\necho ok\n~~~\n"
    )
    blocks = extract_fenced_code_blocks(md)
    assert blocks == (("python", "def hi():\n    return '''```fake```'''"), ("sh", "echo ok"))

    diff_body = OpaqueToolBody(
        {
            "path": "src/app.py",
            "diff": "--- a/src/app.py\n+++ b/src/app.py\n@@ -1,1 +1,1 @@\n-old\n+new\n",
            "additions": 1,
            "deletions": 1,
        }
    )
    entries = (
        TranscriptEntry(1, "run-1", "rev-1", "core", ProviderMessage(role="user", content="fix app")),
        TranscriptEntry(
            2,
            "run-1",
            "rev-1",
            "core",
            TranscriptTool(
                ToolCall("read", {"path": "src/app.py"}),
                ToolSuccess("read", EmptyOutput(presentation=""), None),
                False,
                2,
                False,
            ),
        ),
        TranscriptEntry(
            3,
            "run-1",
            "rev-1",
            "core",
            TranscriptTool(
                ToolCall("edit", {"path": "src/app.py"}),
                ToolSuccess("edit", TextOutput(text="edited", presentation=""), diff_body),
                False,
                3,
                False,
            ),
        ),
        TranscriptEntry(4, "run-1", "rev-1", "core", ProviderTurnResult(output=md)),
    )

    snippets = extract_copy_snippets(entries)
    # Newest entry (#4) first: python code, sh code, reply message; then #3 diff; silent #2 read skipped
    assert [s.kind for s in snippets] == ["code", "code", "message", "diff"]
    assert snippets[0].language == "python"
    assert snippets[1].text == "echo ok"
    assert "src/app.py (+1 -1)" in snippets[3].label
    assert "+new" in snippets[3].text


@pytest.mark.parametrize("interrupted", [False, True])
def test_copy_and_export_preserve_failure_not_requested_edit(interrupted: bool) -> None:
    error = "Exact oldString was not found in the current file text."
    changes = (Change("already-written.txt"), Change("scratch.txt", scratch=True)) if interrupted else ()
    result = ToolFailure("edit", error=error, output=TextOutput(text=error), changes=changes)
    tool = TranscriptTool(ToolCall("edit", {"path": "input.txt", "oldString": "missing", "newString": "phantom"}), result, interrupted, 1, False)
    entry = TranscriptEntry(1, "r", "rev", "core", tool)
    entries = (decode_transcript_entry(encode_transcript_entry(entry)),)
    (snippet,) = extract_copy_snippets(entries)
    assert snippet.kind == "tool"
    for text in (snippet.text, export_transcript_markdown("s", entries)):
        assert text.count(error) == 1
        assert "phantom" not in text
        assert ("Tool-reported changes: update already-written.txt" in text) == interrupted
        assert "scratch.txt" not in text


@pytest.mark.parametrize("interrupted", [False, True])
def test_success_transcript_preserves_only_non_scratch_change_identity(interrupted: bool) -> None:
    result = ToolSuccess("multi", output=TextOutput(text="done"), changes=(Change("partial.txt"), Change("scratch.txt", scratch=True)))
    tool = TranscriptTool(ToolCall("multi", {}), result, interrupted, 1, False)
    entry = decode_transcript_entry(encode_transcript_entry(TranscriptEntry(1, "r", "rev", "core", tool)))
    assert isinstance(entry.content, TranscriptTool)
    assert entry.content.result.changes == (Change("partial.txt"),)
    assert "scratch.txt" not in export_transcript_markdown("s", (entry,))


def test_copy_picker_filters_previews_copies_osc52_and_reports_oversized(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = [
        TranscriptPage(entries=(), next_sequence=2, has_more=True, source_events=2),  # bookkeeping-only page
        TranscriptPage(
            entries=(
                TranscriptEntry(
                    3,
                    "r1",
                    "rev-1",
                    "core",
                    ProviderTurnResult(output="Intro text\n```python\nprint('hello')\n```\n"),
                ),
                TranscriptEntry(
                    4,
                    "r1",
                    "rev-1",
                    "core",
                    ProviderTurnResult(output="Huge output:\n```text\n" + ("x" * 100_050) + "\n```"),
                ),
            ),
            next_sequence=4,
            has_more=False,
            source_events=2,
        ),
    ]
    client = _TranscriptStubClient(pages)
    terminal = StubTerminal(width=100, height=26)
    cfg = parse_config({"tui": {"keys": {"alt+y": "copy.picker"}}})
    app = CoreTuiApp(client, session_id="s1", terminal=terminal, tui_config=cfg.tui)
    fake_stdout = StringIO()
    monkeypatch.setattr(sys, "stdout", fake_stdout)

    try:
        # Can open via registered hotkey client action "copy.picker"
        app._dispatch_keys([Key("alt+y")])
        settle_app(app)

        assert client.transcript_calls == [0, 2]
        overlay = app.active_overlay
        assert isinstance(overlay, InteractiveCopyPicker)

        plain_overlay = strip_ansi("\n".join(overlay.render_rows(width=100, styles=Styles(), max_rows=22)))
        assert "[>OSC52]" in plain_overlay
        assert "python" in plain_overlay

        # Filter to the python block and copy via Enter
        app._dispatch_keys([Key("p", text="p"), Key("y", text="y"), Key("t", text="t"), Key("enter")])
        assert app.active_overlay is None
        assert "Copied 14 bytes" in app.status_line
        assert "\x1b]52;c;" in fake_stdout.getvalue()

        # Selecting the >100KB block commits visible warning instead of crashing or silent fail
        app._dispatch_slash_command("/copy")
        settle_app(app)
        assert isinstance(app.active_overlay, InteractiveCopyPicker)
        app._dispatch_keys([Key("enter")])
        assert app.active_overlay is None
        assert "Copy unavailable" in plain_rows(terminal.committed)
        assert "exceeds 100000 bytes" in app.status_line
    finally:
        app._work.shutdown(join_timeout=2)


def test_export_command_markdown_jsonl_and_refuses_overwrite(tmp_path: Path) -> None:
    diff_body = OpaqueToolBody(
        {
            "path": "a.py",
            "diff": "--- a/a.py\n+++ b/a.py\n@@ -1,1 +1,1 @@\n-x = 1\n+x = 2\n",
            "additions": 1,
            "deletions": 1,
        }
    )
    entries = (
        TranscriptEntry(1, "r1", "rev-1", "core", ProviderMessage(role="user", content="update x")),
        TranscriptEntry(2, "r1", "rev-1", "core", ProviderTurnResult(output="Done!", reasoning="Checked lines.")),
        TranscriptEntry(
            3,
            "r1",
            "rev-1",
            "core",
            TranscriptTool(
                ToolCall("edit", {"path": "a.py"}),
                ToolSuccess("edit", EmptyOutput(presentation=""), diff_body),
                False,
                3,
                False,
            ),
        ),
        TranscriptEntry(4, "r1", "rev-1", "core", TranscriptTool(ToolCall("bash", {"cmd": "false"}), ToolFailure("bash", "exit 1"), False, 4, False)),
        TranscriptEntry(5, "r1", "rev-1", "core", TranscriptRun(status="failed", error="aborted")),
    )
    client = _TranscriptStubClient([TranscriptPage(entries=entries, next_sequence=5, has_more=False, source_events=5)], workspace=str(tmp_path))
    terminal = StubTerminal(width=100, height=24)
    app = CoreTuiApp(client, session_id="sess1234", terminal=terminal, workspace_dir=tmp_path)

    try:
        # Pure exporter checks
        md_text = export_transcript_markdown("sess1234", entries)
        assert "## User" in md_text and "update x" in md_text
        assert "<summary>Thinking (" in md_text
        assert "```diff" in md_text and "+x = 2" in md_text
        assert "> Run failed: aborted" in md_text

        jsonl_text = export_transcript_jsonl(entries)
        decoded = [decode_transcript_entry(json.loads(line)) for line in jsonl_text.splitlines()]
        assert len(decoded) == 5

        assert parse_export_args("") == ("markdown", None)
        assert parse_export_args("jsonl") == ("jsonl", None)
        assert parse_export_args("out.jsonl") == ("jsonl", "out.jsonl")
        assert parse_export_args("md sub/notes.md") == ("markdown", "sub/notes.md")
        with pytest.raises(ValueError, match="unsupported export format"):
            parse_export_args("xml")

        # Default /export creates timestamped .md inside workspace
        app._dispatch_slash_command("/export")
        settle_app(app)
        exported_md = list(tmp_path.glob("voidcode-sess1234-*.md"))
        assert len(exported_md) == 1
        assert "Exported 5 entries" in plain_rows(terminal.committed)

        # Explicit JSONL export works and refuses overwriting an existing file
        target_jsonl = tmp_path / "trace.jsonl"
        app._dispatch_slash_command(f"/export jsonl {target_jsonl.name}")
        settle_app(app)
        assert target_jsonl.is_file()
        assert len(target_jsonl.read_text(encoding="utf-8").splitlines()) == 5

        app._dispatch_slash_command(f"/export jsonl {target_jsonl.name}")
        settle_app(app)
        assert "already exists" in plain_rows(terminal.committed)

        # Bad format surfaces error immediately without crashing
        app._dispatch_slash_command("/export csv")
        assert "Export error:" in plain_rows(terminal.committed)
    finally:
        app._work.shutdown(join_timeout=2)


def test_ctrl_o_browses_session_tool_artifact_history_and_clears_on_switch() -> None:
    digest_1 = "1" * 64
    digest_2 = "2" * 64
    artifacts = {
        digest_1: b"first read full file output\n",
        digest_2: b"second shell full output\n",
    }
    client = _TranscriptStubClient([], artifacts=artifacts)
    terminal = StubTerminal(width=100, height=24)
    app = CoreTuiApp(client, session_id="s1", terminal=terminal)

    try:
        res1 = ToolSuccess(
            "read",
            TextOutput(
                text="read summary",
                presentation="",
                bounds=OutputBounds(reference=ArtifactReference(sha256=digest_1, bytes=len(artifacts[digest_1]), media_type="text/plain")),
            ),
            None,
        )
        res2 = ToolSuccess(
            "shell_exec",
            TextOutput(
                text="shell summary",
                presentation="shell summary",
                bounds=OutputBounds(reference=ArtifactReference(sha256=digest_2, bytes=len(artifacts[digest_2]), media_type="text/plain")),
            ),
            None,
        )
        app._record_tool_artifact(TranscriptTool(ToolCall("read", {"path": "a.py"}), res1, False, 1, False))
        app._record_tool_artifact(TranscriptTool(ToolCall("shell_exec", {"command": "ls"}), res2, False, 2, False))

        # Ctrl+O opens merged session artifact browser with newest source active (shell_exec)
        app._dispatch_keys([Key("ctrl+o")])
        settle_app(app)
        viewer = app.active_overlay
        assert isinstance(viewer, InteractiveArtifactViewer)
        assert len(viewer.sources) == 2
        assert viewer.source.sha256 == digest_2
        assert "shell_exec:" in viewer.source.label
        assert "second shell full output" in (viewer.displayed_text or "")

        # Tab cycles backward to earlier tool's artifact (read), Shift+Tab cycles forward again
        app._dispatch_keys([Key("tab")])
        settle_app(app)
        assert viewer.source.sha256 == digest_1
        assert "read:" in viewer.source.label
        assert "first read full file output" in (viewer.displayed_text or "")

        app._dispatch_keys([Key("shift+tab")])
        settle_app(app)
        assert viewer.source.sha256 == digest_2

        app._dispatch_keys([Key("escape")])
        assert app.active_overlay is None

        # Switching sessions clears artifact history
        app._switch_session("s2")
        assert tuple(app.state.tool_artifact_history) == ()
        assert app.state.latest_tool_artifacts is None
    finally:
        app._work.shutdown(join_timeout=2)


def test_export_markdown_keeps_empty_presentation_text_and_escapes_fences_and_details() -> None:
    from voidcode.sdk.provider import ProviderTurnResult
    from voidcode.tui.output_reuse import export_transcript_markdown

    read_res = ToolSuccess("read", TextOutput(text="line 1\n```\nfence\n```", presentation=""))
    entries = (
        TranscriptEntry(1, "r1", "rev", "provider", ProviderTurnResult(output="ok", reasoning="check </details> tag")),
        TranscriptEntry(2, "r1", "rev", "tool", TranscriptTool(ToolCall("read", {"path": "a.py"}), read_res, False, 1, False)),
    )
    rendered = export_transcript_markdown("s-md", entries)
    assert "check &lt;/details&gt; tag" in rendered
    assert "````text\nline 1\n```\nfence\n```\n````" in rendered


@pytest.mark.parametrize("status", ["success", "incomplete", "empty_invalid", "failure", "interrupted"])
def test_multifile_copy_export_and_inline_share_committed_diff_evidence(status: str) -> None:
    from voidcode.tui._tool_render import render_tool_result

    a = {"path": "a.txt", "diff": "--- a.txt\n+++ a.txt\n@@ -1 +1 @@\n-A\n+B\n", "additions": 1, "deletions": 1}
    b = {"path": "b.txt", "diff": "--- b.txt\n+++ b.txt\n@@ -1 +1 @@\n-C\n+D\n", "additions": 1, "deletions": 1}
    if status == "incomplete":
        b = {"path": "b.txt", "stats": "only"}
    elif status == "empty_invalid":
        b["diff"] = ""  # Nonzero counts are not known unchanged.
    body = OpaqueToolBody({"files": [a, b]})
    output = TextOutput("actual diagnostic or summary")
    result = (
        ToolFailure("multi", error="actual diagnostic or summary", output=output, body=body)
        if status == "failure"
        else ToolSuccess("multi", output=output, body=body)
    )
    entry = TranscriptEntry(1, "run", "rev", "core", TranscriptTool(ToolCall("multi", {}), result, status == "interrupted", 1, False))
    entries = (decode_transcript_entry(encode_transcript_entry(entry)),)
    snippets = extract_copy_snippets(entries)
    markdown = export_transcript_markdown("s", entries)
    inline = plain_rows(render_tool_result(result, 100, interrupted=status == "interrupted"))
    expected_paths = [] if status in ("failure", "interrupted") else ["a.txt"] if status in ("incomplete", "empty_invalid") else ["a.txt", "b.txt"]
    assert [snippet.label.split(" (")[0] for snippet in snippets if snippet.kind == "diff"] == expected_paths
    for path in ("a.txt", "b.txt"):
        assert (f"Diff `{path}`" in markdown) == (path in expected_paths)
        assert (f"Diff: {path}" in inline) == (path in expected_paths)
    assert "actual diagnostic or summary" in markdown
    assert any("actual diagnostic or summary" in snippet.text for snippet in snippets if snippet.kind == "tool")
    if status in ("incomplete", "empty_invalid"):
        assert "Some file diffs are unavailable" in inline and "Some file diffs are unavailable" in markdown
        assert any("Some file diffs are unavailable" in snippet.text for snippet in snippets if snippet.kind == "tool")


@pytest.mark.parametrize("presentation", [None, "", "producer summary"])
def test_complete_diff_preserves_declared_presentation_and_reference(presentation: str | None) -> None:
    diff = "--- a.txt\n+++ a.txt\n@@ -1 +1 @@\n-OLD\n+NEW\n"
    body = OpaqueToolBody({"files": [{"path": "a.txt", "diff": diff, "additions": 1, "deletions": 1}]})
    reference = ArtifactReference("a" * 64, 10, "text/plain")
    result = ToolSuccess(
        "multi", output=TextOutput("raw-only receipt", presentation=presentation, bounds=OutputBounds(reference=reference)), body=body
    )
    entry = TranscriptEntry(1, "r", "rev", "core", TranscriptTool(ToolCall("multi", {}), result, False, 1, False))
    entries = (decode_transcript_entry(encode_transcript_entry(entry)),)
    snippets = extract_copy_snippets(entries)
    (summary,) = (item.text for item in snippets if item.kind == "tool")
    markdown = export_transcript_markdown("s", entries)
    for text in (summary, markdown):
        assert text.count(reference.uri) == 1
        assert ("raw-only receipt" in text) == (presentation is None)
        assert ("producer summary" in text) == (presentation == "producer summary")
    assert markdown.count("+NEW") == 1
