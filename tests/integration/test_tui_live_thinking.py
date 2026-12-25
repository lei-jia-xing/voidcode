"""Real PTY coverage for live reasoning display and historical reasoning navigation."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.tui_pty import TuiPty
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml


def _reply(label: str) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "reasoning_content": f"{label}-REASON-ONE\n{label}-REASON-TWO", "content": f"{label}-ANSWER"},
        finish="stop",
    )


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY")
def test_thinking_toggle_changes_live_display_and_history_view_has_truthful_hint(tmp_path: Path) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    with loopback_server([_reply("FIRST"), _reply("SECOND")]) as server:
        server.stream_delay = 1.0
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "model": {"model": "endpoint/exact-model"},
                    "providers": {"endpoint": {"api_key": "fixture", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                }
            )
        )
        with open_core(workspace, state_dir=state) as core:
            identity = core.create_session("thinking-live").session_id
        with TuiPty(workspace, state, width=100, height=28, session_id=identity) as term:
            term.until("exact-model")
            term.send(b"/thinking on\r")
            term.until("Reasoning expanded")
            term.send(b"first prompt\r")
            term.until_screen(
                lambda screen: "FIRST-REASON-TWO" in screen.visible() and "working" in screen.visible(),
                "expanded reasoning while provider dispatch is live",
            )
            term.resize(44, 18)
            term.until_gone("working")
            term.until("FIRST-ANSWER")
            assert term.screen.document.count("FIRST-REASON-TWO") == 1
            assert term.screen.document.count("FIRST-ANSWER") == 1
            term.resize(100, 28)
            term.settle(0.15)

            term.send(b"/thinking\r")
            term.until("Reasoning trace")
            term.until("Close this view")
            assert "Inline mode: expanded" in term.screen.visible()
            term.send(b"\x1b")
            term.until_gone("Reasoning trace")
            term.send(b"/thinking off\r")
            term.until("Reasoning collapsed")
            term.send(b"second prompt\r")
            term.until("Thinking…")
            assert "SECOND-REASON-TWO" not in term.screen.visible()
            term.until_gone("working")
            term.until("SECOND-ANSWER")
            assert "SECOND-REASON-TWO" not in term.screen.document
            assert term.screen.document.count("SECOND-ANSWER") == 1

        with TuiPty(workspace, state, width=100, height=28, session_id=identity) as term:
            term.until("SECOND-ANSWER")
            assert term.screen.document.count("FIRST-ANSWER") == 1
            assert term.screen.document.count("SECOND-ANSWER") == 1
            term.send(b"/thinking\r")
            term.until("2 block(s)")
            assert "SECOND-REASON-TWO" in term.screen.visible()
        assert len(server.requests) == 2
