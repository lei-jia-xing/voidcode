"""Real committed multi-file edit output remains structured in terminal, copy and export."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.polling import wait_for
from tests.fixtures.tui_pty import TuiPty
from tests.provider_loopback import openai_response
from voidcode.config import dumps_toml


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY")
@pytest.mark.parametrize("case", ["small", "large", "invalid", "mixed", "unchanged"])
def test_multifile_range_edit_diff_cards_and_export(tmp_path: Path, case: str) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "a.txt").write_text("OLD-A\n")
    (ws / "b.txt").write_text("OLD-B\n")
    new_a = "a" * 5000 + "NEW-A" if case == "large" else "NEW-A"
    new_b = "b" * 5000 + "NEW-B" if case == "large" else "NEW-B"
    if case == "unchanged":
        new_a = "OLD-A"
    if case in ("mixed", "unchanged"):
        new_b = "OLD-B"
    call = {
        "id": "range-1",
        "type": "function",
        "function": {
            "name": "range_edit",
            "arguments": json.dumps(
                {
                    "edits": [
                        {"path": "a.txt", "startLine": 1, "endLine": 1, "newText": new_a},
                        {"path": "b.txt", "startLine": 100 if case == "invalid" else 1, "endLine": 100 if case == "invalid" else 1, "newText": new_b},
                    ]
                }
            ),
        },
    }
    replies = [
        openai_response(message={"role": "assistant", "content": None, "tool_calls": [call]}, finish="tool_calls"),
        openai_response(message={"role": "assistant", "content": "MULTIFILE-DONE"}, finish="stop"),
    ]
    with loopback_server(replies) as server:
        (ws / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "model": {"model": "endpoint/exact-model"},
                    "policy": {"approval_mode": "yolo"},
                    "providers": {"endpoint": {"api_key": "test", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                }
            )
        )
        with TuiPty(ws, tmp_path / "state", width=112, height=40) as pty:
            pty.until("exact-model")
            pty.send(b"edit two files\r")
            pty.until("MULTIFILE-DONE")
            assert (ws / "a.txt").read_text() == ("OLD-A" if case == "invalid" else new_a) + "\n"
            assert (ws / "b.txt").read_text() == ("OLD-B" if case == "invalid" else new_b) + "\n"
            inline = pty.screen.document
            pty.send(b"/copy\r")
            pty.until("Snippets")
            picker = pty.screen.visible()
            pty.send(b"\x1b")
            pty.send(b"/export md report.md\r")
            wait_for(lambda: (ws / "report.md").is_file(), what="Markdown export")
            pty.until("Exported")
            export = (ws / "report.md").read_text()
            if case == "invalid":
                assert "out of bounds" in inline and "out of bounds" in export
                assert "Diff:" not in inline and "[diff]" not in picker and "Diff `" not in export
                return
            if case == "mixed":
                assert "Diff: a.txt" in inline and "Diff: b.txt" not in inline
                assert "1 file(s) unchanged." in inline
                assert "Some file diffs are unavailable" not in inline + picker + export
                assert "[diff] a.txt (+1 -1)" in picker and "[diff] b.txt" not in picker
                assert "Diff `a.txt` (+1 -1)" in export and "Diff `b.txt`" not in export
                assert inline.count("NEW-A") == 1
                assert export.count("NEW-A") == 1
                return
            if case == "unchanged":
                assert "No file contents changed." in inline and "No file contents changed." in export
                assert "No file contents changed." in picker
                assert "Some file diffs are unavailable" not in inline + picker + export
                assert "Diff:" not in inline and "[diff]" not in picker and "Diff `" not in export
                return
            assert "Diff: a.txt" in inline and "Diff: b.txt" in inline, inline
            assert "[diff] a.txt (+1 -1)" in picker and "[diff] b.txt (+1 -1)" in picker, picker
            assert "Diff `a.txt` (+1 -1)" in export and "Diff `b.txt` (+1 -1)" in export, export
            assert "+" + new_a in export and "+" + new_b in export
            if case == "large":
                assert "diff truncated" in json.dumps(server.requests[-1])
                assert "diff truncated" not in export
